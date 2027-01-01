import asyncio
import os
import threading
from concurrent.futures import ThreadPoolExecutor
import uuid
import functools
import glob
import shutil
from pathlib import Path
from typing import Optional, Dict, Any, Callable
from backend.config import settings
from backend.utils.file_organizer import (
    get_single_track_filename, get_album_filename,
    reserve_playlist_folder,
    reserve_unique_file, find_downloaded_file, find_any_media_file,
    format_file_size,
)
from backend.utils.validators import ORIGINAL_BITRATE, sanitize_filename
from backend.concatenation_engine import (
    concatenate_audio, concatenate_video, create_cover_audio_video,
    attach_cover_to_mkv,
)
from backend.image_processor import (
    download_cover_image, process_cover_image, save_cover_as,
)
from backend.logger import app_logger
from backend.utils.site_reads import forget_reads
from backend.utils.ydl_opts_builder import (
    get_ydl_opts, FORMAT_EXT_MAP, cover_container, new_ydl,
    is_bot_check, explain_ydl_error,
)
from backend.utils.tag_writer import write_tags
from backend.utils.eta import JobEta, TrackWeights, normalize_ytdlp_eta


def _keeps_original(download_type: str, bitrate: str) -> bool:
    """True when the source stream is saved untouched rather than re-encoded.

    Only meaningful for plain audio downloads — cover+audio has to produce a
    video stream, so it always converts.
    """
    return (
        download_type == 'audio'
        and (bitrate or '').strip().lower() == ORIGINAL_BITRATE
    )


async def wait_for_bandcamp(progress_callback: Optional[Callable] = None):
    """Bandcamp just answered 429: leave it alone before asking again."""
    from backend import discography
    discography.note_refusal()
    seconds = discography.busy_seconds()
    app_logger.warning(f"Bandcamp refused a download, waiting {round(seconds)} s")
    if progress_callback:
        await progress_callback(
            None, f"Bandcamp is refusing requests. Going on in {round(seconds / 60)} minutes...",
            speed='', eta='')
    await asyncio.sleep(seconds)


def _find_output(stem: str, download_type: str, ext: str, bitrate: str) -> Optional[str]:
    """The file yt-dlp left for a stem. Untouched sources (Original bitrate,
    and the audio half of Cover+Audio) can have any extension."""
    if download_type == 'cover_audio' or _keeps_original(download_type, bitrate):
        return find_any_media_file(stem)
    return find_downloaded_file(stem, ext)


# Matched by queue_manager.PERMANENT_ERROR_MARKERS: downloading again would
# bring back the same thing.
NOT_A_VIDEO = 'has no video to save'


def _low_source_note(info: dict, bitrate: str) -> str:
    """Said when the site has less than was asked for. An MP3 or AAC from it is
    then kept as it is: a higher number would only make the file bigger."""
    wanted, got = str(bitrate or '').replace('kbps', '').strip(), info.get('abr') or 0
    # AAC spends less on quiet music, so only a clear gap says something there.
    share = 0.8 if info.get('acodec') == 'mp3' else 0.6
    if not wanted.isdigit() or not got or got >= int(wanted) * share:
        return ''
    return (f"The site only has this at about {round(got)} kbps, "
            f"so {wanted} kbps would add size but no quality.")


def verify_delivery(result: dict, download_type: str, fmt: str,
                    cover_settings: Optional[dict] = None, bitrate: str = '') -> tuple:
    """Check a finished job really is what was asked for. Blocking (ffprobe).

    A video job must never finish as an audio file, whichever path it took.
    Files that miss are deleted and reported; if nothing is left the job fails.

    Returns (media info of the delivered file, list of warnings).
    """
    from backend.utils.ffmpeg_handler import get_media_info

    path = Path(result.get('file_path') or '')
    files = sorted(_album_media_files(path)) if path.is_dir() else [path]
    files = [f for f in files if f.is_file()]
    if download_type == 'audio':
        info = get_media_info(str(files[0])) if files else {}
        note = _low_source_note(info, bitrate)
        return info, [note] if note else []

    want = cover_container(fmt, cover_settings) if download_type == 'cover_audio' else fmt
    good, bad, info = [], [], {}
    for f in files:
        probed = get_media_info(str(f))
        # An unreadable probe is no evidence of a missing picture.
        if f.suffix.lower() != f'.{want}' or (probed and not probed.get('height')):
            bad.append(f)
        else:
            good.append(f)
            info = info or probed
    if not bad:
        return info, []
    if not good:
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
        raise RuntimeError(
            f"This link {NOT_A_VIDEO} as {want.upper()}. Choose Cover + Audio "
            "to get a video made from the cover art."
        )
    for f in bad:
        f.unlink(missing_ok=True)
    result['file_size'] = sum(f.stat().st_size for f in good)
    result['track_count'] = len(good)
    return info, [
        f"{len(bad)} track(s) could not be saved as {want.upper()} and were "
        f"left out: {', '.join(f.stem for f in bad[:3])}" + ('...' if len(bad) > 3 else '')
    ]


def _song_artist(track: dict, metadata: dict) -> str:
    """Who made this song of an album: on a split or a compilation, not the
    album's artist. An uploader's name alone doesn't count."""
    if track.get('credited') or metadata.get('platform') == 'spotify':
        return (track.get('artist') or '').strip() or metadata.get('artist') or ''
    return metadata.get('artist') or ''


def _album_meta(metadata: dict, title: str, artist: str, album: str = '') -> dict:
    """Bundle the curated tag fields Median wants embedded in every output."""
    album = album or metadata.get('album', '') or ''
    return {
        'title': title,
        'artist': artist,
        'album': album,
        'album_artist': (metadata.get('artist') or artist) if album else '',
        'year': metadata.get('year', '') or '',
        'genre': metadata.get('genre', '') or '',
    }


CUSTOM_COVER_DIR = settings.custom_cover_path

NO_COVER = (
    "Cover image not found. This link has no artwork to build the video from. "
    "Upload your own cover image and try again."
)

# Cooperative cancel flags for executor-bound yt-dlp work, keyed by download id.
# asyncio.Task.cancel() cannot stop a thread blocked inside yt-dlp, so each
# progress hook checks its flag and raises DownloadCancelled to abort the
# transfer. Flags are plain thread-safe Event objects; the queue sets them on
# cancel and the downloader pops them when the job settles.

_cancel_flags: Dict[str, threading.Event] = {}

# Downloads hold a thread for as long as they run. In asyncio's shared pool,
# which is small on a small server, they would leave none for checking links or
# rendering, so they have their own.
_download_pool = ThreadPoolExecutor(
    max_workers=max(1, settings.MAX_CONCURRENT_DOWNLOADS)
    * max(1, settings.ALBUM_PARALLEL_TRACKS) + max(1, settings.MAX_CONCURRENT_SONGS),
    thread_name_prefix='download',
)


def request_cancel(download_id: Optional[str]) -> None:
    """Mark a download as cancelled so in-flight yt-dlp hooks abort."""
    if download_id:
        _cancel_flags.setdefault(download_id, threading.Event()).set()


def _cancel_event(download_id: Optional[str]) -> Optional[threading.Event]:
    if not download_id:
        return None
    return _cancel_flags.setdefault(download_id, threading.Event())


def _check_cancelled(download_id: Optional[str]) -> None:
    flag = _cancel_flags.get(download_id) if download_id else None
    _raise_if_set(flag)


def _raise_if_set(flag: Optional[threading.Event]) -> None:
    if flag is not None and flag.is_set():
        from yt_dlp.utils import DownloadCancelled
        raise DownloadCancelled("Download cancelled by user")


def _clear_cancel(download_id: Optional[str]) -> None:
    if download_id:
        _cancel_flags.pop(download_id, None)


def make_cancel_hook(
    download_id: Optional[str],
    inner: Optional[Callable] = None,
) -> Callable:
    """Wrap a yt-dlp progress hook with a cooperative-cancel check.

    Runs in yt-dlp's worker thread, so the check must stay synchronous —
    the wrapped progress callback keeps its own thread hop.

    The Event is captured now rather than looked up per call: on cancel the
    queue's `finally` clears the registry entry immediately, while this thread
    is still running — a by-id lookup would then find nothing and carry on.
    """
    flag = _cancel_event(download_id)

    def _hook(d) -> None:
        _raise_if_set(flag)
        if inner is not None:
            inner(d)
    return _hook


# Temp paths each in-flight download writes to, keyed by download id, so the
# queue can delete leftovers when a download errors or is cancelled.
# Entry kinds: 'stem' (unlink every file matching <path>*), 'dir' (rmtree the
# whole dir), 'partials' (only remove .part/.ytdl inside — the dir may hold
# finished tracks worth keeping).
_temp_registry: Dict[str, list] = {}

PARTIAL_SUFFIXES = ('.part', '.ytdl')


def _register_temp(download_id: Optional[str], kind: str, path) -> None:
    if download_id:
        _temp_registry.setdefault(download_id, []).append((kind, str(path)))


def discard_temp_entries(download_id: str) -> None:
    """Forget a download's temp paths without touching the filesystem."""
    _temp_registry.pop(download_id, None)


def cleanup_partials(download_id: str) -> int:
    """Delete the partial files a failed/cancelled download left behind.

    Returns the number of filesystem entries removed. Safe to call for ids
    that never registered anything.
    """
    return remove_temp_entries(take_temp_entries(download_id), download_id)


def take_temp_entries(download_id: str) -> list:
    """Remove and return a download's registered temp paths."""
    return _temp_registry.pop(download_id, [])


def late_cleanup_entries(entries: list) -> list:
    """The entries safe to delete again a while after a cancel.

    Only Median's own uuid-named temp paths qualify. A user-facing name like
    "Artist - Album" may already belong to a fresh download of the same album
    by the time a delayed pass runs.
    """
    return [
        (kind, raw) for kind, raw in entries
        if Path(raw).name.startswith(('_tmp_', '_concat_'))
    ]


def remove_temp_entries(entries: list, download_id: str = '') -> int:
    from backend.utils.ffmpeg_handler import cancel_ffmpeg_for

    # An ffmpeg merge still running in its executor thread would otherwise
    # keep writing into these paths after they are deleted (BE-024).
    cancel_ffmpeg_for(raw for kind, raw in entries if kind in ('dir', 'stem'))

    removed = 0
    for kind, raw in entries:
        path = Path(raw)
        try:
            if kind == 'dir':
                if path.is_dir():
                    shutil.rmtree(str(path), ignore_errors=True)
                    removed += 1
            elif kind == 'stem':
                for f in path.parent.glob(glob.escape(path.name) + '*'):
                    try:
                        f.unlink()
                        removed += 1
                    except OSError:
                        pass
            elif kind == 'partials':
                if path.is_dir():
                    for f in path.rglob('*'):
                        if f.is_file() and f.suffix.lower() in PARTIAL_SUFFIXES:
                            try:
                                f.unlink()
                                removed += 1
                            except OSError:
                                pass
        except OSError as e:
            app_logger.warning(f"Partial cleanup error for {raw}: {e}")
    if removed:
        app_logger.info(
            f"Removed {removed} leftover partial file(s)"
            + (f" for {download_id[:8]}" if download_id else "")
        )
    return removed


async def _resolve_cover_file(
    cover_id: Optional[str],
    local_candidates: list,
    thumbnail_url: str,
    fallback_path: str,
    require_uploaded: bool = False,
    release_first: bool = False,
) -> Optional[str]:
    """Resolve the cover image for a cover+audio merge.

    Priority: user-uploaded cover (by cover_id) → local candidate files
    (yt-dlp-downloaded thumbnails) → download from the metadata thumbnail URL.

    `release_first` swaps the last two. A Spotify song's sound comes from a
    YouTube upload, so the picture beside it is a video frame, while the
    metadata names the release's own cover.
    """
    if cover_id:
        matches = list(CUSTOM_COVER_DIR.glob(f"{cover_id}.*"))
        if matches:
            app_logger.info(f"Using uploaded cover: {matches[0]}")
            return str(matches[0])
        if require_uploaded:
            raise RuntimeError(
                f"Uploaded cover image not found (id={cover_id}). Re-upload and try again."
            )

    if release_first and thumbnail_url:
        result = await download_cover_image(thumbnail_url, fallback_path)
        if result and os.path.exists(result):
            return result
        thumbnail_url = ''   # just tried

    for candidate in local_candidates:
        if candidate and os.path.exists(candidate) and os.path.getsize(candidate) > 0:
            app_logger.info(f"Cover found: {candidate}")
            return str(candidate)

    if thumbnail_url:
        app_logger.info("Downloading cover from metadata thumbnail URL...")
        result = await download_cover_image(thumbnail_url, fallback_path)
        if result and os.path.exists(result):
            app_logger.info(f"Cover downloaded from URL: {result}")
            return result

    return None


_WEBM_COVER_NOTE = "WebM files can't hold a cover. Choose MKV or MP4 if you want one in the file."
_WEBM_ALBUM_COVER_NOTE = (
    "WebM files can't hold a cover, so it is saved beside them as a picture. "
    "Choose MKV or MP4 if you want it in the files."
)


async def _tag_video(path: Path, tags: dict):
    """MKV and WebM can't be tagged in place like the rest."""
    from backend.utils.tag_writer import retag_container
    if path.suffix.lower() in ('.mkv', '.webm'):
        await asyncio.get_running_loop().run_in_executor(
            None, functools.partial(retag_container, str(path), **tags))


async def _warn(progress_callback: Optional[Callable], message: str):
    """Send a non-fatal, user-visible note through the queue's progress channel."""
    app_logger.warning(message)
    if not progress_callback:
        return
    try:
        await progress_callback(None, '', warning=message)
    except TypeError:
        pass


def _scaled_progress(progress_callback: Optional[Callable], lo: float, hi: float):
    """Fit a sub-step's own 0-100 progress into [lo, hi] of the job's bar.

    The merge engine counts from zero; handed the raw callback, it dragged the
    bar from 75% back to 10% and announced "Complete" before tagging (BE-023).
    Warnings (pct=None) pass straight through.
    """
    if not progress_callback:
        return None

    async def scaled(pct, message='', warning=None, **kwargs):
        if pct is None:
            return await progress_callback(None, message, warning=warning)
        pct = max(0.0, min(100.0, float(pct)))
        if pct >= 100:
            message = 'Finishing...'
        return await progress_callback(
            lo + (hi - lo) * pct / 100, message, warning=warning, **kwargs
        )
    return scaled


def _embed_mp4_cover(output_path: Path, cover_file: Optional[str], album_meta: dict):
    """MP4 carries cover-as-video-stream, but AIMP/MusicBee/iTunes look at the
    covr atom for album art — embed it explicitly while the cover still exists."""
    if (output_path.suffix.lower() == '.mp4' and output_path.exists()
            and cover_file and os.path.exists(cover_file)):
        write_tags(str(output_path), **album_meta, cover_path=cover_file)

async def download_single(
    url: str,
    download_type: str,
    fmt: str,
    bitrate: str,
    metadata: dict,
    progress_callback: Optional[Callable] = None,
    cover_settings: Optional[dict] = None,
    cover_id: Optional[str] = None,
    download_id: Optional[str] = None,
    quality: str = '',
    skip_segments: bool = False,
) -> Dict[str, Any]:

    download_dir = Path(settings.UPLOAD_FOLDER)
    download_dir.mkdir(parents=True, exist_ok=True)

    artist = metadata.get('artist') or 'Unknown Artist'
    title = metadata.get('title') or 'Unknown Title'
    if download_type == 'cover_audio':
        ext = fmt = cover_container(fmt, cover_settings)
    else:
        ext = FORMAT_EXT_MAP.get(fmt, fmt)

    temp_template = str(download_dir / f"_tmp_{uuid.uuid4().hex}")
    _register_temp(download_id, 'stem', temp_template)

    last_progress = {'pct': 0, 'speed': '', 'eta': ''}

    main_loop = asyncio.get_running_loop()

    def hook(d):
        if d['status'] == 'downloading':
            total = d.get('total_bytes') or d.get('total_bytes_estimate') or 1
            downloaded = d.get('downloaded_bytes', 0)
            pct = min(90, (downloaded / total) * 90)
            speed = d.get('_speed_str', '').strip()
            # One file, so yt-dlp's own figure is the best available — it is
            # computed from the live transfer rate rather than extrapolated.
            eta = normalize_ytdlp_eta(d.get('eta') or d.get('_eta_str'))
            last_progress.update({'pct': pct, 'speed': speed, 'eta': eta})

            if progress_callback and main_loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    progress_callback(pct, f"Downloading... {speed}",
                                      speed=speed, eta=eta),
                    main_loop
                )
        elif d['status'] == 'finished':
            # Bytes are in; conversion and tagging still to come, and their
            # duration isn't knowable — better to drop the estimate than to
            # leave a stale one counting down against nothing.
            if progress_callback and main_loop.is_running():
                asyncio.run_coroutine_threadsafe(
                    progress_callback(90, "Processing...", speed='', eta=''),
                    main_loop
                )

    ydl_opts = get_ydl_opts(download_type, fmt, bitrate, temp_template + '.%(ext)s',
                            make_cancel_hook(download_id, hook), quality=quality,
                            skip_segments=skip_segments)
    # A single download is one video even when its link carries &list= —
    # without this yt-dlp fetched the entire playlist or Mix (BE-034).
    ydl_opts['noplaylist'] = True

    # Matched sources (a Spotify track found on YouTube) carry ranked
    # runner-ups; everything else is just the one URL, and behaves as before.
    await _fetch_with_fallback(
        [url] + list(metadata.get('url_alternatives') or []),
        ydl_opts, f"{artist} - {title}",
        download_id=download_id,
    )

    keep_original = _keeps_original(download_type, bitrate)
    downloaded_file = _find_output(temp_template, download_type, ext, bitrate)

    if not downloaded_file:
        # Clean up any partial temp files before raising
        parent = Path(temp_template).parent
        stem = Path(temp_template).name
        if parent.exists():
            for f in parent.iterdir():
                if f.name.startswith(stem):
                    try:
                        f.unlink()
                    except Exception:
                        pass
        raise FileNotFoundError(f"Download failed: no output file found for {url}")

    if download_type == 'cover_audio':
        parent_dir = Path(temp_template).parent
        stem = Path(temp_template).name

        local_candidates = [
            find_downloaded_file(temp_template, img_ext)
            for img_ext in ('jpg', 'jpeg', 'png', 'webp')
        ]
        if parent_dir.exists():
            local_candidates += [
                str(f) for f in sorted(parent_dir.iterdir())
                if f.stem.startswith(stem)
                and f.suffix.lower() in ('.jpg', '.jpeg', '.png', '.webp')
            ]

        cover_file = await _resolve_cover_file(
            cover_id, local_candidates, metadata.get('thumbnail', ''),
            temp_template + '_cover.jpg', require_uploaded=True,
            release_first=metadata.get('platform') == 'spotify',
        )

        if not cover_file or not os.path.exists(cover_file):
            app_logger.error(
                f"No cover image found for cover+audio download. "
                f"Searched dir: {parent_dir}, stem: {stem}. "
                f"Files present: {[f.name for f in parent_dir.iterdir()] if parent_dir.exists() else '[]'}"
            )
            if os.path.exists(downloaded_file):
                os.remove(downloaded_file)
            raise RuntimeError(
                "Cover image not found. yt-dlp may not have downloaded the thumbnail. "
                "Try a different URL or check if the platform supports thumbnail download."
            )

        cs = cover_settings or {}
        out_ext = ext
        video_output = reserve_unique_file(
            download_dir / get_single_track_filename(artist, title, out_ext)
        )
        _register_temp(download_id, 'stem', video_output)

        app_logger.info(
            f"Merging cover ({cover_file}) + audio ({downloaded_file}) -> {video_output}"
        )

        if progress_callback:
            await progress_callback(92, "Merging cover with audio...")

        async with _render_slots():
            ok = await create_cover_audio_video(
                audio_files=[downloaded_file],
                cover_path=cover_file,
                output_path=str(video_output),
                tracks_meta=[{
                    'title': title,
                    'artist': artist,
                    'duration': metadata.get('duration') or 0,
                }],
                album_meta=_album_meta(metadata, title, artist),
                cover_ratio=cs.get('ratio', '1:1'),
                cover_resolution=cs.get('resolution', 'original'),
                cover_background=cs.get('background', 'blur'),
                cover_blur=cs.get('blur', 50),
                add_chapters=False,
                bitrate=bitrate,
            )

        if ok:
            _embed_mp4_cover(video_output, cover_file, {
                **_album_meta(metadata, title, artist),
                'track': metadata.get('track_number') or 0,
                'track_total': metadata.get('album_track_count') or 0,
            })

        # Don't delete an uploaded cover — it may be re-used; only delete yt-dlp
        # temp files and URL-fetched fallback covers (which have the temp_template stem).
        # The thumbnail yt-dlp fetched is a temp file too, and goes unused
        # when an uploaded cover wins — it used to be left behind as an orphan.
        cover_is_uploaded = cover_id and cover_file and str(CUSTOM_COVER_DIR) in cover_file
        temp_files = [downloaded_file] + ([] if cover_is_uploaded else [cover_file])
        temp_files += [c for c in local_candidates if c and Path(c).name.startswith(stem)]
        for tmp_f in dict.fromkeys(temp_files):
            if tmp_f and os.path.exists(tmp_f):
                try:
                    os.remove(tmp_f)
                except Exception:
                    pass

        if ok and video_output.exists() and video_output.stat().st_size > 0:
            final_path = str(video_output)
            if out_ext == 'webm':
                await _warn(progress_callback, _WEBM_COVER_NOTE)
        else:
            raise RuntimeError(
                "Cover+audio merge failed. Check FFmpeg is installed and the audio/image are valid."
            )
    else:
        # Without a conversion step the real extension is only known now.
        # The name is claimed right before the move, atomically — picked at
        # the start, two downloads of the same song both got it (BE-028).
        real_ext = (Path(downloaded_file).suffix.lstrip('.') or ext) if keep_original else ext
        output_path = reserve_unique_file(
            download_dir / get_single_track_filename(artist, title, real_ext)
        )

        try:
            shutil.move(downloaded_file, str(output_path))
            final_path = str(output_path)
        except Exception:
            for leftover in (downloaded_file, str(output_path)):
                try:
                    os.remove(leftover)
                except OSError:
                    pass
            raise

        # yt-dlp keeps the written thumbnail file next to the media after
        # embedding it — sweep any remaining temp-stem side files.
        for side_file in Path(temp_template).parent.glob(Path(temp_template).name + '*'):
            try:
                side_file.unlink()
            except Exception:
                pass

        # Authoritative tag rewrite. yt-dlp's FFmpegMetadata fills in much of
        # this already, but leaves album empty for YouTube and writes raw
        # YYYYMMDD as the date — fix it here using Median's curated metadata.
        am = _album_meta(metadata, title, artist)
        # A matched source carries the track number it had on *its own* upload,
        # which has nothing to do with the song being saved here.
        from_spotify = metadata.get('platform') == 'spotify'
        spotify_cover = None
        if from_spotify and download_type == 'audio':
            spotify_cover = await _resolve_cover_file(
                None, [], metadata.get('thumbnail', ''), temp_template + '_cover.jpg',
            )
        write_tags(final_path, **am, cover_path=spotify_cover,
                   track=metadata.get('track_number') or 0,
                   track_total=metadata.get('album_track_count') or 0,
                   clear_track=from_spotify)
        await _tag_video(Path(final_path), am)
        if spotify_cover:
            Path(spotify_cover).unlink(missing_ok=True)

        if download_type == 'video' and ext == 'webm':
            await _warn(progress_callback, _WEBM_COVER_NOTE)

    file_size = os.path.getsize(final_path) if os.path.exists(final_path) else 0

    if progress_callback:
        await progress_callback(100, "Complete")

    return {
        'file_path': final_path,
        'file_size': file_size,
        'title': title,
        'artist': artist,
    }


def _clear_source_partials(outtmpl) -> int:
    """Delete everything the previous source left under this stem (BE-004).

    Called only when switching to a *different* source URL. The previous
    source failed, so every file sharing the stem is its leftover: `.part`
    and `.ytdl` partials, which yt-dlp would resume, and finished per-format
    streams (`stem.f137.mp4`), which it would treat as "already downloaded"
    and merge with the new source's other stream. Either way the bytes belong
    to different media even when the names line up.
    """
    if not isinstance(outtmpl, str):
        return 0
    base = Path(outtmpl.replace('.%(ext)s', '').replace('%(ext)s', ''))
    parent = base.parent
    if not parent.is_dir():
        return 0
    # The trailing dot keeps "001 - Song" from matching "001 - Song Two".
    prefix = base.name + '.'
    removed = 0
    for f in parent.iterdir():
        if f.is_file() and f.name.startswith(prefix):
            try:
                f.unlink()
                removed += 1
            except OSError:
                pass
    if removed:
        app_logger.info(
            f"Cleared {removed} leftover file(s) from the previous source"
        )
    return removed


async def _fetch_with_fallback(
    sources: list, ydl_opts: dict, label: str,
    download_id: Optional[str] = None,
) -> bool:
    """Fetch the first of `sources` that works, else re-raise the last error.

    The error is re-raised rather than swallowed because callers upstream read
    its text: `queue_manager` decides from the message whether a failure is
    worth retrying at all, and a generic "no file produced" would make every
    permanently-dead video look transient.

    YouTube sporadically answers 403 on a perfectly healthy video because the
    signed media URL it just issued is rejected. yt-dlp's own `retries` cannot
    fix that — it re-requests the *same* dead URL — so each attempt here starts
    a fresh extraction, which mints a new signature. Measured in practice: a
    single such retry cleared every 403 seen, while yt-dlp's three internal
    retries cleared none.

    If a source stays broken, the ranked runner-up matches are tried instead,
    so a stubborn video costs the album one track's quality rather than the
    track itself.

    Cancellation is cooperative: the asyncio task wrapper cannot stop the
    executor thread, so a cancel-only progress hook is appended — yt-dlp calls
    every hook each poll, which raises DownloadCancelled promptly even when
    the progress hook itself returns early. Cancel is never retried.
    """
    from yt_dlp.utils import DownloadCancelled

    loop = asyncio.get_running_loop()
    attempts = max(1, settings.TRACK_DOWNLOAD_ATTEMPTS)
    last_error = None

    opts = dict(ydl_opts)
    opts['progress_hooks'] = list(ydl_opts.get('progress_hooks') or []) + [
        make_cancel_hook(download_id)
    ]

    for source_index, url in enumerate(sources):
        if source_index > 0:
            # Different source, different media: a leftover partial from the
            # previous candidate must not be resumed (BE-004).
            _clear_source_partials(opts.get('outtmpl'))
        for attempt in range(1, attempts + 1):
            _check_cancelled(download_id)
            def _dl(u=url, o=opts):
                with new_ydl(o) as ydl:
                    ydl.download([u])
            try:
                await loop.run_in_executor(_download_pool, _dl)
                if source_index or attempt > 1:
                    app_logger.info(
                        f"{label} succeeded on "
                        f"{'fallback source ' + str(source_index + 1) if source_index else f'attempt {attempt}'}"
                    )
                return True
            except DownloadCancelled:
                raise
            except Exception as e:
                last_error = e
                app_logger.warning(
                    f"{label} source {source_index + 1} attempt {attempt} failed: {e}"
                )
                # The bot check refuses this IP, not this video: another
                # attempt or another source is refused too (BE-039).
                if is_bot_check(e):
                    raise
                # A video that is gone will still be gone in two seconds —
                # only retry when a fresh signature might actually help.
                if _is_permanently_gone(e):
                    break
                if attempt < attempts:
                    await asyncio.sleep(2 * attempt)

    if last_error is not None:
        raise last_error
    return False


# yt-dlp phrases the same condition several ways depending on where it was
# detected — "Video unavailable", "This video is not available",
# "This video is unavailable" — so match on the distinguishing fragments
# rather than on any one full sentence.
_GONE_MARKERS = (
    'video unavailable', 'is not available', 'is unavailable',
    'private video', 'members-only', 'removed by the uploader',
    'has been terminated', 'sign in to confirm your age',
    'requested format is not available', 'video has been removed',
    'not made this video available',
)


def _is_permanently_gone(err: Exception) -> bool:
    message = str(err).lower()
    return any(marker in message for marker in _GONE_MARKERS)


class _YdlErrorLog:
    """yt-dlp logger that records errors instead of printing them.

    With `ignoreerrors` set, a failed playlist entry is reported to the logger
    and skipped — this is the only place the reason survives.
    """

    def __init__(self):
        self.messages = []

    def debug(self, msg):
        pass

    def info(self, msg):
        pass

    def warning(self, msg):
        pass

    def error(self, msg):
        self.messages.append(str(msg))
        app_logger.warning(f"yt-dlp: {msg}")


def _short_ydl_error(message: str) -> str:
    text = (message or '').replace('ERROR: ', '', 1).strip()
    return text[:160]


_ALBUM_MEDIA_EXTS = {'.mp3', '.flac', '.m4a', '.aac', '.mp4', '.mkv', '.webm',
                     '.ogg', '.opus', '.wav', '.aiff', '.aif'}


def _album_media_files(folder: Path) -> list:
    return [
        f for f in folder.iterdir()
        if f.is_file() and f.suffix.lower() in _ALBUM_MEDIA_EXTS
    ] if folder.is_dir() else []


def _parallel_tracks(platform: str) -> int:
    """How many songs of one album to fetch at the same time.

    YouTube gets fewer than SoundCloud and Bandcamp: it answers an address that
    asks for too much with its bot check, which then blocks everything.
    """
    if platform in ('soundcloud', 'bandcamp'):
        return max(1, settings.ALBUM_PARALLEL_TRACKS)
    if platform in ('youtube', 'spotify'):
        return max(1, settings.YOUTUBE_PARALLEL_TRACKS)
    return 1


def _parallel_renders() -> int:
    """How many cover videos to put together at once: one per processor core.

    What takes time in one is converting its sound, which uses a single core.
    """
    try:
        cores = len(os.sched_getaffinity(0))
    except AttributeError:   # not on Windows or macOS
        cores = os.cpu_count() or 1
    return max(1, min(cores, 8))


_render_places = None   # (event loop, its semaphore)


def _render_slots() -> asyncio.Semaphore:
    """Places for making cover videos, shared by every download.

    Each album used to have its own, so three albums put three times as many
    conversions on the processor as it has cores.
    """
    global _render_places
    loop = asyncio.get_running_loop()
    if _render_places is None or _render_places[0] is not loop:
        _render_places = (loop, asyncio.Semaphore(_parallel_renders()))
    return _render_places[1]


def _bring_finished_songs(source: Path, target: Path, tracks: list,
                          skip: set = frozenset(), check: bool = False) -> Dict[int, Path]:
    """Copy songs an earlier run already finished into a new album folder.

    Blocking. With `check`, the earlier run was cut off, so only songs that are
    plainly whole count: full length, and nothing half-done beside them.
    Returns {place on the album: file in the new folder}.
    """
    from backend.utils.ffmpeg_handler import get_media_duration

    root = Path(settings.UPLOAD_FOLDER).resolve()
    if (not source.is_dir() or root not in source.resolve().parents
            or source.resolve() == target.resolve()):
        return {}
    lengths = {int(t.get('index') or n): t.get('duration') or 0
               for n, t in enumerate(tracks, 1)}
    beside: Dict[int, list] = {}
    for f in source.iterdir():
        number = f.name.partition(' - ')[0]
        if f.is_file() and number.isdigit():
            beside.setdefault(int(number), []).append(f)

    done = {}
    for number, files in beside.items():
        if number in skip or number not in lengths or len(files) != 1:
            continue
        file = files[0]
        if file.suffix.lower() not in _ALBUM_MEDIA_EXTS:
            continue
        if check and (not lengths[number] or abs(
                (get_media_duration(str(file)) or 0) - lengths[number]) > 3):
            continue
        try:
            done[number] = Path(shutil.copy2(file, target / file.name))
        except OSError as e:
            app_logger.warning(f"Could not reuse {file.name}: {e}")
    if done:
        app_logger.info(f"Reusing {len(done)} finished song(s) from {source.name}")
    if check:
        shutil.rmtree(source, ignore_errors=True)
    return done


class _AlbumProgress:
    """Progress of an album whose songs may be downloading side by side."""

    def __init__(self, tracks: list, total: int, callback: Optional[Callable],
                 loop, scale: float):
        self._weights = TrackWeights(tracks).weights
        self._sum = sum(self._weights) or 1.0
        self._total = total
        self._callback = callback
        self._loop = loop
        self._scale = scale
        self._within: Dict[int, float] = {}
        self._speeds: Dict[int, float] = {}
        self._eta = JobEta()
        self._lock = threading.Lock()
        self.finished = set()

    def _send(self, speed: str = ''):
        done = sum(
            w * (1.0 if i in self.finished else self._within.get(i, 0.0))
            for i, w in enumerate(self._weights)
        ) / self._sum
        if not self._callback or not self._loop.is_running():
            return
        count = min(len(self.finished), self._total)
        asyncio.run_coroutine_threadsafe(
            self._callback(
                min(self._scale, done * self._scale),
                f"Downloaded {count}/{self._total} tracks",
                speed=speed, eta=self._eta.remaining_text(done),
            ),
            self._loop,
        )

    def downloading(self, i: int, d: dict):
        got = d.get('downloaded_bytes') or 0
        want = d.get('total_bytes') or d.get('total_bytes_estimate') or 0
        with self._lock:
            if i in self.finished:
                return   # a video's second stream; its song is already counted
            self._within[i] = min(1.0, got / want) if want else 0.0
            self._speeds[i] = d.get('speed') or 0
            speed = sum(self._speeds.values())
            self._send(f"{format_file_size(int(speed))}/s" if speed else '')

    def finish(self, i: int):
        with self._lock:
            self.finished.add(i)
            self._speeds.pop(i, None)
            self._send()


async def _download_each_track(
    tracks: list,
    album_folder: Path,
    download_type: str,
    fmt: str,
    bitrate: str,
    progress_callback: Optional[Callable],
    download_id: Optional[str] = None,
    quality: str = '',
    skip_segments: bool = False,
    finished: Optional[Dict[int, Path]] = None,
) -> list:
    """Download an album whose tracks each come from a different source URL.

    The normal album path hands yt-dlp one playlist URL and lets it walk the
    entries. That only works when the album *is* a playlist somewhere. A
    Spotify album isn't: every track has been matched to an unrelated YouTube
    upload, so they have to be fetched one at a time.

    Filenames are built from the known track list rather than yt-dlp's
    `%(title)s`, which would otherwise stamp YouTube video titles
    ("Artist - Song (Official Video) HD") onto an album's files.

    Returns [(track, file_path)] for the tracks that succeeded, in album order.
    """
    from yt_dlp.utils import DownloadCancelled

    total = len(tracks)
    progress = _AlbumProgress(tracks, total, progress_callback,
                              asyncio.get_running_loop(), 95)
    slots = asyncio.Semaphore(_parallel_tracks('youtube'))
    refused = []   # the bot check, once YouTube has answered with it

    async def fetch(position: int, track: dict):
        track_url = track.get('url') or ''
        title = track.get('title') or f'Track {position + 1}'
        if not track_url:
            await _warn(
                progress_callback,
                f"No source found for \"{title}\" — skipped"
            )
            return None

        # Keep the track's own album position, so a partial selection still
        # sorts correctly against the complete album.
        number = int(track.get('index') or position + 1)
        stem = str(album_folder / f"{number:03d} - {sanitize_filename(title)}")
        if number in (finished or {}):
            progress.finish(position)
            return track, str(finished[number])

        def track_hook(d):
            if d.get('status') == 'downloading':
                progress.downloading(position, d)

        ydl_opts = get_ydl_opts(
            download_type, fmt, bitrate, stem + '.%(ext)s', track_hook, quality=quality,
            skip_segments=skip_segments,
        )
        sources = [track_url] + list(track.get('url_alternatives') or [])
        async with slots:
            if refused:
                return None
            try:
                await _fetch_with_fallback(
                    sources, ydl_opts, f"Track {number} ({title})",
                    download_id=download_id,
                )
            except DownloadCancelled:
                raise
            except Exception as e:
                if is_bot_check(e):
                    # Every later track would be refused the same way (BE-039).
                    refused.append(e)
                    return None
                # Already logged per attempt. One unobtainable track is reported
                # below as a skip — it must not abandon the rest of the album.

        found = _find_output(stem, download_type, FORMAT_EXT_MAP.get(fmt, fmt), bitrate)
        progress.finish(position)
        if found:
            return track, found
        await _warn(progress_callback, f"\"{title}\" failed to download — skipped")
        return None

    # Every one is waited for, also after a cancel, so none is left writing
    # into a folder that is being removed.
    outcomes = await asyncio.gather(
        *[fetch(n, t) for n, t in enumerate(tracks)], return_exceptions=True)
    for outcome in outcomes:
        if isinstance(outcome, BaseException):
            raise outcome
    results = [o for o in outcomes if o]
    if refused:
        # Keep what already downloaded; with nothing, fail with the real cause
        # rather than "no media files".
        if not results:
            raise refused[0]
        asked = sum(1 for t in tracks if t.get('url'))
        await _warn(
            progress_callback,
            f"{asked - len(results)} track(s) skipped: {explain_ydl_error(str(refused[0]))}",
        )
    return results


async def download_playlist(
    url: str,
    download_type: str,
    fmt: str,
    bitrate: str,
    metadata: dict,
    concatenate: bool = False,
    progress_callback: Optional[Callable] = None,
    cover_settings: Optional[dict] = None,
    cover_id: Optional[str] = None,
    crossfade: bool = False,
    crossfade_duration: Optional[float] = None,
    download_id: Optional[str] = None,
    selected_indices: Optional[list] = None,
    quality: str = '',
    skip_segments: bool = False,
    reuse_from: str = '',
    partial_folder: str = '',
    redo: Optional[list] = None,
    on_folder: Optional[Callable] = None,
    local_files: bool = False,
) -> Dict[str, Any]:

    download_dir = Path(settings.UPLOAD_FOLDER)
    artist = metadata.get('artist') or 'Unknown Artist'
    album  = metadata.get('album') or metadata.get('title') or 'Unknown Album'
    tracks = metadata.get('tracks', [])
    track_count = metadata.get('track_count', len(tracks))

    if download_type == 'cover_audio':
        ext = fmt = cover_container(fmt, cover_settings)
    else:
        ext = FORMAT_EXT_MAP.get(fmt, fmt)

    if concatenate:
        temp_dir = download_dir / f"_concat_{uuid.uuid4().hex}"
        temp_dir.mkdir(parents=True, exist_ok=True)
        _register_temp(download_id, 'dir', temp_dir)

        downloaded_files = []
        downloaded_tracks = []   # tracks_meta kept 1:1 with downloaded_files —
                                 # a skipped track must not shift chapters/durations
                                 # onto the wrong songs
        downloaded_covers = []

        # Estimates cover the download phase only. What follows — concatenating,
        # and re-encoding if a crossfade was asked for — has no comparable unit
        # of work to extrapolate from, so the figure is dropped there rather
        # than invented.
        loop = asyncio.get_running_loop()
        progress = _AlbumProgress(tracks, track_count, progress_callback, loop, 70)
        slots = asyncio.Semaphore(_parallel_tracks(metadata.get('platform')))

        async def fetch(i: int, track: dict):
            async with slots:
                _check_cancelled(download_id)

                def merge_hook(d):
                    if d.get('status') == 'downloading':
                        progress.downloading(i, d)

                ydl_opts = get_ydl_opts(
                    download_type, fmt, bitrate,
                    str(temp_dir / f"track_{i:03d}") + '.%(ext)s',
                    make_cancel_hook(download_id, merge_hook), quality=quality,
                    skip_segments=skip_segments, extras=False,
                )
                ydl_opts['enable_file_urls'] = local_files
                # Same fallback ladder as separate-track downloads: the
                # matched runner-ups ride along, so one dead primary costs the
                # merge one track at most (BE-002).
                try:
                    await _fetch_with_fallback(
                        [track['url']] + list(track.get('url_alternatives') or []),
                        ydl_opts, f"Track {i+1} ({track.get('title', '?')})",
                        download_id=download_id,
                    )
                except Exception as e:
                    from yt_dlp.utils import DownloadCancelled as _DC2
                    if isinstance(e, _DC2):
                        raise
                    app_logger.warning(f"Track {i+1} download raised: {e}")
                progress.finish(i)

        try:
            # Every worker is waited for before the folder is removed, also
            # after a cancel, so none is left writing into it.
            outcomes = await asyncio.gather(
                *[fetch(i, t) for i, t in enumerate(tracks) if t.get('url')],
                return_exceptions=True,
            )
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

            # Collected in album order, whatever order they finished in.
            for i, track in enumerate(tracks):
                if not track.get('url'):
                    await _warn(
                        progress_callback,
                        f"Track {i+1} ({track.get('title', '?')}) has no URL — skipped"
                    )
                    continue
                temp_template = str(temp_dir / f"track_{i:03d}")
                f = _find_output(temp_template, download_type, ext, bitrate)
                if f:
                    downloaded_files.append(f)
                    downloaded_tracks.append(track)
                    # Cut songs are shorter than the site says, and the chapters
                    # of the merged file are placed by these lengths.
                    if skip_segments or not track.get('duration'):
                        from backend.utils.ffmpeg_handler import get_media_duration
                        dur = get_media_duration(f)
                        tracks[i]['duration'] = dur or track.get('duration') or 0
                else:
                    track_title = track.get('title', f'track {i+1}')
                    await _warn(
                        progress_callback,
                        f"Track {i+1} ({track_title}) failed to download — skipped in the merge"
                    )

                if download_type == 'cover_audio':
                    for img_ext in ('jpg', 'png', 'webp'):
                        cf = find_downloaded_file(temp_template, img_ext)
                        if cf:
                            downloaded_covers.append(cf)
                            break

            if not downloaded_files:
                raise ValueError(
                    "No tracks were downloaded successfully. "
                    "All playlist tracks may have failed — check the logs for details."
                )

            if progress_callback:
                # Merging is CPU-bound and its duration doesn't follow from the
                # download rate, so the estimate stops here rather than lying.
                await progress_callback(75, "Merging tracks...", speed='', eta='')

            if download_type == 'audio':
                from backend.utils.ffmpeg_handler import get_media_info
                note = _low_source_note(get_media_info(str(downloaded_files[0])), bitrate)
                if note:
                    await _warn(progress_callback, note)

            merge_bitrate = bitrate
            merge_ext = ext
            if _keeps_original(download_type, bitrate):
                # The tracks kept their own codec, so the merged file needs a
                # container that can actually hold it — and the encoder must
                # not be handed the literal word "original" as a bitrate.
                merge_ext = Path(downloaded_files[0]).suffix.lstrip('.') or ext
                merge_bitrate = ''

            # The engine reports its own 0-100; fitted into what's left of the
            # bar so it doesn't jump from 75% back to 10% (BE-023).
            merge_progress = _scaled_progress(progress_callback, 75, 99)

            output_filename = get_album_filename(artist, album, merge_ext)
            output_path = reserve_unique_file(download_dir / output_filename)
            # Until the job succeeds the merged file is a leftover to remove
            # on cancel or failure, like the temp dir it is built from (BE-024).
            _register_temp(download_id, 'stem', output_path)

            if download_type == 'audio':
                ok = await concatenate_audio(
                    downloaded_files, str(output_path), downloaded_tracks,
                    add_chapters=True, progress_callback=merge_progress,
                    crossfade=crossfade, crossfade_duration=crossfade_duration,
                    bitrate=merge_bitrate,
                )
            elif download_type == 'video':
                ok = await concatenate_video(
                    downloaded_files, str(output_path), fmt,
                    progress_callback=merge_progress,
                    crossfade=crossfade, crossfade_duration=crossfade_duration,
                    tracks_meta=downloaded_tracks,
                )
            elif download_type == 'cover_audio':
                cover_file = await _resolve_cover_file(
                    cover_id, downloaded_covers, metadata.get('thumbnail', ''),
                    str(temp_dir / 'album_cover.jpg'),
                    release_first=metadata.get('platform') == 'spotify',
                )
                if not cover_file:
                    raise RuntimeError(NO_COVER)

                async with _render_slots():
                    ok = await create_cover_audio_video(
                        downloaded_files,
                        cover_file,
                        str(output_path),
                        downloaded_tracks,
                        album_meta=_album_meta(metadata, album, artist, album=album),
                        cover_ratio=cover_settings.get('ratio', '1:1') if cover_settings else '1:1',
                        cover_resolution=cover_settings.get('resolution', 'original') if cover_settings else 'original',
                        cover_background=(cover_settings or {}).get('background', 'blur'),
                        cover_blur=(cover_settings or {}).get('blur', 50),
                        add_chapters=True,
                        progress_callback=merge_progress,
                        crossfade=crossfade,
                        crossfade_duration=crossfade_duration,
                        bitrate=bitrate,
                    )
            else:
                ok = False

            if not ok:
                raise RuntimeError("Concatenation failed")

            # Merging drops per-track cover art (the crossfade/concat re-encode
            # doesn't carry it), and audio concat leaves album/year/genre empty.
            # Stamp the curated tags plus the album cover onto the merged file.
            # MKV takes the cover as an attachment, WebM can't embed art at all.
            am = _album_meta(metadata, album, artist, album=album)
            out_ext = output_path.suffix.lower()
            if download_type in ('audio', 'video') and output_path.exists():
                merged_cover = None
                if out_ext == '.webm':
                    await _warn(progress_callback, _WEBM_COVER_NOTE)
                else:
                    merged_cover = await _resolve_cover_file(
                        None, downloaded_covers, metadata.get('thumbnail', ''),
                        str(temp_dir / 'album_cover.jpg'),
                        release_first=metadata.get('platform') == 'spotify',
                    )
                if out_ext == '.mkv':
                    if merged_cover:
                        loop = asyncio.get_running_loop()
                        if not await loop.run_in_executor(
                            None, attach_cover_to_mkv, str(output_path), merged_cover
                        ):
                            app_logger.warning("Could not attach cover to merged MKV")
                else:
                    # mp3/flac/m4a/mp4 all embed via mutagen; unsupported
                    # extensions are skipped inside write_tags.
                    write_tags(str(output_path), **am, cover_path=merged_cover,
                               clear_track=metadata.get('platform') == 'spotify')
                await _tag_video(output_path, am)
            if download_type == 'cover_audio':
                _embed_mp4_cover(output_path, cover_file, am)
                if out_ext == '.webm':
                    await _warn(progress_callback, _WEBM_COVER_NOTE)

            file_size = os.path.getsize(str(output_path)) if output_path.exists() else 0

            return {
                'file_path': str(output_path),
                'file_size': file_size,
                'track_count': len(downloaded_files),
                'artist': artist,
                'album': album,
            }

        finally:
            import shutil
            if temp_dir.exists():
                shutil.rmtree(temp_dir, ignore_errors=True)

    else:
        # Reserve atomically: two downloads of the same album must never share
        # a directory (BE-003), and mkdir is the only portable atomic create.
        album_folder = reserve_playlist_folder(download_dir, artist, album)
        # The whole folder is temporary until the download succeeds. A failed
        # attempt's finished tracks used to stay behind: the retry reserves a
        # fresh "(1)" folder and nothing records the first one (BE-021).
        _register_temp(download_id, 'dir', album_folder)
        if on_folder:
            on_folder(str(album_folder))
        finished = {}
        # What a restart cut off comes first, then the finished album this one
        # corrects. In a WebM job a song's sound and its video share a name.
        for source, cut_off in ((partial_folder, True), (reuse_from, False)):
            if not source:
                continue
            usable = [] if cut_off and download_type == 'cover_audio' and ext == 'webm' else tracks
            skip = set(finished) | (set() if cut_off else set(redo or []))
            finished.update(await asyncio.get_running_loop().run_in_executor(
                None, _bring_finished_songs, Path(source), album_folder, usable,
                skip, cut_off))

        # Tracks matched one-by-one to unrelated sources (a Spotify album, whose
        # songs each live on a different YouTube upload) have no single playlist
        # URL to walk — they are fetched individually instead.
        per_track = []
        if metadata.get('per_track_urls'):
            per_track = await _download_each_track(
                tracks, album_folder, download_type, fmt, bitrate,
                progress_callback,
                download_id=download_id,
                quality=quality,
                skip_segments=skip_segments,
                finished=finished,
            )
        elif finished and len(finished) >= len(tracks):
            pass   # every song was already there
        else:
            # Each file is numbered by the song's place on the album, so a
            # partial selection sorts alongside the rest and songs fetched side
            # by side can't take each other's number.
            numbers = selected_indices or list(range(
                1, min(track_count or 0, settings.MAX_PLAYLIST_TRACKS) + 1))
            numbers = [n for n in numbers if n not in finished]
            workers = min(_parallel_tracks(metadata.get('platform')), len(numbers) or 1)

            loop = asyncio.get_running_loop()
            position = {int(t.get('index') or n): n - 1 for n, t in enumerate(tracks, 1)}
            progress = _AlbumProgress(tracks, track_count, progress_callback, loop, 95)
            for number in finished:
                progress.finish(position.get(number, number - 1))

            def hook(d):
                info = d.get('info_dict') or {}
                number = info.get('playlist_index') or info.get('playlist_autonumber') or 1
                i = position.get(number, number - 1)
                if d['status'] == 'downloading':
                    progress.downloading(i, d)
                elif d['status'] == 'finished':
                    progress.finish(i)

            cancelled = _cancel_event(download_id)

            def before_each(info, *, incomplete=False):
                # Progress hooks only run during a transfer. Without this, a
                # worker between songs would start the next one after a cancel.
                _raise_if_set(cancelled)

            def _download(items: Optional[list], errors: _YdlErrorLog):
                ydl_opts = get_ydl_opts(
                    download_type, fmt, bitrate,
                    str(album_folder / '%(playlist_index,autonumber)03d - %(title)s.%(ext)s'),
                    quality=quality, skip_segments=skip_segments)
                if items:
                    ydl_opts['playlist_items'] = ','.join(str(n) for n in items)
                else:
                    # The tracklist was capped at MAX_PLAYLIST_TRACKS when it was
                    # read; the download has to stop at the same place (BE-025).
                    ydl_opts['playlistend'] = settings.MAX_PLAYLIST_TRACKS
                # One private, deleted or region-locked video must not abort the
                # rest of the album. As a library yt-dlp raises on the first bad
                # entry unless told otherwise — its CLI defaults to this (BE-020).
                ydl_opts['ignoreerrors'] = 'only_download'
                ydl_opts['logger'] = errors
                ydl_opts['enable_file_urls'] = local_files
                ydl_opts['match_filter'] = before_each
                ydl_opts['progress_hooks'] = [hook, make_cancel_hook(download_id)]
                with new_ydl(ydl_opts) as ydl:
                    ydl.download([url])

            _check_cancelled(download_id)
            track_errors = _YdlErrorLog()
            if workers == 1:
                await loop.run_in_executor(
                    _download_pool, _download,
                    numbers if finished else (selected_indices or None), track_errors)
            else:
                # The longest songs go first, each to whoever has least to do.
                length = {int(t.get('index') or n): t.get('duration') or 0
                          for n, t in enumerate(tracks, 1)}
                shares, load = [[] for _ in range(workers)], [0] * workers
                for n in sorted(numbers, key=lambda n: -length.get(n, 0)):
                    least = load.index(min(load))
                    shares[least].append(n)
                    load[least] += length.get(n, 0) or 1
                logs = [_YdlErrorLog() for _ in shares]
                results = await asyncio.gather(*[
                    loop.run_in_executor(_download_pool, _download, share, log)
                    for share, log in zip(shares, logs)
                ], return_exceptions=True)
                _check_cancelled(download_id)
                failed = any(isinstance(r, BaseException) for r in results)
                track_errors.messages = [m for log in logs for m in log.messages]
                blocked = any(is_bot_check(m) for m in track_errors.messages)
                if not blocked and (failed or any(
                        not _is_permanently_gone(m) for m in track_errors.messages)):
                    # Too fast for the site, or an address that ran out: what's
                    # missing is asked for anew, one by one.
                    have = {f.name.partition(' - ')[0] for f in _album_media_files(album_folder)}
                    missing = [n for n in numbers if f'{n:03d}' not in have]
                    if missing:
                        app_logger.warning(
                            f"{len(missing)} track(s) refused side by side, retrying one by one")
                        forget_reads()
                        refused = any('429' in m for m in track_errors.messages)
                        if refused and metadata.get('platform') == 'bandcamp':
                            # It refuses the whole network for minutes, and
                            # asking again sooner makes that longer.
                            await wait_for_bandcamp(progress_callback)
                        else:
                            await asyncio.sleep(5 if refused else 1)
                        _check_cancelled(download_id)
                        track_errors = _YdlErrorLog()
                        await loop.run_in_executor(
                            _download_pool, _download, missing, track_errors)
            _check_cancelled(download_id)

            if track_errors.messages:
                if len(_album_media_files(album_folder)) <= len(finished):
                    # Nothing came down at all — surface yt-dlp's own reason so
                    # the queue can still tell a dead album from a flaky network.
                    raise RuntimeError(track_errors.messages[0])
                skipped = len(track_errors.messages)
                first = track_errors.messages[0]
                await _warn(
                    progress_callback,
                    f"{skipped} track(s) could not be downloaded and were "
                    # yt-dlp's bot-check text suggests --cookies flags (BE-040).
                    f"skipped: {explain_ydl_error(first) if is_bot_check(first) else _short_ydl_error(first)}"
                    + (" (and others)" if skipped > 1 else "")
                )

        IMAGE_EXTS = {'.jpg', '.jpeg', '.png', '.webp', '.gif'}

        if download_type == 'cover_audio':
            cs = cover_settings or {}
            # Videos brought over from an earlier run are already finished.
            audio_files = sorted(
                f for f in _album_media_files(album_folder)
                if not (f in finished.values() and f.suffix == f'.{ext}'))

            cover_path = await _resolve_cover_file(
                cover_id,
                [str(f) for f in sorted(album_folder.iterdir())
                 if f.suffix.lower() in IMAGE_EXTS],
                metadata.get('thumbnail', ''),
                str(album_folder / '_album_cover.jpg'),
                release_first=metadata.get('platform') == 'spotify',
            )
            if audio_files and not cover_path:
                raise RuntimeError(NO_COVER)

            titles = {
                int(t.get('index') or n): (t.get('title') or '').strip()
                for n, t in enumerate(tracks, 1)
            }
            artists = {
                int(t.get('index') or n): _song_artist(t, metadata)
                for n, t in enumerate(tracks, 1)
            }
            if audio_files:
                # Once here, so the songs all find it ready.
                await process_cover_image(
                    cover_path, cs.get('ratio', '1:1'), cs.get('resolution', 'original'),
                    background=cs.get('background', 'blur'), blur=cs.get('blur', 50))
            failed = []
            made = 0

            async def make_video(i: int, audio_file: Path):
                nonlocal made
                number, _, rest = audio_file.stem.partition(' - ')
                # Prefer the cleaned title from the metadata; the filename
                # carries yt-dlp's raw one, "Artist - Song" prefix and all.
                track_title = (
                    (titles.get(int(number)) if number.isdigit() else '')
                    or rest or audio_file.stem
                )
                song_artist = (
                    artists.get(int(number)) if number.isdigit() else '') or artist
                video_out = audio_file.with_suffix(f'.{ext}')
                # A WebM source rendered to WebM has the same name, so the
                # video is written beside it and moved over at the end.
                rendering = album_folder / f'_render_{i:03d}.{ext}'
                meta = _album_meta(metadata, track_title, song_artist, album=album)
                place = {
                    'track': int(number) if number.isdigit() else 0,
                    'track_total': int(metadata.get('album_track_count') or track_count or 0),
                }
                async with _render_slots():
                    _check_cancelled(download_id)
                    try:
                        ok = await create_cover_audio_video(
                            audio_files=[str(audio_file)],
                            cover_path=cover_path,
                            output_path=str(rendering),
                            tracks_meta=[{'title': track_title, 'artist': song_artist, 'duration': 0}],
                            album_meta=meta,
                            cover_ratio=cs.get('ratio', '1:1'),
                            cover_resolution=cs.get('resolution', 'original'),
                            cover_background=cs.get('background', 'blur'),
                            cover_blur=cs.get('blur', 50),
                            add_chapters=False,
                            bitrate=bitrate,
                        )
                        if ok:
                            await asyncio.get_running_loop().run_in_executor(
                                None, _embed_mp4_cover, rendering, cover_path,
                                {**meta, **place})
                    except Exception as e:
                        app_logger.error(f"cover_audio merge failed for {audio_file.name}: {e}")
                        ok = False
                # Either way the bare audio goes: it is not what was asked
                # for, and left behind it used to pass as the finished track.
                audio_file.unlink(missing_ok=True)
                if ok:
                    os.replace(rendering, video_out)
                else:
                    rendering.unlink(missing_ok=True)
                    failed.append(track_title)
                made += 1
                if progress_callback:
                    await progress_callback(
                        95 + 4 * made / len(audio_files),
                        f"Made video {made}/{len(audio_files)}",
                        speed='', eta='',
                    )

            outcomes = await asyncio.gather(
                *[make_video(i, f) for i, f in enumerate(audio_files)],
                return_exceptions=True)
            for outcome in outcomes:
                if isinstance(outcome, BaseException):
                    raise outcome

            if failed and len(failed) == len(audio_files):
                raise RuntimeError(
                    f"The cover and audio could not be combined into {ext.upper()} "
                    "for any track."
                )
            if failed:
                await _warn(
                    progress_callback,
                    f"{len(failed)} track(s) could not be made into {ext.upper()} "
                    f"and were left out: {', '.join(failed[:3])}"
                    + ('...' if len(failed) > 3 else ''),
                )
            if ext == 'webm' and audio_files:
                await _warn(progress_callback, _WEBM_ALBUM_COVER_NOTE)

            # AIMP (and most music players) fall back to a sidecar cover.jpg /
            # cover.png in the same folder when a file's own tags don't carry
            # cover art — and MKV cover attachments specifically don't surface
            # in AIMP. Keep the cover as cover.<ext> in the album folder so
            # MKV cover+audio outputs still get album art in player libraries.
            sidecar_kept: Optional[Path] = None
            if cover_path and os.path.exists(cover_path):
                src = Path(cover_path)
                img_ext = src.suffix.lower()
                if img_ext not in ('.jpg', '.jpeg', '.png'):
                    img_ext = '.jpg'  # other formats are unreliable as sidecars
                target = album_folder / f'cover{img_ext}'
                try:
                    if src.resolve() != target.resolve():
                        # Converted, not copied: a .webp/.gif upload copied
                        # byte-for-byte left WebP data in cover.jpg (BE-036).
                        save_cover_as(str(src), str(target))
                    sidecar_kept = target
                except Exception as e:
                    app_logger.warning(f"sidecar cover.jpg copy failed: {e}")

            for img_file in album_folder.iterdir():
                if (img_file.suffix.lower() in IMAGE_EXTS
                        and (sidecar_kept is None or img_file != sidecar_kept)):
                    try:
                        img_file.unlink()
                    except Exception:
                        pass
        else:
            for img_file in album_folder.iterdir():
                if img_file.suffix.lower() in IMAGE_EXTS:
                    try:
                        img_file.unlink()
                        app_logger.debug(f"Removed stray thumbnail: {img_file.name}")
                    except Exception:
                        pass

            # WebM tracks can't carry embedded art — leave a sidecar cover.jpg
            # in the album folder (players fall back to it) and tell the user.
            if download_type == 'video' and fmt == 'webm':
                sidecar = await _resolve_cover_file(
                    None, [], metadata.get('thumbnail', ''),
                    str(album_folder / 'cover.jpg'),
                )
                if sidecar:
                    app_logger.info(f"Sidecar cover saved for WebM album: {sidecar}")
                await _warn(progress_callback, _WEBM_ALBUM_COVER_NOTE if sidecar
                            else _WEBM_COVER_NOTE)

            # For audio mode, yt-dlp tagged each track individually but
            # left album empty. Stamp album/year/genre on every track using
            # the playlist-level metadata.
            if download_type == 'audio':
                AUDIO_TAG_EXTS = {'.mp3', '.flac', '.m4a', '.aac', '.ogg', '.opus'}
                if per_track:
                    # Every tag on these files came from a YouTube upload that
                    # merely sounds like the song: the title would read
                    # "Artist - Song (Official Video)" and the cover would be a
                    # frame of that video. Replace the lot with what the album
                    # actually is — this is the whole point of routing through
                    # a source that knows the real tracklist.
                    cover = await _resolve_cover_file(
                        None, [], metadata.get('thumbnail', ''),
                        str(album_folder / '_album_cover.jpg'),
                    )
                    for track, track_path in per_track:
                        write_tags(
                            track_path,
                            title=track.get('title', ''),
                            artist=track.get('artist') or artist,
                            album=album,
                            album_artist=artist,
                            year=metadata.get('year', '') or '',
                            genre=metadata.get('genre', '') or '',
                            cover_path=cover,
                            track=int(track.get('index') or 0),
                            # The album's real length, not how many of it was
                            # ticked — "5/3" would be nonsense.
                            track_total=int(
                                metadata.get('album_track_count') or track_count
                            ),
                        )
                    if cover and os.path.exists(cover):
                        try:
                            os.remove(cover)
                        except OSError:
                            pass
                else:
                    for audio_file in album_folder.iterdir():
                        if audio_file.is_file() and audio_file.suffix.lower() in AUDIO_TAG_EXTS:
                            # Leave title and artist alone — yt-dlp populated them
                            # per-track. We just fill in the missing album-level fields
                            # and the place on the album, which YouTube doesn't give.
                            number = audio_file.stem.partition(' - ')[0]
                            write_tags(
                                str(audio_file),
                                track=int(number) if number.isdigit() else 0,
                                track_total=int(
                                    metadata.get('album_track_count') or track_count or 0),
                                album=album,
                                album_artist=artist,
                                year=metadata.get('year', '') or '',
                                genre=metadata.get('genre', '') or '',
                            )

        files = _album_media_files(album_folder)

        if not files:
            import shutil
            shutil.rmtree(str(album_folder), ignore_errors=True)
            raise RuntimeError(
                f"No media files were downloaded into {album_folder}. "
                "All tracks may have failed. Check yt-dlp logs for details."
            )

        total_size = sum(f.stat().st_size for f in files)

        return {
            'file_path': str(album_folder),
            'file_size': total_size,
            'track_count': len(files),
            'artist': artist,
            'album': album,
        }
