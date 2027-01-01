import sqlite3
import asyncio
import threading
import uuid
import json
import shutil
from pathlib import Path
from typing import Dict, Optional
from backend.db_models import get_db, row_to_dict
from backend.utils.free_album import use_free_album
from backend.utils.site_reads import forget_reads
from backend.utils.ydl_opts_builder import explain_ydl_error, get_ydl_opts, is_bot_check
from backend.downloader import (
    download_single, download_playlist, verify_delivery, NOT_A_VIDEO,
    cleanup_partials, discard_temp_entries,
    take_temp_entries, remove_temp_entries, late_cleanup_entries,
    request_cancel, _clear_cancel, _cancel_event, _register_temp,
    wait_for_bandcamp,
)
from backend.discography import busy_left
from backend.metadata_handler import extract_metadata
from backend.logger import app_logger
from backend.utils.file_organizer import format_file_size
from backend.config import settings
from backend.utils.edits import apply_edits, apply_edits_to_files

UPDATABLE_COLUMNS = frozenset({
    'status', 'progress', 'speed', 'eta', 'file_path',
    'file_size', 'error_message', 'warnings', 'lyrics', 'media_info',
    'youtube_url', 'request', 'matches',
})

# Failures a second attempt can never fix — retrying them just re-downloads
# the audio to hit the same wall. Anything not listed here is treated as
# transient (network, expired URL, HTTP 416 from a stale range) and retried.
PERMANENT_ERROR_MARKERS = (
    'cover image not found',
    # yt-dlp words this three different ways depending on where it noticed:
    # "Video unavailable", "This video is not available", "... is unavailable".
    'video unavailable',
    'is not available',
    'is unavailable',
    'private video',
    'members-only',
    'sign in to confirm your age',
    'removed by the uploader',
    'account associated with this video has been terminated',
    'unsupported url',
    'requested format is not available',
    'no video formats found',
    NOT_A_VIDEO,
    # YouTube's IP-wide bot check: a second run fails the same way (BE-037).
    'not a bot',
)


def _is_permanent_error(err: Exception) -> bool:
    msg = str(err).lower()
    return any(marker in msg for marker in PERMANENT_ERROR_MARKERS)


def _bandcamp_refused(metadata: dict, err: Exception) -> bool:
    return metadata.get('platform') == 'bandcamp' and 'HTTP Error 429' in str(err)


active_downloads: Dict[str, asyncio.Task] = {}
download_states: Dict[str, dict] = {}
_cleanup_tasks: set = set()
_dl_semaphore: asyncio.Semaphore | None = None
_song_semaphore: asyncio.Semaphore | None = None


def _get_semaphore() -> asyncio.Semaphore:
    global _dl_semaphore
    if _dl_semaphore is None:
        _dl_semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT_DOWNLOADS)
    return _dl_semaphore


def _slots_for(download_params: dict) -> asyncio.Semaphore:
    """Single SoundCloud and Bandcamp songs don't queue behind albums. YouTube
    keeps to the lower limit, because it answers haste with its bot check."""
    global _song_semaphore
    metadata = download_params.get('metadata') or {}
    if metadata.get('is_playlist') or metadata.get('platform') not in ('soundcloud', 'bandcamp'):
        return _get_semaphore()
    if _song_semaphore is None:
        _song_semaphore = asyncio.Semaphore(settings.MAX_CONCURRENT_SONGS)
    return _song_semaphore


async def _take_slot(download_params: dict) -> asyncio.Semaphore:
    """Wait for a free place, and for Bandcamp when it refuses requests."""
    slots = _slots_for(download_params)
    bandcamp = (download_params.get('metadata') or {}).get('platform') == 'bandcamp'
    while True:
        await slots.acquire()
        left = busy_left() if bandcamp else 0
        if not left:
            return slots
        # Others can use the place in the meantime.
        slots.release()
        await asyncio.sleep(left + 1)


def create_download_record(
    url: str,
    platform: str,
    download_type: str,
    fmt: str,
    bitrate: str,
    metadata: dict,
    concatenate: bool = False,
    cover_settings: Optional[dict] = None,
    source: str = 'manual',
    include_description: bool = False,
    batch_id: Optional[str] = None,
    keep_file: bool = False,
) -> str:
    download_id = str(uuid.uuid4())
    db = get_db()
    try:
        db.execute("""
            INSERT INTO downloads
            (id, url, platform, title, artist, album, duration, thumbnail_url,
             download_type, format, bitrate, status, progress, is_playlist,
             playlist_count, is_concatenated, cover_settings, source, tags,
             release_date, artist_url, include_description, batch_id, keep_file,
             created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'queued', 0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, datetime('now'))
        """, (
            download_id, url, platform,
            metadata.get('title', ''), metadata.get('artist', ''),
            metadata.get('album', ''), metadata.get('duration') or metadata.get('total_duration', 0),
            metadata.get('thumbnail', ''),
            download_type, fmt, bitrate,
            1 if metadata.get('is_playlist') else 0,
            metadata.get('track_count', 0),
            1 if concatenate else 0,
            json.dumps(cover_settings) if cover_settings else None,
            source,
            json.dumps(metadata.get('tags') or []),
            metadata.get('release_date', '') or '',
            metadata.get('artist_url', '') or '',
            1 if include_description else 0,
            batch_id,
            1 if keep_file else 0,
        ))
        db.commit()
    finally:
        db.close()

    return download_id


def update_download_status(
    download_id: str,
    status: str,
    progress: float = None,
    speed: str = None,
    eta: str = None,
    file_path: str = None,
    file_size: int = None,
    error_message: str = None,
    warnings: list = None,
    lyrics: list = None,
    media_info: dict = None,
    youtube_url: str = '',
    matches: list = None,
    keep_request: bool = False,
):
    updates = {}
    updates['status'] = status
    if progress is not None:
        updates['progress'] = progress
    if speed is not None:
        updates['speed'] = speed
    if eta is not None:
        updates['eta'] = eta
    if file_path is not None:
        updates['file_path'] = file_path
    if file_size is not None:
        updates['file_size'] = file_size
    if error_message is not None:
        updates['error_message'] = error_message
    if warnings:
        updates['warnings'] = json.dumps(warnings)
    if lyrics:
        updates['lyrics'] = json.dumps(lyrics)
    if youtube_url:
        updates['youtube_url'] = youtube_url
    if media_info:
        updates['media_info'] = json.dumps(media_info)
    if status == 'completed':
        updates["completed_at"] = "datetime('now')"
    if matches:
        updates['matches'] = json.dumps(matches)
    if status in ('completed', 'cancelled', 'cleaned') and not keep_request:
        updates['request'] = None   # nothing left to retry
    if status in ('completed', 'error', 'cancelled', 'cleaned'):
        # Nothing is still being estimated once the job has stopped — leaving
        # the last figure behind would show "2m 30s left" next to "Done".
        updates['speed'] = ''
        updates['eta'] = ''

    for col in updates:
        if col != "completed_at" and col not in UPDATABLE_COLUMNS and col != 'status':
            app_logger.warning(f"Skipping non-updatable column: {col}")

    fields = []
    values = []
    for col, val in updates.items():
        if col == "completed_at":
            fields.append(f"{col} = datetime('now')")
        else:
            fields.append(f"{col} = ?")
            values.append(val)

    values.append(download_id)
    db = get_db()
    try:
        db.execute(
            f"UPDATE downloads SET {', '.join(fields)} WHERE id = ?",
            values
        )
        db.commit()
    finally:
        db.close()

    if download_id in download_states:
        state = download_states[download_id]
        # Read speed/eta back out of `updates` rather than the parameters, so
        # the deliberate blanking a terminal status performs above is mirrored
        # here too — `speed or existing` would quietly keep the stale value.
        state.update({
            'status': status,
            'progress': progress if progress is not None else state.get('progress', 0),
            'speed': updates.get('speed', speed or state.get('speed', '')),
            'eta': updates.get('eta', eta or state.get('eta', '')),
            # One schema everywhere: the frontend and the DB-backed fallback
            # both read `error_message` (FE-002).
            'error_message': (
                error_message if error_message is not None
                else state.get('error_message')
            ),
        })


def _record_progress(download_id: str, progress: float, speed: str, eta: str):
    """Store how far a running job is.

    Reports from download threads can arrive after the job has ended, so only a
    row that still says it is downloading is touched.
    """
    db = get_db()
    try:
        db.execute(
            "UPDATE downloads SET progress = ?, speed = ?, eta = ? "
            "WHERE id = ? AND status = 'downloading'",
            (progress, speed, eta, download_id))
        db.commit()
    except sqlite3.OperationalError as e:
        app_logger.warning(f"Progress not saved: {e}")   # no reason to lose a download
    finally:
        db.close()


def update_download_metadata(download_id: str, metadata: dict):
    """Rewrite a queued row's descriptive columns once real metadata arrives.

    Discography albums are queued from a listing page that only reports a URL
    and (sometimes) a title, so the row starts out with placeholders.
    """
    db = get_db()
    try:
        db.execute("""
            UPDATE downloads SET
                title = ?, artist = ?, album = ?, duration = ?,
                thumbnail_url = ?, is_playlist = ?, playlist_count = ?,
                tags = ?, release_date = ?, artist_url = ?,
                is_concatenated = CASE WHEN ? THEN is_concatenated ELSE 0 END
            WHERE id = ?
        """, (
            metadata.get('title', ''),
            metadata.get('artist', ''),
            metadata.get('album', ''),
            metadata.get('duration') or metadata.get('total_duration', 0),
            metadata.get('thumbnail', ''),
            1 if metadata.get('is_playlist') else 0,
            metadata.get('track_count', 0),
            json.dumps(metadata.get('tags') or []),
            metadata.get('release_date', '') or '',
            metadata.get('artist_url', '') or '',
            1 if metadata.get('is_playlist') else 0,
            download_id,
        ))
        db.commit()
    except Exception as e:
        app_logger.error(f"Metadata refresh error [{download_id[:8]}]: {e}")
    finally:
        db.close()


async def _resolve_pending_metadata(download_id: str, url: str, placeholder: dict) -> dict:
    """Extract the real metadata for an album queued from a discography listing.

    Runs here rather than at enqueue time: extracting every album's tracklist
    inside the HTTP request would take minutes for a large discography and time
    the request out. Being inside the download semaphore also means the
    extractions are throttled the same way downloads are.
    """
    fresh = await extract_metadata(url)
    if not fresh or 'error' in fresh:
        raise RuntimeError(
            f"Could not read album metadata: {(fresh or {}).get('error', 'no metadata found')}"
        )

    fresh = dict(fresh)
    fresh['platform'] = placeholder.get('platform') or fresh.get('platform', '')
    # The listing page knows the artist even when a single album page doesn't.
    if not (fresh.get('artist') or '').strip():
        fresh['artist'] = placeholder.get('artist', '')

    update_download_metadata(download_id, fresh)
    app_logger.info(
        f"Resolved album metadata [{download_id[:8]}]: "
        f"{fresh.get('title')} ({fresh.get('track_count', 0)} tracks)"
    )
    return fresh


async def _resolve_spotify_matches(metadata: dict, url: str, progress_callback,
                                   sources: Optional[dict] = None):
    """Point each track at the YouTube upload that actually carries its audio.

    Spotify metadata says what the music is but not where to get it, so every
    track needs a search. That happens here — in the queue, inside the download
    semaphore — rather than at validation time, so pasting a link stays instant
    and a 50-track album doesn't time out an HTTP request.

    Returns (metadata, download_url). Tracks that can't be found anywhere are
    dropped with a visible note rather than failing the whole album.

    `sources` holds what an earlier run found or someone picked by hand, as
    {place: match}; those songs are not searched for again.
    """
    from backend.utils.yt_match import match_all, match_track, CandidateProbeError, Match

    known = {
        int(n): Match(m['url'], 1.0 if m.get('sure') else 0.0, m.get('found') or '',
                      m.get('channel') or '', m.get('found_duration') or 0,
                      options=m.get('options'))
        for n, m in (sources or {}).items() if m.get('url')
    }

    async def warn(message: str):
        if progress_callback:
            await progress_callback(None, '', warning=message)

    if not metadata.get('is_playlist'):
        title = metadata.get('title', '')
        try:
            match = known.get(1) or await match_track(
                title, metadata.get('artist', ''), int(metadata.get('duration') or 0)
            )
        except CandidateProbeError as e:
            # The probe failed for an infrastructure reason — the song may
            # well exist. Reporting it as "not found" would send the user
            # hunting for a copy problem that isn't there (BE-001).
            raise RuntimeError(
                f'YouTube extraction failed for "{title}" '
                f'({e.verdict.value}): {e.cause}. This is a network or '
                f'extractor problem, not a missing song.'
            ) from e
        if not match:
            raise RuntimeError(
                f'Couldn\'t find "{title}" on YouTube. Spotify\'s own audio is '
                'copy-protected, so Median needs the song to exist there too.'
            )
        if not match.is_confident:
            await warn(
                f'"{title}" may be the wrong version — closest match was '
                f'"{match.title}". Check before keeping it.'
            )
        app_logger.info(f"Matched {title!r} -> {match.url} ({match.confidence:.2f})")
        metadata = dict(metadata)
        metadata['url_alternatives'] = match.alternatives
        metadata['matches'] = [_match_record(1, metadata, match)]
        return metadata, match.url

    tracks = metadata.get('tracks') or []
    if not tracks:
        raise RuntimeError("That Spotify link has no tracks to download.")

    total = len(tracks)

    async def on_progress(done, count, _track, _match):
        if progress_callback:
            await progress_callback(
                (done / max(count, 1)) * 5,   # matching is the first 5% of the job
                f"Finding tracks on YouTube... {done}/{total}",
            )

    probe_failures = []
    numbers = [int(t.get('index') or n) for n, t in enumerate(tracks, 1)]
    unknown = [t for n, t in zip(numbers, tracks) if n not in known]
    searched = iter(await match_all(unknown, on_progress=on_progress,
                                    failures=probe_failures) if unknown else [])
    matches = [known[n] if n in known else next(searched) for n in numbers]
    probe_failed = {id(t) for t, _ in probe_failures}

    resolved, missing, shaky = [], [], []
    for track, match in zip(tracks, matches):
        title = track.get('title', '')
        if not match:
            # A track whose verification blew up is not a track that doesn't
            # exist — keep it out of the "couldn't be found" list (BE-001).
            if id(track) not in probe_failed:
                missing.append(title)
            continue
        found = dict(track)
        found['url'] = match.url
        # Somewhere to go if this upload turns out to be undownloadable.
        found['url_alternatives'] = match.alternatives
        resolved.append(found)
        if not match.is_confident:
            shaky.append(f'"{title}" (matched "{match.title}")')

    if not resolved:
        if missing == [] and probe_failures:
            # Every track failed verification — nothing was proven missing.
            _t0, err0 = probe_failures[0]
            raise RuntimeError(
                f'YouTube extraction failed while verifying these tracks '
                f'({err0.verdict.value}): {err0.cause}. This is a network or '
                f'extractor problem, not missing songs.'
            )
        raise RuntimeError(
            "None of these tracks could be found on YouTube. Spotify's own "
            "audio is copy-protected, so Median can only fetch songs that "
            "exist there too."
        )

    if probe_failures:
        titles = ', '.join((t.get('title') or '?') for t, _ in probe_failures[:3])
        bot = next((e for _, e in probe_failures if is_bot_check(e.cause)), None)
        await warn(
            f"{len(probe_failures)} track(s) could not be verified because "
            f"the YouTube extractor/network failed (not missing): {titles}"
            + ("..." if len(probe_failures) > 3 else "")
            # yt-dlp's own text suggests --cookies flags; say what works here (BE-040).
            + (f". {explain_ydl_error(bot.cause)}" if bot else "")
        )
    if missing:
        await warn(
            f"{len(missing)} track(s) couldn't be found on YouTube and were "
            f"skipped: {', '.join(missing[:5])}"
            + ("..." if len(missing) > 5 else "")
        )
    if shaky:
        await warn(
            f"{len(shaky)} track(s) may be the wrong version: "
            f"{'; '.join(shaky[:3])}" + ("..." if len(shaky) > 3 else "")
        )

    metadata = dict(metadata)
    metadata['matches'] = [
        _match_record(n, t, m) for n, t, m in zip(numbers, tracks, matches)]
    metadata['tracks'] = resolved
    metadata['track_count'] = len(resolved)
    metadata['total_duration'] = sum((t.get('duration') or 0) for t in resolved)
    # Tells the downloader to fetch these one at a time: they are unrelated
    # uploads, not entries of one playlist it can hand to yt-dlp wholesale.
    metadata['per_track_urls'] = True
    app_logger.info(
        f"Matched {len(resolved)}/{total} tracks "
        f"({len(shaky)} low confidence, {len(missing)} missing)"
    )
    return metadata, url


def _match_record(number: int, track: dict, match) -> dict:
    """One song and the upload used for it, for the "Versions" list."""
    return {
        'index': number,
        'title': track.get('title') or '', 'artist': track.get('artist') or '',
        'duration': int(track.get('duration') or 0),
        'url': match.url if match else '',
        'found': match.title if match else '',
        'channel': match.channel if match else '',
        'found_duration': match.duration if match else 0,
        'sure': bool(match and match.is_confident),
        'options': match.options if match else [],
    }


def _remember_in_request(download_id: str, key: str, value):
    """Add one thing to the stored job, for a run that has to pick it up."""
    db = get_db()
    try:
        db.execute("UPDATE downloads SET request = json_set(request, ?, ?) "
                   "WHERE id = ? AND request IS NOT NULL",
                   (f'$.{key}', value, download_id))
        db.commit()
    finally:
        db.close()


async def _find_words(metadata: dict, timed: bool, stop: threading.Event) -> tuple:
    """(Bandcamp's lyrics, the band's YouTube link, timed lyrics per song).

    Runs beside the download, which doesn't wait for it until the end. Nothing
    here can fail the job, and `stop` ends it when the job is over.
    """
    from backend.utils.lyrics_fetcher import fetch_bandcamp_lyrics, fetch_bandcamp_youtube
    from backend.utils.synced_lyrics import look_up_songs

    loop = asyncio.get_running_loop()

    async def run(wanted, empty, look, *args):
        if not wanted:
            return empty
        try:
            return await loop.run_in_executor(None, look, *args)
        except Exception as e:
            app_logger.warning(f"Lyrics fetch failed (non-fatal): {e}")
            return empty

    bandcamp = metadata.get('platform') == 'bandcamp'
    return await asyncio.gather(
        run(bandcamp, None, fetch_bandcamp_lyrics, metadata, stop.is_set),
        run(bandcamp, '', fetch_bandcamp_youtube, metadata),
        run(timed, None, look_up_songs, metadata, stop.is_set),
    )


DISK_IS_LOW = 'The disk is almost full. Save or delete finished downloads first.'


# The free space at which the disk took no more. Several disks joined into one
# folder each keep some space back, so they are full while it still counts as free.
full_at = 0


def disk_is_low() -> bool:
    """Too little room to start another album, with others still arriving."""
    disk = shutil.disk_usage(settings.UPLOAD_FOLDER)
    return disk.free < full_at + min(5 * 1024 ** 3, disk.total // 5)


async def _run_download(download_id: str, download_params: dict):
    url = download_params['url']
    download_type = download_params['download_type']
    fmt = download_params['format']
    bitrate = download_params.get('bitrate', '')
    quality = download_params.get('quality', '')
    metadata = download_params['metadata']
    concatenate = download_params.get('concatenate', False)
    cover_settings = download_params.get('cover_settings')
    cover_id = download_params.get('cover_id')
    crossfade = download_params.get('crossfade', False)
    crossfade_duration = download_params.get('crossfade_duration')
    selected_indices = download_params.get('selected_indices')
    edits = download_params.get('edits')
    skip_segments = bool(download_params.get('skip_segments'))
    finding_words = None
    free_folder = None
    words_stop = threading.Event()
    # The folder a restart left behind. Used once, because its name can belong
    # to another download as soon as it is gone.
    left_behind = [download_params.pop('partial_folder', None) or '']

    shown = apply_edits(metadata, edits)
    download_states[download_id] = {
        'id': download_id,
        'status': 'downloading',
        'progress': 0,
        'speed': '',
        'eta': '',
        'message': '',
        'total_tracks': metadata.get('track_count', 0),
        'is_playlist': bool(metadata.get('is_playlist')),
        'is_concatenated': bool(concatenate),
        'source': download_params.get('source', 'manual'),
        'title': shown.get('title', ''),
        'artist': shown.get('artist', ''),
        'format': fmt,
        'download_type': download_type,
        'thumbnail_url': metadata.get('thumbnail', ''),
        'warnings': [],
    }

    async def progress_callback(pct: float, message: str = '', warning: str = None,
                                speed: str = None, eta: str = None):
        state = download_states[download_id]
        if warning and warning not in state.setdefault('warnings', []):
            state['warnings'].append(warning)
        if state['status'] != 'downloading':
            return
        if pct is None:   # news that leaves the bar where it is
            if message:
                state.update(message=message, speed=speed or '', eta=eta or '')
            return
        state['progress'] = pct
        state['message'] = message
        # Only overwrite when the caller actually has a figure — a phase
        # that can't estimate (converting, tagging) passes None, and the
        # last known value is better than blanking the display.
        if speed is not None:
            state['speed'] = speed
        if eta is not None:
            state['eta'] = eta
        last = state.get('_last_db_pct', -1)
        if pct - last >= 5:
            state['_last_db_pct'] = pct
            await asyncio.get_running_loop().run_in_executor(
                None, _record_progress, download_id, pct,
                state.get('speed', ''), state.get('eta', ''),
            )
        app_logger.debug(f"[{download_id[:8]}] {pct:.0f}% - {message}")

    try:
        # Many releases of an artist can follow each other with nobody looking.
        if download_params.get('source') == 'discography' and disk_is_low():
            raise RuntimeError(DISK_IS_LOW)
        update_download_status(download_id, 'downloading', progress=0)
        _remember_in_request(download_id, 'starts', download_params.get('starts', 0) + 1)

        if metadata.get('needs_resolve'):
            download_states[download_id]['message'] = 'Reading album details...'
            try:
                found = await _resolve_pending_metadata(download_id, url, metadata)
            except Exception as e:
                if not _bandcamp_refused(metadata, e):
                    raise
                await wait_for_bandcamp(progress_callback)
                found = await _resolve_pending_metadata(download_id, url, metadata)
            metadata = found
            download_params['metadata'] = metadata
            # Merging was asked for all of the artist's releases; one song has
            # nothing to merge.
            concatenate = bool(concatenate and metadata.get('is_playlist'))
            download_states[download_id].update({
                'is_concatenated': concatenate,
                'title': metadata.get('title', ''),
                'artist': metadata.get('artist', ''),
                'total_tracks': metadata.get('track_count', 0),
                'is_playlist': bool(metadata.get('is_playlist')),
                'message': '',
            })

        wanted_songs = len(metadata.get('tracks') or [])

        # Spotify links carry no downloadable audio — resolve each track to
        # the YouTube upload that does before anything is fetched.
        download_url = url
        if metadata.get('needs_yt_match'):
            download_states[download_id]['message'] = 'Finding tracks on YouTube...'
            metadata, download_url = await _resolve_spotify_matches(
                metadata, url, progress_callback, download_params.get('sources')
            )
            download_params['metadata'] = metadata
            download_states[download_id].update({
                'total_tracks': metadata.get('track_count', 0),
                'message': '',
            })

        # After matching, which has to search for the names the site gave.
        metadata = apply_edits(metadata, edits)
        is_playlist = metadata.get('is_playlist', False)
        # Timed lyrics are matched by length. Where the download is what tells
        # the length, they are looked up after it instead.
        lengths_known = not skip_segments and (not is_playlist or all(
            t.get('duration') for t in metadata.get('tracks') or []))
        finding_words = asyncio.create_task(_find_words(
            metadata, download_type == 'cover_audio' and lengths_known, words_stop))

        async def get_free_album():
            """A free album that is only offered whole, in full quality."""
            nonlocal free_folder
            wanted = len(selected_indices or []) or wanted_songs
            if (metadata.get('platform') != 'bandcamp' or free_folder
                    or wanted * 2 < (metadata.get('album_track_count') or wanted_songs)):
                return
            free_folder = Path(settings.UPLOAD_FOLDER) / f'_concat_free_{uuid.uuid4().hex}'
            _register_temp(download_id, 'dir', free_folder)
            loop = asyncio.get_running_loop()
            started, shown_at = loop.time(), [0.0]

            def on_progress(done: int, total: int):
                now = loop.time()
                if now - shown_at[0] < 0.5:
                    return
                shown_at[0] = now
                share = f' {done * 100 // total}%' if total else ''
                asyncio.run_coroutine_threadsafe(progress_callback(
                    0, f'Getting the album in full quality...{share}',
                    speed=f'{format_file_size(int(done / max(now - started, 0.1)))}/s'), loop)
            fmt_wanted = get_ydl_opts(download_type, fmt, bitrate, '')['format']
            given = await loop.run_in_executor(
                None, use_free_album, download_url, fmt_wanted, free_folder,
                _cancel_event(download_id).is_set, on_progress)
            if given is None:
                await progress_callback(None, '', warning=(
                    "Bandcamp's full-quality file for this album couldn't be fetched, "
                    "so the songs come from its 128 kbps streams. Try again later "
                    "for the better file."))

        async def _attempt():
            if is_playlist:
                await get_free_album()
                return await download_playlist(
                    download_url, download_type, fmt, bitrate, metadata,
                    concatenate=concatenate,
                    progress_callback=progress_callback,
                    cover_settings=cover_settings,
                    cover_id=cover_id,
                    crossfade=crossfade,
                    crossfade_duration=crossfade_duration,
                    download_id=download_id,
                    selected_indices=selected_indices,
                    quality=quality,
                    skip_segments=skip_segments,
                    reuse_from=download_params.get('reuse_from') or '',
                    partial_folder=left_behind.pop() if left_behind else '',
                    redo=download_params.get('redo'),
                    on_folder=lambda folder: _remember_in_request(
                        download_id, 'partial_folder', folder),
                    local_files=bool(free_folder),
                )
            return await download_single(
                download_url, download_type, fmt, bitrate, metadata,
                progress_callback=progress_callback,
                cover_settings=cover_settings,
                cover_id=cover_id,
                download_id=download_id,
                quality=quality,
                skip_segments=skip_segments,
            )

        async def _verify(result):
            if edits:
                await asyncio.get_running_loop().run_in_executor(
                    None, apply_edits_to_files, result, metadata, edits, download_type)
            info, notes = await asyncio.get_running_loop().run_in_executor(
                None, verify_delivery, result, download_type, fmt, cover_settings, bitrate
            )
            wanted = metadata.get('duration') or 0
            got = info.get('duration') or 0
            if (not is_playlist and metadata.get('platform') == 'soundcloud'
                    and wanted > 45 and 0 < got < wanted * 0.6):
                notes.append(
                    f"SoundCloud only gave a {round(got)}-second preview of this "
                    "track. The full version needs a SoundCloud Go+ account."
                )
            for note in notes:
                await progress_callback(None, '', warning=note)
            return info

        # One automatic fresh retry: transient failures (expired URLs,
        # HTTP 416 from stale ranges, dropped connections) usually succeed
        # on a clean second attempt. Partials are deleted between attempts
        # so nothing stale gets resumed.
        try:
            result = await _attempt()
            media_info = await _verify(result)
        except asyncio.CancelledError:
            raise
        except Exception as first_err:
            if _stopping:
                raise
            cleanup_partials(download_id)
            _remember_in_request(download_id, 'partial_folder', None)
            if _is_permanent_error(first_err):
                raise
            app_logger.warning(
                f"Download attempt failed [{download_id[:8]}]: {first_err} — retrying once"
            )
            # Rewind progress bookkeeping, otherwise _last_db_pct from the
            # failed attempt suppresses DB writes until the retry passes it.
            download_states[download_id].update({
                'progress': 0, 'speed': '', 'eta': '',
                'message': 'Retrying after a failed attempt...',
                '_last_db_pct': -1,
            })
            forget_reads()
            if _bandcamp_refused(metadata, first_err):
                await wait_for_bandcamp(progress_callback)
            else:
                await asyncio.sleep(2)
            result = await _attempt()
            media_info = await _verify(result)

        # From here the file has its final name. A cancel still removes it.
        if result.get('file_path') and Path(result['file_path']).is_file():
            _register_temp(download_id, 'stem', result['file_path'])
        cancelled = _cancel_event(download_id)

        lyrics, youtube_url, songs = await finding_words

        # Embed the lyrics into the media tags too (USLT / ©lyr / LYRICS)
        # so music players display them per song. A cover video also gets them
        # as a subtitle track when timed lyrics exist.
        if download_type == 'cover_audio' and result.get('file_path'):
            try:
                from backend.utils.synced_lyrics import add_lyrics_to_download
                await progress_callback(99, "Adding lyrics...", speed='', eta='')
                tagged = await asyncio.get_running_loop().run_in_executor(
                    None, add_lyrics_to_download, result['file_path'], metadata, lyrics,
                    cancelled.is_set, songs,
                )
                if tagged:
                    app_logger.info(f"Lyrics added to {tagged} video(s)")
                    done = Path(result['file_path'])
                    if done.is_file():
                        result['file_size'] = done.stat().st_size
            except Exception as e:
                app_logger.warning(f"Adding lyrics failed (non-fatal): {e}")
        elif lyrics and result.get('file_path'):
            try:
                from backend.utils.tag_writer import embed_lyrics_into_download
                tagged = await asyncio.get_running_loop().run_in_executor(
                    None, embed_lyrics_into_download,
                    result['file_path'], lyrics, bool(concatenate),
                )
                if tagged:
                    app_logger.info(f"Lyrics embedded into {tagged} file(s)")
            except Exception as e:
                app_logger.warning(f"Lyrics tag embed failed (non-fatal): {e}")

        # Songs that didn't make it can be fetched later without the rest.
        if is_playlist and result.get('track_count') and wanted_songs > result['track_count']:
            media_info = {**media_info, 'missing': wanted_songs - result['track_count']}
        matches = metadata.get('matches')

        update_download_status(
            download_id, 'completed',
            progress=100,
            file_path=result.get('file_path'),
            file_size=result.get('file_size', 0),
            warnings=download_states[download_id].get('warnings'),
            lyrics=lyrics,
            media_info=media_info,
            youtube_url=youtube_url,
            matches=matches,
            keep_request=bool(matches or media_info.get('missing')),
        )

        # What was delivered, not what was asked for: "Original" audio keeps
        # the site's own format whichever button was lit.
        _add_to_history(download_id, metadata, url,
                        media_info.get('container') or fmt)

        download_states[download_id].update({
            'media_info': media_info, 'file_size': result.get('file_size', 0),
            **_match_summary(matches),
        })
        download_states[download_id]['status'] = 'completed'
        download_states[download_id]['progress'] = 100
        download_states[download_id]['message'] = 'Complete'
        app_logger.info(f"Download complete: {download_id[:8]} - {metadata.get('title')}")

    except asyncio.CancelledError:
        if _stopping:
            return   # the row stays as it is, and the next start picks it up
        update_download_status(download_id, 'cancelled')
        download_states[download_id]['status'] = 'cancelled'
        app_logger.info(f"Download cancelled: {download_id[:8]}")
        # The yt-dlp executor thread may still be writing: delete what's there
        # now, and again shortly after for what it writes before it notices
        # the cancel — a thumbnail or the first .part chunk (BE-031).
        entries = take_temp_entries(download_id)
        remove_temp_entries(entries, download_id)
        _schedule_late_cleanup(download_id, late_cleanup_entries(entries))
    except Exception as e:
        if _stopping:
            return
        error_msg = explain_ydl_error(str(e))
        if 'No space left on device' in str(e):
            global full_at
            full_at = shutil.disk_usage(settings.UPLOAD_FOLDER).free
            error_msg = DISK_IS_LOW
        cleanup_partials(download_id)
        _remember_in_request(download_id, 'partial_folder', None)
        update_download_status(download_id, 'error', error_message=error_msg)
        download_states[download_id]['status'] = 'error'
        download_states[download_id]['error_message'] = error_msg
        app_logger.error(f"Download error [{download_id[:8]}]: {error_msg}")
    finally:
        words_stop.set()
        if free_folder:
            shutil.rmtree(free_folder, ignore_errors=True)
        if finding_words:
            finding_words.cancel()
        discard_temp_entries(download_id)
        _clear_cancel(download_id)
        if download_id in active_downloads:
            del active_downloads[download_id]
        if _stopping:
            return
        t = asyncio.create_task(_deferred_state_cleanup(download_id))
        _cleanup_tasks.add(t)
        t.add_done_callback(_cleanup_tasks.discard)


async def process_download(download_id: str, download_params: dict):
    # Waiting for a slot sits outside _run_download's own cancel handling, so a
    # download cancelled while still queued has to be settled here — otherwise
    # it stays 'queued' and in active_downloads for good, which also holds its
    # discography batch open forever (BE-019).
    try:
        semaphore = await _take_slot(download_params)
    except asyncio.CancelledError:
        if _stopping:
            raise
        update_download_status(download_id, 'cancelled')
        _clear_cancel(download_id)
        active_downloads.pop(download_id, None)
        app_logger.info(f"Download cancelled before starting: {download_id[:8]}")
        raise
    try:
        await _run_download(download_id, download_params)
    finally:
        semaphore.release()


# Seconds after a cancel at which the temp paths are swept again.
LATE_CLEANUP_DELAYS = (10, 60)


def _schedule_late_cleanup(download_id: str, entries: list):
    if not entries:
        return

    async def sweep():
        loop = asyncio.get_running_loop()
        waited = 0
        for delay in LATE_CLEANUP_DELAYS:
            await asyncio.sleep(delay - waited)
            waited = delay
            await loop.run_in_executor(None, remove_temp_entries, entries, download_id)

    t = asyncio.create_task(sweep())
    _cleanup_tasks.add(t)
    t.add_done_callback(_cleanup_tasks.discard)


async def _deferred_state_cleanup(download_id: str, delay: int = 300):
    await asyncio.sleep(delay)
    download_states.pop(download_id, None)


def _add_to_history(download_id: str, metadata: dict, url: str, fmt: str):
    db = get_db()
    try:
        row = db.execute(
            "SELECT file_size FROM downloads WHERE id = ?", (download_id,)
        ).fetchone()
        file_size = row['file_size'] if row else 0

        db.execute("""
            INSERT INTO history (download_id, url, title, artist, platform, format, file_size)
            VALUES (?, ?, ?, ?, ?, ?, ?)
        """, (
            download_id, url,
            metadata.get('title', ''), metadata.get('artist', ''),
            metadata.get('platform', ''), fmt, file_size
        ))
        db.commit()
    except Exception as e:
        app_logger.error(f"History add error: {e}")
    finally:
        db.close()


async def enqueue_download(download_params: dict) -> str:
    metadata = download_params['metadata']
    platform = metadata.get('platform', detect_platform_from_params(download_params))

    download_id = create_download_record(
        url=download_params['url'],
        platform=platform,
        download_type=download_params['download_type'],
        fmt=download_params['format'],
        bitrate=download_params.get('bitrate', ''),
        metadata=apply_edits(metadata, download_params.get('edits')),
        concatenate=download_params.get('concatenate', False),
        cover_settings=download_params.get('cover_settings'),
        source=download_params.get('source', 'manual'),
        include_description=download_params.get('include_description', False),
        batch_id=download_params.get('batch_id'),
        # Discography albums are held from auto-cleanup until the combined zip
        # is fetched — otherwise the first albums expire while the last ones
        # are still downloading, and the zip would silently be incomplete.
        keep_file=download_params.get('keep_file', False),
    )

    db = get_db()
    try:
        db.execute("UPDATE downloads SET request = ? WHERE id = ?",
                   (json.dumps(download_params, default=str), download_id))
        db.commit()
    finally:
        db.close()

    task = asyncio.create_task(process_download(download_id, download_params))
    active_downloads[download_id] = task

    app_logger.info(f"Enqueued: {download_id[:8]} - {metadata.get('title', download_params['url'])}")
    return download_id


_stopping = False

# A job that was running each time the server went down may be what takes it
# down, so it is not started forever.
MAX_STARTS = 4


async def stop_downloads():
    """The server is shutting down: stop the transfers, keep the jobs."""
    global _stopping
    _stopping = bool(active_downloads)
    running = dict(active_downloads)
    for download_id, task in running.items():
        request_cancel(download_id)
        task.cancel()
    # Now rather than when the loop closes, so none of them sees its transfer
    # stop and takes that for a failure to clean up after.
    await asyncio.gather(*running.values(), return_exceptions=True)


def resume_downloads(ids: list) -> int:
    """Start again what a restart cut off, under the same ids."""
    global _stopping
    _stopping = False
    resumed = 0
    for download_id in ids:
        db = get_db()
        try:
            row = db.execute("SELECT request FROM downloads WHERE id = ?",
                             (download_id,)).fetchone()
            params = json.loads(row['request']) if row and row['request'] else None
            if not params or params.get('starts', 0) >= MAX_STARTS:
                continue
            db.execute(
                "UPDATE downloads SET status = 'queued', progress = 0, "
                "error_message = NULL, request = ? WHERE id = ?",
                (json.dumps(params), download_id))
            db.commit()
        except (ValueError, TypeError) as e:
            app_logger.warning(f"Could not resume {download_id[:8]}: {e}")
            continue
        finally:
            db.close()
        active_downloads[download_id] = asyncio.create_task(
            process_download(download_id, params))
        resumed += 1
    if resumed:
        app_logger.info(f"Resumed {resumed} download(s) after a restart")
    return resumed


def _forget_earlier_run(params: dict):
    """What belongs to one run of a job, not to the job."""
    for key in ('starts', 'partial_folder'):
        params.pop(key, None)


def get_matches(download_id: str) -> list:
    db = get_db()
    try:
        row = db.execute("SELECT matches FROM downloads WHERE id = ?",
                         (download_id,)).fetchone()
        return json.loads(row['matches']) if row and row['matches'] else []
    finally:
        db.close()


def _match_summary(matches) -> dict:
    """What a card needs to offer other versions."""
    matches = matches or []
    return {'matched': len(matches), 'unsure': sum(1 for m in matches if not m['sure'])}


async def redo_download(download_id: str, picks: Optional[dict] = None) -> Optional[dict]:
    """Run a finished job again for what it lacks. None when it can't be.

    Songs that are already right are copied, not downloaded. `picks` maps a
    song's place to the YouTube link to use for it instead.
    """
    db = get_db()
    try:
        row = db.execute(
            "SELECT request, title, artist, file_path, matches FROM downloads "
            "WHERE id = ? AND status = 'completed' AND request IS NOT NULL",
            (download_id,)).fetchone()
    finally:
        db.close()
    if not row:
        return None
    params = json.loads(row['request'])
    params.pop('batch_id', None)
    _forget_earlier_run(params)
    params['reuse_from'] = row['file_path'] or ''
    params['redo'] = sorted(picks or {})
    sources = {m['index']: m for m in json.loads(row['matches'] or '[]')}
    for number, url in (picks or {}).items():
        if number not in sources:
            return None
        song = sources[number]
        option = next((o for o in song.get('options') or [] if o['url'] == url), {})
        sources[number] = {**song, 'url': url, 'sure': True,
                           'found': option.get('title') or '',
                           'channel': option.get('channel') or '',
                           'found_duration': option.get('duration') or 0}
    params['sources'] = {str(n): m for n, m in sources.items()}
    new_id = await enqueue_download(params)
    return {'download_id': new_id, 'title': row['title'], 'artist': row['artist'],
            'batch_id': None}


async def retry_download(download_id: str) -> Optional[dict]:
    """Queue a failed download again as it was. None when it can't be."""
    db = get_db()
    try:
        # Claimed in one step, so two clicks don't start it twice.
        row = db.execute(
            "SELECT request, batch_id, title, artist FROM downloads "
            "WHERE id = ? AND status = 'error' AND request IS NOT NULL", (download_id,)
        ).fetchone()
        if not row:
            return None
        claimed = db.execute(
            # The new job takes the old one's place in its discography.
            "UPDATE downloads SET request = NULL, batch_id = NULL "
            "WHERE id = ? AND request IS NOT NULL", (download_id,)
        ).rowcount
        db.commit()
    finally:
        db.close()
    if not claimed:
        return None
    params = json.loads(row['request'])
    _forget_earlier_run(params)
    new_id = await enqueue_download(params)
    return {'download_id': new_id, 'title': row['title'], 'artist': row['artist'],
            'batch_id': row['batch_id']}


def detect_platform_from_params(params: dict) -> str:
    from backend.utils.validators import detect_platform
    return detect_platform(params.get('url', '')) or 'unknown'


def cancel_download(download_id: str) -> bool:
    if download_id in active_downloads:
        # Flag first: the executor thread polls it from yt-dlp progress hooks
        # and stops promptly — asyncio cancellation alone cannot reach a
        # thread blocked inside yt-dlp (CORE-003).
        request_cancel(download_id)
        active_downloads[download_id].cancel()
        return True
    return False


def _parse_warnings(raw) -> list:
    """DB `warnings` column (JSON array string) → list; tolerate legacy/empty."""
    if isinstance(raw, list):
        return raw
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, list) else []
    except (ValueError, TypeError):
        return []


def get_download_status(download_id: str) -> Optional[dict]:
    if download_id in download_states:
        return download_states[download_id]

    db = get_db()
    try:
        row = db.execute(
            "SELECT * FROM downloads WHERE id = ?", (download_id,)
        ).fetchone()
        d = row_to_dict(row)
        if d:
            d.pop('request', None)   # the whole tracklist, only for a retry
            try:
                d.update(_match_summary(json.loads(d.pop('matches', None) or '[]')))
            except (ValueError, TypeError):
                pass
            # Map DB column names to the same keys the frontend expects from in-memory state
            d.setdefault('total_tracks', d.get('playlist_count', 0) or 0)
            d['is_playlist'] = bool(d.get('is_playlist'))
            d['is_concatenated'] = bool(d.get('is_concatenated'))
            d['warnings'] = _parse_warnings(d.get('warnings'))
            try:
                d['media_info'] = json.loads(d.get('media_info') or '{}')
            except (ValueError, TypeError):
                d['media_info'] = {}
        return d
    finally:
        db.close()


def get_queue() -> list:
    db = get_db()
    try:
        rows = db.execute(
            """SELECT * FROM downloads
               WHERE status IN ('queued', 'downloading')
               ORDER BY created_at ASC"""
        ).fetchall()
        result = [row_to_dict(r) for r in rows]

        for item in result:
            item.pop('request', None)
            item.pop('matches', None)
            item['warnings'] = _parse_warnings(item.get('warnings'))
            if item['id'] in download_states:
                item.update(download_states[item['id']])

        return result
    finally:
        db.close()
