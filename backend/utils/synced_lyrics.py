"""Lyrics inside a video: the text in its tags, and a subtitle track that can be
switched on and off when timed lyrics exist.

Timed lyrics come from LRCLIB (https://lrclib.net), a free service that needs no
account. It is sent the artist, title, album and length of each song, nothing
else. LYRICS_LOOKUP=false turns the lookup off.
"""
import json
import os
import re
import struct
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, List, Optional, Tuple

from backend.config import settings
from backend.logger import app_logger
from backend.utils.lyrics_fetcher import MAX_LYRICS_TRACKS

_BASE = 'https://lrclib.net/api/'
_USER_AGENT = 'self-hosted-media-downloader/2.0'
# The lyrics are only in time with the song if it is the same recording.
_MAX_LENGTH_GAP = 2.0
_PAUSE = 0.25   # LRCLIB asks for a short delay between requests
_LOOKUPS_AT_ONCE = 3

_STAMP_RE = re.compile(r'\[(\d+):(\d{1,2})(?:[.:](\d{1,3}))?\]')
# How long a line stays up when nothing says it ended.
_LAST_LINE_SECONDS = 6.0


class LookupPaused(Exception):
    """LRCLIB asked us to stop for now, or can't be reached."""


def _get(path: str, params: dict):
    url = f"{_BASE}{path}?{urllib.parse.urlencode({k: v for k, v in params.items() if v})}"
    req = urllib.request.Request(url, headers={'User-Agent': _USER_AGENT})
    try:
        with urllib.request.urlopen(req, timeout=6) as resp:
            return json.loads(resp.read().decode('utf-8'))
    except urllib.error.HTTPError as e:
        if e.code == 429:
            raise LookupPaused('rate limited')
        if e.code == 404:
            return None
        raise
    except OSError as e:
        # Waiting again for every song would hold up the whole album.
        raise LookupPaused(f'unreachable ({e})')


def _same_length(record: dict, duration: float) -> bool:
    return abs(float(record.get('duration') or 0) - duration) <= _MAX_LENGTH_GAP


def lookup(artist: str, title: str, album: str, duration: float) -> dict:
    """{'plain', 'synced'} for one song; empty strings when there is no match."""
    empty = {'plain': '', 'synced': ''}
    if not (artist and title and duration):
        return empty

    names = [(artist, title)]
    if ' - ' in title:
        # Uploads are often titled "Artist - Song" under a channel's own name.
        names.append(tuple(p.strip() for p in title.split(' - ', 1)))

    best = None
    for who, what in names:
        record = _get('get', {'artist_name': who, 'track_name': what,
                              'album_name': album, 'duration': round(duration)})
        if record and _same_length(record, duration):
            best = record
        if not (best and best.get('syncedLyrics')):
            time.sleep(_PAUSE)
            found = _get('search', {'artist_name': who, 'track_name': what}) or []
            matches = [r for r in found if _same_length(r, duration)]
            timed = next((r for r in matches if r.get('syncedLyrics')), None)
            best = timed or best or (matches[0] if matches else None)
        if best:
            break
        time.sleep(_PAUSE)
    if not best:
        return empty
    return {'plain': (best.get('plainLyrics') or '').strip(),
            'synced': (best.get('syncedLyrics') or '').strip()}


def parse_lrc(text: str) -> List[Tuple[float, str]]:
    """[(seconds, line)] in order. An empty line marks where singing stops."""
    lines = []
    for raw in (text or '').splitlines():
        stamps = list(_STAMP_RE.finditer(raw))
        if not stamps:
            continue
        words = raw[stamps[-1].end():].strip()
        for m in stamps:
            fraction = float(f"0.{m.group(3)}") if m.group(3) else 0.0
            lines.append((int(m.group(1)) * 60 + int(m.group(2)) + fraction, words))
    return sorted(lines, key=lambda x: x[0])


def _clock(seconds: float) -> str:
    ms = max(0, round(seconds * 1000))
    return (f"{ms // 3600000:02d}:{ms // 60000 % 60:02d}:"
            f"{ms // 1000 % 60:02d},{ms % 1000:03d}")


def to_srt(songs: List[Tuple[float, float, str]]) -> str:
    """One SRT from [(start of the song, its length, its LRC text)]."""
    cues = []
    for offset, length, lrc in songs:
        lines = parse_lrc(lrc)
        for n, (start, words) in enumerate(lines):
            if not words:
                continue
            end = lines[n + 1][0] if n + 1 < len(lines) else start + _LAST_LINE_SECONDS
            if length:
                end = min(end, length)
            if end > start:
                cues.append((offset + start, offset + end, words))
    return '\n'.join(
        f"{n}\n{_clock(a)} --> {_clock(b)}\n{words}\n"
        for n, (a, b, words) in enumerate(cues, 1)
    )


_SUBTITLE_CODEC = {'.mp4': 'mov_text', '.mkv': 'srt', '.webm': 'webvtt'}


def _mp4_boxes(f, start: int, end: int):
    """(type, first byte of the content, end) of each box in a range."""
    at = start
    while at + 8 <= end:
        f.seek(at)
        size, kind = struct.unpack('>I4s', f.read(8))
        head = 8
        if size == 1:
            size, head = struct.unpack('>Q', f.read(8))[0], 16
        elif size == 0:
            size = end - at
        if size < head:
            return
        yield kind, at + head, at + size
        at += size


def _subtitles_off(path: Path):
    """Clear the "enabled" flag on an MP4's subtitle tracks.

    ffmpeg always enables the first track of each kind, and some players then
    show the lyrics without being asked.
    """
    with open(path, 'r+b') as f:
        for kind, a, b in _mp4_boxes(f, 0, path.stat().st_size):
            if kind != b'moov':
                continue
            for kind, a, b in list(_mp4_boxes(f, a, b)):
                if kind != b'trak':
                    continue
                parts = {k: (x, y) for k, x, y in _mp4_boxes(f, a, b)}
                handler = next((x for k, x, _ in _mp4_boxes(f, *parts[b'mdia'])
                                if k == b'hdlr'), None)
                if handler is None:
                    continue
                f.seek(handler + 8)
                if f.read(4) not in (b'sbtl', b'text', b'subt'):
                    continue
                flags = parts[b'tkhd'][0] + 3   # low byte, after the version
                f.seek(flags)
                value = f.read(1)[0]
                f.seek(flags)
                f.write(bytes([value & ~1]))


def add_to_video(path: str, srt: str, plain: str,
                 cancelled: Callable[[], bool] = lambda: False) -> bool:
    """Put lyrics into a finished video without re-encoding it. Blocking.

    The original is only replaced once the new file is complete.
    """
    from backend.utils.tag_writer import write_lyrics

    target = Path(path)
    ext = target.suffix.lower()
    if ext not in _SUBTITLE_CODEC or not (srt or plain):
        return False
    if ext == '.mp4' and not srt:
        return write_lyrics(path, plain)

    work = target.with_name(f'.lyrics_{target.stem[:80]}{ext}')
    subs = work.with_suffix('.srt')
    try:
        cmd = ['ffmpeg', '-v', 'error', '-y', '-i', str(target)]
        if srt:
            subs.write_text(srt, encoding='utf-8')
            cmd += ['-i', str(subs)]
        # ffmpeg writes the chapters anew, so an MP4's old chapter track (data)
        # is left behind.
        cmd += ['-map', '0', '-map', '-0:d?', '-c', 'copy']
        if srt:
            # Off until the viewer turns it on.
            cmd += ['-map', '1:s:0', '-c:s', _SUBTITLE_CODEC[ext],
                    '-metadata:s:s:0', 'title=Lyrics', '-disposition:s:0', '0']
        if plain and ext != '.mp4':
            cmd += ['-metadata', f'LYRICS={plain}']
        if ext == '.mp4':
            cmd += ['-movflags', '+faststart']
        if ext == '.mkv':
            # Players show the first subtitle unless told it isn't a default.
            cmd += ['-default_mode', 'passthrough']
        done = subprocess.run(cmd + [str(work)], capture_output=True, text=True, timeout=600)
        if done.returncode or not work.is_file() or not work.stat().st_size:
            app_logger.warning(f"Could not add lyrics to {target.name}: {done.stderr[-300:]}")
            return False
        if srt and ext == '.mp4':
            _subtitles_off(work)
        if cancelled():
            return False   # its files are being removed
        os.replace(work, target)
    finally:
        work.unlink(missing_ok=True)
        subs.unlink(missing_ok=True)
    if ext == '.mp4' and plain:
        write_lyrics(path, plain)
    return True


def _songs_of(metadata: dict) -> List[dict]:
    artist = metadata.get('artist') or ''
    if not metadata.get('is_playlist'):
        return [{'number': 1, 'title': metadata.get('title') or '', 'artist': artist,
                 'album': metadata.get('album') or '', 'duration': metadata.get('duration') or 0}]
    return [
        {'number': int(t.get('index') or n), 'title': t.get('title') or '',
         'artist': t.get('artist') or artist, 'album': metadata.get('album') or '',
         'duration': t.get('duration') or 0}
        for n, t in enumerate(metadata.get('tracks') or [], 1)
    ][:MAX_LYRICS_TRACKS]


def look_up_songs(metadata: dict, cancelled: Callable[[], bool] = lambda: False) -> List[dict]:
    """The songs of a download, each with 'plain' and 'synced' from LRCLIB.

    Blocking. Needs only the names, so it can run while the songs download.
    """
    songs = _songs_of(metadata)
    paused = threading.Event()

    def look_up(song: dict):
        song.update(plain='', synced='')
        if paused.is_set() or cancelled():
            return
        try:
            song.update(lookup(song['artist'], song['title'], song['album'],
                               float(song['duration'] or 0)))
            time.sleep(_PAUSE)
        except LookupPaused as e:
            if not paused.is_set():
                app_logger.warning(f"No timed lyrics for the rest: LRCLIB {e}")
            paused.set()
        except Exception as e:
            app_logger.debug(f"Lyrics lookup failed for {song['title']}: {e}")

    if not settings.LYRICS_LOOKUP:
        paused.set()
    with ThreadPoolExecutor(max_workers=_LOOKUPS_AT_ONCE) as pool:
        list(pool.map(look_up, songs))
    return songs


def add_lyrics_to_download(path: str, metadata: dict, known: Optional[list] = None,
                           cancelled: Callable[[], bool] = lambda: False,
                           songs: Optional[List[dict]] = None) -> int:
    """Embed lyrics in a finished video or a folder of them.

    `known` is the text already read from Bandcamp ([{'title', 'lyrics'}]). It
    is the band's own, so it wins over LRCLIB's for the saved text. `songs` is
    what look_up_songs() found; without it the lookup happens here.
    Returns how many files got lyrics. Blocking.
    """
    target = Path(path)
    if songs is None:
        songs = look_up_songs(metadata, cancelled)
    if cancelled():
        return 0
    own = {(e.get('title') or '').strip().lower(): (e.get('lyrics') or '').strip()
           for e in (known or [])}
    for song in songs:
        song['plain'] = own.get(song['title'].strip().lower()) or song['plain']

    if target.is_dir():
        by_number = {s['number']: s for s in songs}

        def add(f: Path) -> bool:
            number = f.stem.partition(' - ')[0]
            song = by_number.get(int(number)) if number.isdigit() else None
            if not song or f.suffix.lower() not in _SUBTITLE_CODEC:
                return False
            srt = to_srt([(0, song['duration'], song['synced'])])
            return add_to_video(str(f), srt, song['plain'], cancelled)
        with ThreadPoolExecutor(max_workers=4) as pool:
            return sum(pool.map(add, sorted(target.iterdir())))

    if not metadata.get('is_playlist'):
        song = songs[0]
        return int(add_to_video(path, to_srt([(0, song['duration'], song['synced'])]),
                                song['plain'], cancelled))

    # A merged album: each song's lines move to where the song starts.
    from backend.utils.ffmpeg_handler import get_media_chapters
    by_title = {s['title'].strip().lower(): s for s in songs}
    placed = []
    for chapter in get_media_chapters(path):
        song = by_title.get((chapter.get('title') or '').strip().lower())
        if song and song['synced']:
            placed.append((chapter['start'], song['duration'], song['synced']))
    plain = '\n\n'.join(f"{s['title']}\n\n{s['plain']}" for s in songs if s['plain'])
    return int(add_to_video(path, to_srt(placed), plain, cancelled))
