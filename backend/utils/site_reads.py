"""Read each page of a site once.

Checking a link, downloading it and finding its lyrics all need the same pages,
and yt-dlp reads them again each time. That is slow, and Bandcamp answers too
many requests by refusing everyone at this address for a while (HTTP 429).

`share_reads(ydl)` lets a YoutubeDL use what an earlier one read moments ago.
A Bandcamp album's own page already lists every song with its length and its
stream, so the songs' pages are only opened when they hold something more.
"""
import copy
import html
import json
import re
import threading
import time
from collections import OrderedDict

from backend.logger import app_logger

# Well inside the life of the addresses the sites hand out. Bandcamp's and
# YouTube's last hours; SoundCloud's less, so its songs are kept briefly.
_KEEP_SECONDS = 20 * 60
_KEEP_SOUNDCLOUD = 3 * 60


class _Shelf:
    """The newest few results, each for a limited time. Safe across threads."""

    def __init__(self, size: int):
        self._size = size
        self._items = OrderedDict()
        self._lock = threading.Lock()

    def put(self, key, value, seconds: float = _KEEP_SECONDS):
        with self._lock:
            self._items[key] = (time.monotonic() + seconds, value)
            self._items.move_to_end(key)
            while len(self._items) > self._size:
                self._items.popitem(last=False)

    def get(self, key, take: bool = False):
        with self._lock:
            until, value = self._items.get(key, (0, None))
            if take or until < time.monotonic():
                self._items.pop(key, None)
            return value if until >= time.monotonic() else None

    def clear(self):
        with self._lock:
            self._items.clear()


_results = _Shelf(400)   # what an extractor returned for one address
_pages = _Shelf(60)      # Bandcamp pages, as text
# So two readers of one address don't both fetch it.
_reading = [threading.Lock() for _ in range(64)]


def forget_reads():
    _results.clear()
    _pages.clear()


def clean_url(url: str) -> str:
    return (url or '').split('#')[0].split('?')[0].rstrip('/').replace('http://', 'https://')


def song_name(name: str, artist: str) -> str:
    """The name without its band in front: a split album's page lists each song
    as "Band - Song", next to the band's name on its own."""
    for dash in (' - ', ' – ', ' — ', ' | '):
        start = f'{artist}{dash}'
        if artist and (name or '').lower().startswith(start.lower()):
            return name[len(start):].strip() or name
    return name


def read_tralbum(page: str) -> dict:
    found = re.search(r'data-tralbum=(["\'])(.*?)\1', page or '', re.S)
    try:
        return json.loads(html.unescape(found.group(2))) if found else {}
    except ValueError:
        return {}


# Bandcamp's genres are written as addresses. These don't follow from theirs.
_GENRE_NAMES = {'hip-hop-rap': 'Hip-Hop/Rap', 'r-b-soul': 'R&B/Soul', 'spoken-word': 'Spoken Word'}


def bandcamp_genre(page: str) -> str:
    """The genre the band chose on Bandcamp, or ''.

    The tags of a release are free text in any order, so the first of them can
    be anything. A label's page carries the label's genre, which says nothing
    about the band.
    """
    found = re.search(r'<script type="application/ld\+json">(.*?)</script>', page or '', re.S)
    try:
        release = json.loads(found.group(1)) if found else {}
        page_of, band = release.get('publisher') or {}, release.get('byArtist') or {}
        where = re.search(r'/discover/([a-z0-9-]+)', page_of.get('genre') or '')
        if not where or (page_of.get('name') or '').casefold() != (band.get('name') or '').casefold():
            return ''
    except (ValueError, AttributeError, TypeError):
        return ''
    slug = where.group(1)
    return _GENRE_NAMES.get(slug) or slug.replace('-', ' ').title()


def bandcamp_page(url: str, fetch) -> str:
    """A Bandcamp page as text: the one read earlier, or `fetch()`'s."""
    url = clean_url(url)
    with _reading[hash(url) % len(_reading)]:
        page = _pages.get(url)
        if page is None:
            page = fetch() or ''
            if read_tralbum(page):
                _pages.put(url, page)
        return page


def songs_without_lyrics(album_url: str) -> set:
    """Addresses of the songs the album page says have no lyrics."""
    from urllib.parse import urljoin
    page = _pages.get(clean_url(album_url))
    return {clean_url(urljoin(album_url, t['title_link']))
            for t in read_tralbum(page).get('trackinfo') or []
            if t.get('title_link') and t.get('has_lyrics') is False}


def songs_from_album(album_url: str, page: str) -> tuple:
    """What the songs' own pages would have given, read from the album's.

    Returns ({song address: result}, whether that is all there is). A free
    album's songs lead to files in full quality that only their pages know of.
    """
    from yt_dlp.utils import float_or_none, int_or_none, str_or_none, unified_timestamp
    from urllib.parse import urljoin

    album = read_tralbum(page)
    current = album.get('current') or {}
    complete = not (album.get('freeDownloadPage') or any(
        s.get('has_free_download') or s.get('free_album_download')
        for s in album.get('trackinfo') or []))
    artist = album.get('artist') or current.get('artist')
    tags = [html.unescape(re.sub(r'<[^>]+>', '', t)).strip() for t in
            re.findall(r'<a\b[^>]*\bclass="tag"[^>]*>(.*?)</a>', page, re.S)]
    host = re.match(r'https?://([^/]+)', album_url).group(1)
    art = album.get('art_id')
    genre = bandcamp_genre(page)

    songs = {}
    for song in album.get('trackinfo') or []:
        streams = [(k, v) for k, v in (song.get('file') or {}).items() if v]
        if not streams or not song.get('title_link') or not song.get('duration'):
            continue
        by = song.get('artist') or artist
        name = song_name(song.get('title'), by)
        songs[clean_url(urljoin(album_url, song['title_link']))] = {
            'id': str_or_none(song.get('track_id') or song.get('id')),
            'title': f'{by} - {name}' if by else name,
            'track': name, 'artist': by, 'uploader': by,
            'album': current.get('title'), 'album_artist': artist,
            'uploader_id': host.split('.')[0], 'uploader_url': f'https://{host}',
            'thumbnail': (f'https://f4.bcbits.com/img/a{int(art):010d}_10.jpg' if art
                          else None),
            'timestamp': unified_timestamp(
                current.get('publish_date') or album.get('album_publish_date')),
            'release_timestamp': unified_timestamp(
                album.get('album_release_date') or current.get('release_date')),
            'duration': float_or_none(song['duration']),
            'track_number': int_or_none(song.get('track_num')),
            'track_id': str_or_none(song.get('track_id') or song.get('id')),
            'tags': tags, **({'genre': genre} if genre else {}),
            'formats': [{
                'format_id': k, 'url': f'https:{v}' if v.startswith('//') else v,
                'ext': k.split('-')[0], 'acodec': k.split('-')[0], 'vcodec': 'none',
                'abr': int_or_none(k.partition('-')[2]),
            } for k, v in streams],
        }
    return songs, complete


def offer_song(address: str, info: dict):
    """Give the next download of a song this result instead of its page's."""
    _results.put(('Bandcamp', clean_url(address)), info)


def free_files(chosen, downloading: bool) -> tuple:
    """Which files of a free download to ask for: the one this job will take.

    Bandcamp offers ten, and yt-dlp asks for the address of each: six seconds a
    song. get_ydl_opts names the MP3 when that is what it wants. While
    a link is only being checked, the choice is still open.
    """
    if not downloading:
        return 'flac', 'mp3-320'
    return ('mp3-320',) if 'mp3-320' in str(chosen or '') else ('flac',)


def share_reads(ydl):
    """Make `ydl` use what was just read, and leave what it reads for others.

    A song's result is used for one download only: a second attempt has to ask
    the site again, because a refused address stays refused.
    """
    downloading = not (ydl.params.get('skip_download') or ydl.params.get('simulate'))
    find = ydl.get_info_extractor
    ready = {}

    def finder(key):
        if key not in ready:
            ie = find(key)
            if key in ('Bandcamp', 'BandcampAlbum'):
                _read_pages_once(ie, free_files(ydl.params.get('format'), downloading))
            if key in ('Bandcamp', 'BandcampAlbum', 'Soundcloud', 'SoundcloudSet', 'Youtube'):
                _remember_results(ie, key, downloading)
            ready[key] = ie
        return ready[key]
    ydl.get_info_extractor = finder


def _read_pages_once(ie, free_files: tuple):
    download, read_json = ie._download_webpage, ie._download_json

    def page(url, *args, **kwargs):
        if not re.search(r'/(?:album|track)/[^/]+$', clean_url(url)):
            return download(url, *args, **kwargs)
        return bandcamp_page(url, lambda: download(url, *args, **kwargs))

    def file_address(url, video_id, note=None, *args, **kwargs):
        wanted = re.fullmatch(r'Downloading (\S+) JSON', note or '')
        if '/statdownload/' not in url or not wanted:
            return read_json(url, video_id, note, *args, **kwargs)
        if wanted.group(1) not in free_files:
            return None
        # Without it the song would quietly come in stream quality.
        return (read_json(url, video_id, note, *args, **kwargs)
                or read_json(url, video_id, note, *args, **kwargs))

    ie._download_webpage, ie._download_json = page, file_address


def _remember_results(ie, key: str, downloading: bool):
    extract = ie.extract
    keep = _KEEP_SOUNDCLOUD if key.startswith('Soundcloud') else _KEEP_SECONDS
    is_list = key in ('BandcampAlbum', 'SoundcloudSet')

    def once(url):
        exact = key == 'Youtube' or (key.startswith('Soundcloud') and '?' in url)
        name = (key, url if exact else clean_url(url))
        known = _results.get(name, take=downloading and not is_list)
        if known is None and not downloading:
            known = _results.get((*name, 'preview'))
        if known is None:
            known = extract(url)
            if key == 'Bandcamp' and known and known.get('thumbnail'):
                # 1200 px instead of 700, sharper as cover art.
                known['thumbnail'] = re.sub(r'_\d+\.jpg$', '_10.jpg', known['thumbnail'])
            if key == 'Bandcamp' and known and known.get('artist') and known.get('track'):
                known['track'] = song_name(known['track'], known['artist'])
                known['title'] = f"{known['artist']} - {known['track']}"
            if key in ('Bandcamp', 'BandcampAlbum') and isinstance(known, dict):
                genre = bandcamp_genre(_pages.get(clean_url(url)))
                if genre:
                    known['genre'] = genre
            if not isinstance(known, dict) or (
                    is_list and not isinstance(known.get('entries'), list)):
                return known   # a list read bit by bit can't be used twice
            if is_list or not downloading:
                try:
                    _results.put(name, copy.deepcopy(known), keep)
                except Exception:
                    return known   # a live stream, for one, can't be kept
        if key == 'BandcampAlbum':
            try:
                songs, complete = songs_from_album(url, _pages.get(clean_url(url)) or '')
                for song, info in songs.items():
                    where = ('Bandcamp', song) if complete else ('Bandcamp', song, 'preview')
                    _results.put(where, info)
            except Exception as e:
                app_logger.debug(f"Songs not read from the album page: {e}")
        return copy.deepcopy(known) if is_list or not downloading else known
    ie.extract = once
