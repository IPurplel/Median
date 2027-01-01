import os
import asyncio
import functools
import hashlib
import math
import threading
from pathlib import Path
from typing import List, Dict, Optional, Callable
from backend.utils.ffmpeg_handler import (
    run_ffmpeg, get_media_duration, validate_media_file, get_video_dimensions,
    get_stream_signature, get_media_info, aac_tuning,
)
from backend.ffmpeg_chapters_handler import add_chapters_to_file
from backend.image_processor import COVER_CACHE_DIR, process_cover_image
from backend.config import settings
from backend.logger import app_logger


# ── Crossfade helpers ──────────────────────────────────────────────────────────
# Crossfade blends adjacent tracks instead of hard-cutting them. It is only used
# for the "Merge into single file" path and always forces a re-encode (the concat
# demuxer's -c copy fast path cannot overlap streams). These builders are pure so
# they can be unit-tested without ffmpeg.

@functools.lru_cache(maxsize=1)
def _vp9_encoder() -> str:
    """Best VP9 encoder this ffmpeg build offers (cached probe)."""
    import subprocess as _sp
    try:
        r = _sp.run(['ffmpeg', '-encoders'], capture_output=True, text=True, timeout=5)
        return 'libvpx-vp9' if 'libvpx-vp9' in r.stdout else 'libvpx'
    except Exception:
        return 'libvpx-vp9'


def _merge_video_codecs(output_format: str) -> List[str]:
    """Container-appropriate codec args for a video merge (BE-006).

    WebM can only carry VP8/VP9 video and Vorbis/Opus audio — muxing
    H.264/AAC into a `.webm` fails or yields a file players reject.
    """
    fmt = (output_format or 'mp4').lower().lstrip('.')
    if fmt == 'webm':
        return [
            '-c:v', _vp9_encoder(),
            '-b:v', '0', '-crf', str(settings.VIDEO_CRF),
            # libvpx's default "good, cpu-used 0" encodes 1080p at ~0.3x real
            # time, so any merge past ~3 minutes hit the timeout (BE-022).
            # Realtime/cpu-used 8 with row threading runs ~8x real time.
            '-deadline', 'realtime', '-cpu-used', '8', '-row-mt', '1',
            '-c:a', 'libopus', '-b:a', settings.AUDIO_BITRATE_DEFAULT,
        ]
    return ['-c:v', settings.VIDEO_CODEC_H264, '-preset', settings.VIDEO_PRESET,
            '-crf', str(settings.VIDEO_CRF),
            '-c:a', settings.AUDIO_CODEC_AAC, '-b:a', settings.AUDIO_BITRATE_DEFAULT]


# Containers and the codecs each can take as a straight stream copy. MKV takes
# anything; the others only what their spec allows.
_COPY_CODECS = {
    'mp4': ({'h264', 'hevc', 'av1'}, {'aac', 'mp3'}),
    'webm': ({'vp8', 'vp9', 'av1'}, {'opus', 'vorbis'}),
}


def _can_stream_copy(signatures, output_format: str) -> bool:
    """True when every input has identical streams the container can hold.

    The hard-cut merge used to re-encode every time, which made long merges
    overrun the timeout (BE-022); identical inputs can simply be joined.
    """
    if not signatures or any(sig is None for sig in signatures):
        return False
    if len(set(signatures)) != 1:
        return False
    fmt = (output_format or 'mp4').lower().lstrip('.')
    if fmt == 'mkv':
        return True
    allowed = _COPY_CODECS.get(fmt)
    if not allowed:
        return False
    video_ok, audio_ok = allowed
    for kind, codec, *_ in signatures[0]:
        if codec not in (video_ok if kind == 'video' else audio_ok):
            return False
    return True


def _scaled_timeout(base: int, total_seconds: float, per_second: float) -> int:
    """A merge's timeout, grown with how much media it has to process.

    A fixed limit fails long albums on slower machines however healthy the
    encode is (BE-022); the configured value stays the floor.
    """
    return int(max(base, (total_seconds or 0) * per_second))


def _crossfade_feasible(durations, crossfade_duration, max_tracks):
    """Return a usable crossfade duration, or None when crossfade isn't feasible.

    Infeasible when: fewer than 2 tracks, more than ``max_tracks`` (giant
    filtergraphs risk the OS command-length limit), any unknown/zero duration, or
    the shortest track is too short to overlap. Clamps to 0.9x the shortest track
    so every segment is longer than the overlap (keeps chapter offsets monotonic).
    """
    n = len(durations)
    if n < 2 or n > max_tracks:
        return None
    if any((d or 0) <= 0 for d in durations):
        return None
    d = min(crossfade_duration, 0.9 * min(durations))
    if d < 0.1:
        return None
    return round(d, 3)


def _crossfade_skip_reason(durations, max_tracks):
    """Human-readable reason why _crossfade_feasible returned None (same checks,
    in the same order) — shown to the user so the hard-cut fallback isn't silent."""
    n = len(durations)
    if n < 2:
        return "only one track"
    if n > max_tracks:
        return f"more than {max_tracks} tracks"
    if any((d or 0) <= 0 for d in durations):
        return "some track durations are unknown"
    return "the shortest track is too short to overlap"


async def _notify_warning(progress_callback, message):
    """Surface a non-fatal warning to the user via the progress channel.

    The queue's progress callback accepts a ``warning=`` kwarg; plain (pct, msg)
    callbacks (tests, other callers) are tolerated and just skip the warning."""
    app_logger.warning(message)
    if not progress_callback:
        return
    try:
        await progress_callback(None, '', warning=message)
    except TypeError:
        pass


def _audio_encoder_args(out_ext, bitrate=""):
    """ffmpeg audio-encoder args for a crossfaded (re-encoded) output by extension."""
    ext = str(out_ext).lower().lstrip('.')
    br = (bitrate or "").strip()
    if br and not br.lower().endswith('k'):
        br = f"{br}k"
    if ext == 'flac':
        return ['-c:a', 'flac']
    if ext == 'wav':
        return ['-c:a', 'pcm_s16le']
    if ext in ('ogg', 'opus', 'webm'):
        # Opus takes at most 256k per channel, and gains nothing above it.
        rate = min(int(br[:-1]), 256) if br[:-1].isdigit() else 192
        return ['-c:a', 'libopus', '-b:a', f'{rate}k']
    if ext in ('m4a', 'aac', 'mp4', 'mkv'):
        rate = br or settings.AUDIO_BITRATE_DEFAULT
        digits = ''.join(ch for ch in rate if ch.isdigit())
        return ['-c:a', 'aac', *aac_tuning(int(digits or 0)), '-b:a', rate]
    return ['-c:a', 'libmp3lame', '-b:a', br or settings.AUDIO_BITRATE_DEFAULT]


def _build_acrossfade_filter(n, crossfade_duration, curve, sample_rate):
    """filter_complex for a chained constant-power audio crossfade over ``n`` inputs.

    Each input's audio is first conformed to a common sample rate / layout (mismatch
    makes acrossfade error or click). Returns (filter_string, output_label)."""
    parts = [
        f"[{i}:a]aformat=sample_rates={sample_rate}:channel_layouts=stereo[a{i}]"
        for i in range(n)
    ]
    prev = "a0"
    for i in range(1, n):
        label = "aout" if i == n - 1 else f"ax{i}"
        parts.append(
            f"[{prev}][a{i}]acrossfade=d={crossfade_duration}:c1={curve}:c2={curve}[{label}]"
        )
        prev = label
    return ";".join(parts), "aout"


def _build_xfade_filter(durations, crossfade_duration, transition, width, height, fps, scale_pad):
    """filter_complex for a chained video xfade over the inputs, synced to acrossfade.

    ``offset`` for the k-th join is measured on the accumulated first input and
    accounts for prior overlaps: offset_k = (Σ_{j<k} d_j) − k·D. When ``scale_pad``
    is set every clip is letterboxed onto a common W×H canvas (needed when input
    resolutions differ); otherwise only fps/SAR/pix_fmt are conformed so xfade
    accepts the streams. Returns (filter_string, output_label)."""
    n = len(durations)
    parts = []
    for i in range(n):
        if scale_pad:
            chain = f"{_fit(width, height)},fps={fps},format=yuv420p"
        else:
            chain = f"setsar=1,fps={fps},format=yuv420p"
        parts.append(f"[{i}:v]{chain}[v{i}]")

    prev = "v0"
    cumulative = 0.0
    for k in range(1, n):
        cumulative += durations[k - 1]
        offset = max(0.0, cumulative - k * crossfade_duration)
        label = "vout" if k == n - 1 else f"vx{k}"
        parts.append(
            f"[{prev}][v{k}]xfade=transition={transition}:"
            f"duration={crossfade_duration}:offset={offset:.3f}[{label}]"
        )
        prev = label
    return ";".join(parts), "vout"


def _fit(width, height) -> str:
    """Filter that shows a clip whole on a width x height canvas, bars around it."""
    return (f"scale={width}:{height}:force_original_aspect_ratio=decrease,"
            f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1")


def _canvas(dims) -> tuple:
    """The size of the largest clip, so that nothing is enlarged past it."""
    width, height = max((d for d in dims if d), key=lambda d: d[0] * d[1],
                        default=(1920, 1080))
    return width - width % 2, height - height % 2


def _safe_remove(path):
    if path and os.path.exists(path):
        try:
            os.remove(path)
        except Exception:
            pass


def _write_concat_manifest(input_files, manifest_path):
    with open(manifest_path, 'w', encoding='utf-8') as f:
        for file_path in input_files:
            escaped = file_path.replace("'", "'\\''")
            f.write(f"file '{escaped}'\n")


def _collect_durations(input_files, tracks_meta=None):
    """Per-file durations (seconds), preferring track metadata, ffprobing otherwise."""
    durations = []
    for i, f in enumerate(input_files):
        d = 0
        if tracks_meta and i < len(tracks_meta):
            d = tracks_meta[i].get('duration') or 0
        if not d:
            d = get_media_duration(f) or 0
        durations.append(d)
    return durations


def _audio_signature(file_path):
    """(codec, sample rate, channels) of a file's audio; None if unreadable."""
    for kind, codec, _w, _h, _fps, rate, channels in get_stream_signature(file_path) or ():
        if kind == 'audio':
            return codec, rate, channels
    return None


async def _run_joined_audio(loop, input_files, output_path, bitrate='', signatures=()):
    """Join tracks of differing codecs: decode, conform, encode once."""
    n = len(input_files)
    # Most of the album stays at its own sample rate. Opus only has 48 kHz, and
    # MP3 goes no higher.
    rates = [int(sig[1]) for sig in signatures if sig and sig[1]]
    rate = max(set(rates), key=rates.count) if rates else 48000
    ext = Path(output_path).suffix.lower()
    if ext in ('.opus', '.ogg', '.webm') or (rate > 48000 and ext != '.flac'):
        rate = 48000
    filt = ';'.join(
        f"[{i}:a:0]aformat=sample_rates={rate}:channel_layouts=stereo[a{i}]"
        for i in range(n)
    ) + ';' + ''.join(f"[a{i}]" for i in range(n)) + f"concat=n={n}:v=0:a=1[out]"
    args = []
    for f in input_files:
        args += ['-i', f]
    args += ['-filter_complex', filt, '-map', '[out]', '-map_chapters', '-1',
             *_audio_encoder_args(ext, bitrate or '320'), '-y', output_path]

    def _run():
        return run_ffmpeg(args, timeout=_scaled_timeout(
            settings.CONCAT_AUDIO_TIMEOUT, sum(_collect_durations(input_files)), 0.5))

    code, _, stderr = await loop.run_in_executor(None, _run)
    if code != 0:
        app_logger.error(f"Audio join error: {stderr[-800:]}")
        return False
    return True


async def _run_hardcut_audio(loop, input_files, output_path, bitrate=''):
    """Original fast path: concat demuxer + stream copy (no re-encode)."""
    manifest_path = output_path + ".concat_manifest.txt"
    try:
        _write_concat_manifest(input_files, manifest_path)

        # Untouched sources can differ from track to track (SoundCloud serves
        # some as AAC, some as MP3). Copying those into one stream leaves
        # everything after the first change unplayable, so decode and join.
        def _signatures():
            return [_audio_signature(f) for f in input_files]

        signatures = await loop.run_in_executor(None, _signatures)
        if len(set(signatures)) > 1:
            return await _run_joined_audio(
                loop, input_files, output_path, bitrate, signatures)

        # FLAC can't be stream-copied through the concat demuxer: every file
        # carries its own STREAMINFO header (total samples, MD5), the copy
        # keeps only the first, and decoders stop partway into track two.
        # Re-encoding FLAC is lossless, so it costs time, not quality.
        if Path(output_path).suffix.lower() == '.flac':
            codec_args = ['-map', '0:a', '-c:a', 'flac']
        else:
            # Sound only: a cover inside the songs is a picture stream, which
            # an M4A refuses. The album's cover is added afterwards.
            codec_args = ['-map', '0:a:0', '-c', 'copy']

        def _concat():
            # -map_chapters -1 drops chapters inherited from the first source
            # track (e.g. YouTube video chapters); the album's own chapter
            # markers are written in a separate pass afterwards.
            return run_ffmpeg([
                '-f', 'concat', '-safe', '0',
                '-i', manifest_path,
                *codec_args,
                '-map_chapters', '-1',
                '-y', output_path
            ], timeout=_scaled_timeout(
                # Probed here, in the worker thread, not on the event loop.
                settings.CONCAT_AUDIO_TIMEOUT,
                sum(_collect_durations(input_files)), 0.5,
            ))

        code, _, stderr = await loop.run_in_executor(None, _concat)
        if code != 0:
            app_logger.error(f"Audio concat error: {stderr}")
            return False
        return True
    finally:
        _safe_remove(manifest_path)


async def _run_crossfade_audio(loop, input_files, output_path, crossfade_duration, bitrate):
    """Crossfade path: chained acrossfade filter_complex + re-encode."""
    filt, aout = _build_acrossfade_filter(
        len(input_files), crossfade_duration,
        settings.CROSSFADE_CURVE, settings.CROSSFADE_NORMALIZE_SAMPLE_RATE
    )
    args = []
    for f in input_files:
        args += ['-i', f]
    args += ['-filter_complex', filt, '-map', f'[{aout}]', '-map_chapters', '-1']
    args += _audio_encoder_args(Path(output_path).suffix, bitrate)
    args += ['-y', output_path]

    def _run():
        timeout = _scaled_timeout(
            settings.CONCAT_AUDIO_TIMEOUT, sum(_collect_durations(input_files)), 0.5
        )
        return run_ffmpeg(args, timeout=timeout)

    code, _, stderr = await loop.run_in_executor(None, _run)
    if code != 0:
        app_logger.error(f"Audio crossfade error: {stderr[-800:]}")
        return False
    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        app_logger.error("Audio crossfade produced no output")
        return False
    return True


async def _merge_audio(input_files, output_path, tracks_meta,
                       crossfade=False, crossfade_duration=None, bitrate="",
                       progress_callback=None):
    """Merge audio tracks into output_path. Returns the overlap seconds used
    (0.0 for a hard cut) for chapter-offset correction, or None on failure."""
    if not input_files:
        return None

    if settings.CONCATENATION_VALIDATE_BEFORE:
        for f in input_files:
            if not validate_media_file(f):
                app_logger.error(f"Invalid media file: {f}")
                return None

    loop = asyncio.get_running_loop()

    effective = None
    if crossfade:
        cd = crossfade_duration if crossfade_duration is not None else settings.CROSSFADE_DURATION
        durations = _collect_durations(input_files, tracks_meta)
        effective = _crossfade_feasible(durations, cd, settings.CROSSFADE_MAX_TRACKS)
        if effective is None:
            await _notify_warning(
                progress_callback,
                "Crossfade skipped ("
                f"{_crossfade_skip_reason(durations, settings.CROSSFADE_MAX_TRACKS)}) — "
                "tracks were merged with hard cuts instead"
            )

    if effective is not None:
        if progress_callback:
            await progress_callback(10, "Crossfading audio...")
        if await _run_crossfade_audio(loop, input_files, output_path, effective, bitrate):
            return effective
        await _notify_warning(
            progress_callback,
            "Crossfade failed — tracks were merged with hard cuts instead"
        )

    if progress_callback:
        await progress_callback(10, "Concatenating audio...")
    if await _run_hardcut_audio(loop, input_files, output_path, bitrate):
        return 0.0
    return None


async def concatenate_audio(
    input_files: List[str],
    output_path: str,
    tracks_meta: List[Dict],
    add_chapters: bool = True,
    progress_callback: Optional[Callable] = None,
    crossfade: bool = False,
    crossfade_duration: Optional[float] = None,
    bitrate: str = "",
) -> bool:
    if not input_files:
        return False

    try:
        overlap = await _merge_audio(
            input_files, output_path, tracks_meta,
            crossfade=crossfade, crossfade_duration=crossfade_duration,
            bitrate=bitrate, progress_callback=progress_callback,
        )
        if overlap is None:
            return False

        if progress_callback:
            await progress_callback(80, "Adding chapter markers...")

        if add_chapters and settings.CONCATENATION_CREATE_CHAPTERS and tracks_meta:
            loop = asyncio.get_running_loop()
            for i, (track, file_path) in enumerate(zip(tracks_meta, input_files)):
                dur = track.get('duration') or 0
                if not dur:
                    dur = get_media_duration(file_path) or 0
                    tracks_meta[i]['duration'] = dur
                # Zero-duration tracks produce degenerate chapter markers; warn and skip
                if dur == 0:
                    app_logger.warning(
                        f"Track {i+1} ({track.get('title', '?')!r}) has zero duration — "
                        "its chapter marker will be a single point in time"
                    )

            chapters_ok = await loop.run_in_executor(
                None, add_chapters_to_file, output_path, tracks_meta, overlap
            )
            if not chapters_ok:
                # BE-008: the helper signals failure through its return value;
                # ignoring it reported success on a file with no chapters.
                await _notify_warning(
                    progress_callback,
                    "Chapter markers could not be added — the audio was saved "
                    "without them",
                )

        if progress_callback:
            await progress_callback(100, "Complete")

        return True

    except Exception as e:
        app_logger.error(f"Concatenation error: {e}")
        return False


async def _run_crossfade_video(loop, input_files, output_path, crossfade_duration,
                               output_format: str = "mp4"):
    """Crossfade path for video: xfade (video) + acrossfade (audio) in one
    filter_complex so the two stay locked in sync (both shorten by D per join).

    Resolution rule: if every clip already shares the exact same resolution, keep
    it as the canvas and skip scale/pad; otherwise fit all clips onto the largest
    one's size with aspect-preserving letterbox/pillarbox."""
    durations = _collect_durations(input_files)
    dims = [get_video_dimensions(f) for f in input_files]

    if all(d is not None for d in dims) and len(set(dims)) == 1:
        width, height = dims[0]
        scale_pad = False
        app_logger.info(f"Video crossfade: uniform {width}x{height}, native canvas")
    else:
        width, height = _canvas(dims)
        scale_pad = True
        app_logger.info(f"Video crossfade: mixed resolutions {dims} — normalising to {width}x{height}")

    vfilt, vout = _build_xfade_filter(
        durations, crossfade_duration, settings.CROSSFADE_VIDEO_TRANSITION,
        width, height, settings.CROSSFADE_VIDEO_FPS, scale_pad
    )
    afilt, aout = _build_acrossfade_filter(
        len(input_files), crossfade_duration,
        settings.CROSSFADE_CURVE, settings.CROSSFADE_NORMALIZE_SAMPLE_RATE
    )
    filter_complex = f"{vfilt};{afilt}"

    args = []
    for f in input_files:
        args += ['-i', f]
    args += [
        '-filter_complex', filter_complex,
        '-map', f'[{vout}]', '-map', f'[{aout}]',
        '-map_chapters', '-1',
        *_merge_video_codecs(output_format),
        '-pix_fmt', 'yuv420p',
        '-y', output_path,
    ]

    timeout = _scaled_timeout(settings.CONCAT_VIDEO_TIMEOUT, sum(durations), 4)

    def _run():
        return run_ffmpeg(args, timeout=timeout)

    code, _, stderr = await loop.run_in_executor(None, _run)
    if code != 0:
        app_logger.error(f"Video crossfade error: {stderr[-800:]}")
        return False
    if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
        app_logger.error("Video crossfade produced no output")
        return False
    return True


async def concatenate_video(
    input_files: List[str],
    output_path: str,
    output_format: str = "mp4",
    progress_callback: Optional[Callable] = None,
    crossfade: bool = False,
    crossfade_duration: Optional[float] = None,
    tracks_meta: Optional[List[Dict]] = None,
) -> bool:
    if not input_files:
        return False

    loop = asyncio.get_running_loop()

    async def _embed_chapters(overlap: float = 0.0):
        """Write album chapter markers after a successful merge (BE-007).

        The video path never received track metadata before, so merged videos
        shipped without the chapters the audio path has always produced.
        ``overlap`` is the crossfade length: each join pulls the timeline left
        by that much, so the markers must move with it.
        """
        if not (tracks_meta and settings.CONCATENATION_CREATE_CHAPTERS
                and len(tracks_meta) > 1):
            return
        if progress_callback:
            await progress_callback(90, "Adding chapter markers...")
        try:
            ok = await loop.run_in_executor(
                None, add_chapters_to_file, output_path, tracks_meta, overlap
            )
            if not ok:
                # BE-008: a False return means the markers were not written —
                # say so instead of reporting a clean success.
                await _notify_warning(
                    progress_callback,
                    "Chapter markers could not be added — the video was saved "
                    "without them",
                )
        except Exception as e:
            app_logger.warning(f"Chapter embedding failed (non-fatal): {e}")

    if crossfade:
        cd = crossfade_duration if crossfade_duration is not None else settings.CROSSFADE_DURATION
        durations = _collect_durations(input_files)
        effective = _crossfade_feasible(durations, cd, settings.CROSSFADE_MAX_TRACKS)
        if effective is None:
            await _notify_warning(
                progress_callback,
                "Crossfade skipped ("
                f"{_crossfade_skip_reason(durations, settings.CROSSFADE_MAX_TRACKS)}) — "
                "videos were merged with hard cuts instead"
            )
        else:
            if progress_callback:
                await progress_callback(10, "Crossfading video...")
            if await _run_crossfade_video(loop, input_files, output_path, effective,
                                          output_format):
                await _embed_chapters(effective)
                if progress_callback:
                    await progress_callback(100, "Complete")
                return True
            await _notify_warning(
                progress_callback,
                "Crossfade failed — videos were merged with hard cuts instead"
            )

    manifest_path = output_path + ".video_manifest.txt"
    try:
        _write_concat_manifest(input_files, manifest_path)

        if progress_callback:
            await progress_callback(10, "Concatenating video...")

        def _probe():
            return (
                [get_stream_signature(f) for f in input_files],
                _scaled_timeout(
                    settings.CONCAT_VIDEO_TIMEOUT,
                    sum(_collect_durations(input_files)), 4,
                ),
            )

        # The tracks carry their cover as a second picture, and left to choose,
        # ffmpeg takes the larger one: a still instead of a 720p video.
        streams = ['-map', '0:v:0', '-map', '0:a:0?']

        signatures, reencode_timeout = await loop.run_in_executor(None, _probe)

        def _concat(codec_args, timeout):
            return run_ffmpeg([
                '-f', 'concat',
                '-safe', '0',
                '-i', manifest_path,
                *codec_args,
                '-map_chapters', '-1',
                '-y',
                output_path
            ], timeout=timeout)

        code = None
        if _can_stream_copy(signatures, output_format):
            # Identical inputs join without re-encoding: seconds instead of
            # a full encode, and no generational quality loss (BE-022).
            code, _, stderr = await loop.run_in_executor(
                None, _concat, [*streams, '-c', 'copy'],
                settings.CONCAT_VIDEO_TIMEOUT,
            )
            if code != 0:
                app_logger.warning(
                    f"Video stream-copy concat failed, re-encoding: {stderr[-400:]}"
                )
        if code != 0:
            # Container-appropriate codecs: the old unconditional H.264/AAC
            # broke WebM merges (BE-006).
            width, height = _canvas([get_video_dimensions(f) for f in input_files])
            code, _, stderr = await loop.run_in_executor(
                None, _concat,
                [*streams, '-vf', f'{_fit(width, height)},format=yuv420p',
                 *_merge_video_codecs(output_format)],
                reencode_timeout,
            )

        if code != 0:
            app_logger.error(f"Video concat error: {stderr}")
            return False

        await _embed_chapters()

        if progress_callback:
            await progress_callback(100, "Complete")

        return True

    except Exception as e:
        app_logger.error(f"Video concatenation error: {e}")
        return False
    finally:
        _safe_remove(manifest_path)


def _metadata_args(album_meta: Optional[Dict]) -> List[str]:
    """Translate Median's album_meta dict into ffmpeg -metadata flags.

    Empty values are skipped so we don't clobber whatever ffmpeg-copied
    container metadata might already have."""
    if not album_meta:
        return []
    args: List[str] = []
    mapping = (
        ('title', 'title'),
        ('artist', 'artist'),
        ('album', 'album'),
        ('album_artist', 'album_artist'),
        ('year', 'date'),
        ('genre', 'genre'),
    )
    for key, ffmpeg_key in mapping:
        value = (album_meta.get(key) or '').strip()
        if value:
            args += ['-metadata', f'{ffmpeg_key}={value}']
    return args


def _matroska_attachment_args(cover_path: str) -> List[str]:
    """ffmpeg args to attach the cover as a Matroska 'cover.jpg' attachment.

    AIMP, MusicBee, foobar2000 and other music players display the cover by
    looking up an attachment whose filename starts with 'cover'. The cover
    video stream alone is not recognised as album art."""
    if not cover_path or not os.path.exists(cover_path):
        return []
    ext = os.path.splitext(cover_path)[1].lower()
    if ext == '.png':
        mime, name = 'image/png', 'cover.png'
    elif ext in ('.jpg', '.jpeg'):
        mime, name = 'image/jpeg', 'cover.jpg'
    else:
        # WebP/GIF/etc — Matroska players reliably handle only jpeg/png, but
        # ffmpeg will still mux it; let the player decide.
        mime, name = f'image/{ext.lstrip(".") or "jpeg"}', f'cover{ext or ".jpg"}'
    return [
        '-attach', cover_path,
        '-metadata:s:t', f'mimetype={mime}',
        '-metadata:s:t', f'filename={name}',
    ]


def attach_cover_to_mkv(mkv_path: str, cover_path: str) -> bool:
    """Remux an existing MKV in place, adding the cover as a Matroska attachment.

    Stream-copies (no re-encode) into a temp file next to the original, then
    replaces it atomically. Returns True on success."""
    att_args = _matroska_attachment_args(cover_path)
    if not att_args or not os.path.exists(mkv_path):
        return False
    tmp_path = mkv_path + ".cover_tmp.mkv"
    code, _, stderr = run_ffmpeg(
        ['-i', mkv_path, '-map', '0', '-c', 'copy', *att_args, '-y', tmp_path],
        timeout=settings.COVER_MERGE_TIMEOUT,
    )
    if code != 0 or not os.path.exists(tmp_path) or os.path.getsize(tmp_path) == 0:
        app_logger.error(f"MKV cover attach failed: {stderr[-400:]}")
        _safe_remove(tmp_path)
        return False
    os.replace(tmp_path, mkv_path)
    return True


# Audio each container can carry untouched. MP4 takes MP3 as well, which a few
# Apple players don't play: settings.COVER_KEEP_MP3 decides.
_COVER_COPY_AUDIO = {
    'mp4': {'aac'},
    'webm': {'opus', 'vorbis'},
    'mkv': {'aac', 'mp3', 'opus', 'vorbis', 'flac'},
}


def _cover_audio_codec(audio_path: str, container: str, bitrate: str = '',
                       may_copy: bool = True) -> List[str]:
    """Audio args for Cover+Audio: copy the source when possible.

    A copy loses nothing. The stream is only encoded when the container can't
    hold it, or when it is bigger than the bitrate the user asked for.
    """
    info = get_media_info(audio_path)
    digits = ''.join(c for c in str(bitrate or '') if c.isdigit())
    limit = int(digits) if digits else 0
    fits = _COVER_COPY_AUDIO.get(container, set())
    if container == 'mp4' and settings.COVER_KEEP_MP3:
        fits = fits | {'mp3'}
    if may_copy and info.get('acodec') in fits:
        rate = info.get('abr') or 0
        if not limit or rate <= limit * 1.1:
            return ['-c:a', 'copy']
    return _audio_encoder_args(container, str(limit) if limit else '')


_clip_lock = threading.Lock()


def _still_clip(image: str, container: str) -> Optional[str]:
    """A few seconds of video showing one picture, encoded once and kept.

    Blocking. Every second of a cover video is the same picture, so the video
    is this clip repeated. Encoding the whole length gave the same frames for
    dozens of times the work, again for every song of an album.
    """
    fps = settings.COVER_VIDEO_FPS
    frames = max(1, round(fps * settings.COVER_KEYFRAME_SECONDS))
    kind = 'webm' if container == 'webm' else 'mp4'
    if kind == 'webm':
        codec = ['-c:v', _vp9_encoder(), '-b:v', '0', '-crf', str(settings.VIDEO_CRF),
                 # Same speed settings as the video merge (BE-022).
                 '-deadline', 'realtime', '-cpu-used', '8', '-row-mt', '1',
                 # A hidden frame at the seam would be shown twice.
                 '-auto-alt-ref', '0', '-lag-in-frames', '0']
    else:
        codec = ['-c:v', settings.VIDEO_CODEC_H264, '-preset', settings.VIDEO_PRESET,
                 '-tune', settings.VIDEO_TUNE_STILL, '-crf', str(settings.VIDEO_CRF),
                 '-bf', '0']
        if settings.VIDEO_CODEC_H264 == 'libx264' and frames > 1:
            # Only the first picture is worth any bits. x264 kept refining the
            # copies after it, which was most of the file.
            codec += ['-x264-params', f'zones=1,{frames - 1},q=51']
    args = [
        '-loop', '1', '-framerate', str(fps), '-i', image, '-frames:v', str(frames),
        *codec,
        # Images are full-range BT.601; HD video is read as BT.709. Without
        # converting, players show the cover's colours shifted.
        '-vf', 'scale=trunc(iw/2)*2:trunc(ih/2)*2:flags=lanczos+accurate_rnd'
               ':out_color_matrix=bt709:out_range=tv',
        '-pix_fmt', 'yuv420p',
        '-colorspace', 'bt709', '-color_primaries', 'bt709',
        '-color_trc', 'bt709', '-color_range', 'tv',
        '-g', str(frames), '-map_metadata', '-1',
    ]
    how = repr([a for a in args if a != image])
    name = hashlib.md5(Path(image).read_bytes() + how.encode()).hexdigest()
    clip = COVER_CACHE_DIR / f'{name}.{kind}'
    # One at a time: the songs of an album all ask for the same clip at once.
    with _clip_lock:
        if clip.is_file():
            os.utime(clip)   # the oldest ones are pruned first
            return str(clip)
        COVER_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        part = clip.with_name(f'{name}.part.{kind}')
        code, _, stderr = run_ffmpeg(args + ['-y', str(part)],
                                     timeout=settings.COVER_MERGE_TIMEOUT)
        if code or not part.is_file() or not part.stat().st_size:
            part.unlink(missing_ok=True)
            app_logger.error(f"Cover clip failed (exit {code}): {stderr[-500:]}")
            return None
        os.replace(part, clip)
        return str(clip)


async def create_cover_audio_video(
    audio_files: List[str],
    cover_path: str,
    output_path: str,
    tracks_meta: List[Dict],
    cover_ratio: str = "1:1",
    cover_resolution: str = "original",
    add_chapters: bool = True,
    progress_callback: Optional[Callable] = None,
    album_meta: Optional[Dict] = None,
    crossfade: bool = False,
    crossfade_duration: Optional[float] = None,
    bitrate: str = "",
    cover_background: str = "blur",
    cover_blur: int = 50,
) -> bool:
    if not audio_files or not cover_path:
        app_logger.error("create_cover_audio_video: missing audio_files or cover_path")
        return False

    if not os.path.exists(cover_path):
        app_logger.error(f"Cover image not found: {cover_path}")
        return False

    for af in audio_files:
        if not os.path.exists(af):
            app_logger.error(f"Audio file not found: {af}")
            return False

    loop = asyncio.get_running_loop()

    if progress_callback:
        await progress_callback(5, "Processing cover image...")

    try:
        processed_cover = await process_cover_image(
            cover_path, cover_ratio, cover_resolution,
            background=cover_background, blur=cover_blur,
        )
        if not processed_cover or not os.path.exists(processed_cover):
            app_logger.warning("Cover image processing failed — using original")
            processed_cover = cover_path
    except Exception as e:
        app_logger.warning(f"Cover processing error ({e}) — using original image")
        processed_cover = cover_path

    if progress_callback:
        await progress_callback(20, "Preparing audio...")

    # Cover+Audio renders one still image over the whole timeline, so the crossfade
    # only affects the audio pre-merge here; -shortest below clamps the looped image
    # to the (now shorter) merged audio automatically. audio_overlap is captured so
    # the chapter markers land on the shortened timeline.
    temp_audio_created = False
    audio_overlap = 0.0
    may_copy_audio = True
    if len(audio_files) == 1:
        audio_for_merge = audio_files[0]
    else:
        # Tracks that match are joined as they are. Anything that has to be
        # decoded (a crossfade, or differing codecs) goes through FLAC, so the
        # final encode is the only lossy step.
        def _uniform():
            return len({_audio_signature(f) for f in audio_files}) == 1

        ext = Path(audio_files[0]).suffix
        if crossfade or not await loop.run_in_executor(None, _uniform):
            # Copying the joined file as it is would turn lossy songs into a
            # FLAC several times their size.
            may_copy_audio = ext == '.flac'
            ext = '.flac'
        audio_for_merge = output_path + f".temp_audio{ext}"
        temp_audio_created = True

        # Forward only warnings to the outer callback: the inner merge reports its
        # own percentages (10%…) which would drag the cover flow's bar backwards.
        # **_ absorbs the speed/eta the download path also reports, so this
        # adapter doesn't have to track the callback signature.
        async def _warnings_only(pct, message='', warning=None, **_):
            if warning and progress_callback:
                try:
                    await progress_callback(None, '', warning=warning)
                except TypeError:
                    pass

        audio_overlap = await _merge_audio(
            audio_files, audio_for_merge, tracks_meta,
            crossfade=crossfade, crossfade_duration=crossfade_duration,
            progress_callback=_warnings_only,
        )
        if audio_overlap is None:
            app_logger.error("Audio concatenation failed in cover+audio merge")
            return False

    if progress_callback:
        await progress_callback(50, "Merging cover with audio...")

    try:
        def _merge():
            out_ext = Path(output_path).suffix.lower().lstrip('.')

            audio_dur = get_media_duration(audio_for_merge)

            clip = _still_clip(processed_cover, out_ext)
            if not clip:
                return -1, '', 'the cover could not be turned into video'
            args = ['-stream_loop', '-1', '-i', clip, '-i', audio_for_merge,
                    '-c:v', 'copy',
                    *_cover_audio_codec(audio_for_merge, out_ext, bitrate, may_copy_audio),
                    '-map', '0:v:0', '-map', '1:a:0',
                    '-map_chapters', '-1']
            # The picture repeats forever, so the sound sets the length.
            if audio_dur:
                pictures = math.ceil(audio_dur * settings.COVER_VIDEO_FPS - 0.1)
                args += ['-t', f'{audio_dur:.3f}', '-frames:v', str(max(1, pictures))]
            else:
                args += ['-shortest']
            if out_ext == 'mkv':
                args += _matroska_attachment_args(processed_cover)
            args += _metadata_args(album_meta)
            if out_ext == 'mp4':
                args += ['-movflags', '+faststart']
            args += ['-y', output_path]

            app_logger.info(f"FFmpeg merge: {' '.join(args)}")
            return run_ffmpeg(args, timeout=settings.COVER_MERGE_TIMEOUT)

        code, stdout, stderr = await loop.run_in_executor(None, _merge)

        if code != 0:
            app_logger.error(f"Cover+audio FFmpeg merge failed (exit {code}):\n{stderr[-800:]}")
            return False

        if not os.path.exists(output_path) or os.path.getsize(output_path) == 0:
            app_logger.error(f"Merge produced no output at {output_path}")
            return False

        app_logger.info(f"Cover+audio merge OK: {output_path} ({os.path.getsize(output_path)} bytes)")

    finally:
        if temp_audio_created and os.path.exists(audio_for_merge):
            try:
                os.remove(audio_for_merge)
            except Exception:
                pass

    if add_chapters and len(tracks_meta) > 1:
        if progress_callback:
            await progress_callback(90, "Adding chapter markers...")
        try:
            for i, (track, af) in enumerate(zip(tracks_meta, audio_files)):
                if not track.get('duration'):
                    dur = get_media_duration(af) or 0
                    tracks_meta[i]['duration'] = dur
            chapters_ok = await loop.run_in_executor(
                None, add_chapters_to_file, output_path, tracks_meta, audio_overlap
            )
            if not chapters_ok:
                # BE-008: surface it to the user, not just the log.
                await _notify_warning(
                    progress_callback,
                    "Chapter markers could not be added — the video was saved "
                    "without them",
                )
        except Exception as e:
            app_logger.warning(f"Chapter embedding failed (non-fatal): {e}")

    if progress_callback:
        await progress_callback(100, "Complete")

    return True
