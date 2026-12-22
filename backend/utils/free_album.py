"""Free Bandcamp albums that are only offered whole.

Some bands give the album away as one file while each song alone only streams
at 128 kbps. That file holds the same songs in full quality, so it is fetched
once and its songs take the place of the streams.
"""
import json
import html
import re
import threading
import zipfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Callable, Optional

from backend.logger import app_logger
from backend.utils import site_reads

_PARTS = 4             # connections for the one big file
_CHUNK = 256 * 1024


def _blob(page: str) -> dict:
    found = re.search(r'data-blob=(["\'])(.*?)\1', page or '', re.S)
    return json.loads(html.unescape(found.group(2))) if found else {}


def _file_address(ydl, page_url: str, wanted: str) -> str:
    """Where the album lies in the wanted format. Bandcamp has to be asked twice."""
    item = (_blob(_text(ydl, page_url)).get('digital_items') or [{}])[0]
    url = ((item.get('downloads') or {}).get(wanted) or {}).get('url')
    if not url:
        return ''
    ready = _answer(_text(ydl, url.replace('/download/', '/statdownload/') + '&.vrs=1',
                          accept='application/json'))
    return ready.get('retry_url') or ready.get('download_url') or url


def _answer(text: str) -> dict:
    """The data in Bandcamp's reply, plain or wrapped in a line of script."""
    for brace in re.finditer(r'{', text):
        try:
            return json.JSONDecoder().raw_decode(text, brace.start())[0]
        except ValueError:
            continue   # a brace of the script itself
    raise ValueError('Bandcamp answered without any data')


def _text(ydl, url: str, accept: str = '') -> str:
    from yt_dlp.networking import Request

    with ydl.urlopen(Request(url, headers={'Accept': accept} if accept else {})) as answer:
        return answer.read().decode('utf-8', 'replace')


def _fetch(ydl, url: str, target: Path, stopped: Callable[[], bool],
           on_progress: Callable[[int, int], None]):
    """Download one big file over several connections, or one if refused."""
    from yt_dlp.networking import Request

    def ask(first=None, last=None):
        headers = {} if first is None else {'Range': f'bytes={first}-{last}'}
        return ydl.urlopen(Request(url, headers=headers))

    with ask(0, 0) as probe:
        size = (int((probe.headers.get('Content-Range') or '/0').rpartition('/')[2])
                if probe.status == 206 else 0)
    done, lock = [0], threading.Lock()

    def copy(first=None, last=None):
        with ask(first, last) as answer, open(target, 'r+b') as out:
            if first is not None and answer.status != 206:
                raise OSError('the server sent the whole file for a part of it')
            total = size or int(answer.headers.get('Content-Length') or 0)
            out.seek(first or 0)
            while chunk := answer.read(_CHUNK):
                if stopped():
                    raise InterruptedError('cancelled')
                out.write(chunk)
                with lock:
                    done[0] += len(chunk)
                    on_progress(done[0], total)

    with open(target, 'wb') as out:
        out.truncate(size)
    if not size:
        copy()
        return
    step = size // _PARTS + 1
    with ThreadPoolExecutor(_PARTS) as pool:
        list(pool.map(lambda n: copy(n * step, min(size, (n + 1) * step) - 1), range(_PARTS)))
    if done[0] != size:
        raise OSError(f'{done[0]} of {size} bytes arrived')


def _track_number(path: Path) -> Optional[int]:
    import mutagen
    try:
        value = (mutagen.File(path, easy=True) or {}).get('tracknumber')
        return int(str(value[0]).split('/')[0])
    except Exception:
        return None


def use_free_album(album_url: str, ydl_format: str, folder: Path,
                   stopped: Callable[[], bool] = lambda: False,
                   on_progress: Callable[[int, int], None] = lambda done, total: None) -> Optional[int]:
    """Fetch the album's free file into `folder` and hand its songs to yt-dlp.

    Returns how many songs that gave; 0 when the album isn't free, when its
    songs are free one by one (they are then fetched side by side, which is
    faster), or when cancelled. None when the album is free but its file could
    not be had. The streams are used in all those cases. The download itself
    has to allow file:// addresses. Blocking.
    """
    from backend.utils.ydl_opts_builder import new_ydl

    try:
        with new_ydl({'quiet': True, 'no_warnings': True, 'format': ydl_format,
                      'socket_timeout': 30}) as ydl:
            def read(url):
                return site_reads.bandcamp_page(url, lambda: _text(ydl, url))

            page = read(album_url)
            album = site_reads.read_tralbum(page)
            offer = album.get('freeDownloadPage')
            songs, _ = site_reads.songs_from_album(album_url, page)
            if not offer or not songs:
                return 0
            if site_reads.read_tralbum(read(next(iter(songs)))).get('freeDownloadPage'):
                return 0

            wanted, = site_reads.free_files(ydl_format, True)
            address = _file_address(ydl, offer, wanted)
            if not address:
                raise ValueError(f'Bandcamp does not list it as {wanted}')
            folder.mkdir(parents=True, exist_ok=True)
            packed = folder / 'album.zip'
            _fetch(ydl, address, packed, stopped, on_progress)

        files = {}
        with zipfile.ZipFile(packed) as z:
            for n, name in enumerate(z.namelist()):
                ext = Path(name).suffix.lower()
                if ext not in ('.mp3', '.flac', '.m4a'):
                    continue
                out = folder / f'{n:03d}{ext}'   # never the name in the archive
                with z.open(name) as src, open(out, 'wb') as dst:
                    while chunk := src.read(_CHUNK):
                        dst.write(chunk)
                files[_track_number(out)] = out
        packed.unlink()

        given = 0
        for address, song in songs.items():
            file = files.get(song['track_number'])
            if file is None:
                continue
            kind = wanted.split('-')[0]
            song['formats'] = [{
                'format_id': wanted, 'url': file.resolve().as_uri(), 'ext': file.suffix[1:],
                'acodec': kind, 'vcodec': 'none', 'filesize': file.stat().st_size,
            }]
            site_reads.offer_song(address, song)
            given += 1
        app_logger.info(f"Free album file ({wanted}) used for {given} of {len(songs)} songs")
        return given
    except InterruptedError:
        return 0
    except Exception as e:
        app_logger.warning(f"Free album file not used, taking the streams: {e}")
        return None
