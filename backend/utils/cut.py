"""Take stretches of time out of a file, exactly where they were marked.

yt-dlp joins what is left at the nearest keyframe before each cut, which kept
the first seconds of an ad, or its last ten. Sound and subtitles are copied and
lose whole packets, a few hundredths of a second each. A picture can only start
at a keyframe, so the video is encoded again.
"""
from pathlib import Path
from typing import List, Tuple

from backend.config import settings
from backend.utils.ffmpeg_handler import get_media_duration, get_video_dimensions, run_ffmpeg


def _expressions(cuts: List[Tuple[float, float]], time: str) -> tuple:
    """(is this moment cut, seconds taken out before it)"""
    inside = '+'.join(f'gte({time},{a:.6f})*lt({time},{b:.6f})' for a, b in cuts)
    before = '+'.join(f'gte({time},{b:.6f})*{b - a:.6f}' for a, b in cuts)
    return inside, before


def cut_out(source: str, target: str, cuts: List[Tuple[float, float]]) -> None:
    """Write source without the cuts, (start, end) in seconds, to target."""
    from backend.concatenation_engine import _merge_video_codecs

    # The marks go by a length in whole seconds, so one that reaches the end can
    # stop short of it and leave a blink of the ad behind.
    length = get_media_duration(source) or 0
    cuts = [(a, length + 1 if length - b < 1 else b) for a, b in cuts]

    drop = _expressions(cuts, 'pts*tb')[0]
    packets = f"noise=drop='{drop}',setts=ts='TS-({_expressions(cuts, 'PTS*TB')[1]})/TB'"
    args = ['-y', '-v', 'error', '-i', source, '-map', '0', '-map_chapters', '-1', '-c', 'copy']
    if get_video_dimensions(source):
        inside, before = _expressions(cuts, 't')[0], _expressions(cuts, 'T')[1]
        codec = _merge_video_codecs(Path(target).suffix.lstrip('.'))
        args += [*codec[:codec.index('-c:a')], '-pix_fmt', 'yuv420p', '-vf',
                 f"select='not({inside})',setpts='PTS-({before})/TB'", '-fps_mode', 'vfr']
    args += ['-bsf:a', packets, '-bsf:s', packets, target]
    code, _, error = run_ffmpeg(args, settings.COVER_MERGE_TIMEOUT)
    if code != 0:
        Path(target).unlink(missing_ok=True)
        raise RuntimeError(f"The marked parts couldn't be cut out: {error.strip()[-300:]}")
