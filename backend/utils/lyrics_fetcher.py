"""Fetch track lyrics, and the band's YouTube link, from Bandcamp.

Bandcamp embeds each track's full lyrics in the track page's ``data-tralbum``
JSON (album pages only carry a ``has_lyrics`` flag, not the text). YouTube and
SoundCloud don't publish lyrics, so this is Bandcamp-only. Fetching happens in
the background after a download finishes — never on the validation path.
"""
import html
import json
import re
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from typing import Callable

from backend.logger import app_logger
from backend.utils.site_reads import bandcamp_page, clean_url, songs_without_lyrics

_TRALBUM_RE = re.compile(r'data-tralbum="([^"]+)"')

# One page fetch per track — cap so a giant discography can't stall the queue.
MAX_LYRICS_TRACKS = 30
LYRICS_WORKERS = 4


def _fetch_page(url: str, timeout: int = 15) -> str:
    req = urllib.request.Request(url, headers={'User-Agent': 'Mozilla/5.0 (Median)'})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode('utf-8', 'replace')


def _track_page_lyrics(url: str) -> str:
    match = _TRALBUM_RE.search(bandcamp_page(url, lambda: _fetch_page(url)))
    if not match:
        return ''
    data = json.loads(html.unescape(match.group(1)))
    trackinfo = data.get('trackinfo') or []
    if not trackinfo:
        return ''
    return (trackinfo[0].get('lyrics') or '').strip()


def fetch_bandcamp_lyrics(metadata: dict,
                          cancelled: Callable[[], bool] = lambda: False) -> list:
    """[{'title', 'lyrics'}] for every track that has lyrics; [] when none.

    Works for both albums (per-track page URLs from the playlist metadata)
    and single tracks (the download URL itself). Failures are per-track and
    non-fatal — lyrics are a bonus, never a blocker.
    """
    if metadata.get('is_playlist'):
        entries = [
            {'title': t.get('title', ''), 'url': t.get('url', ''),
             'number': t.get('index')}
            for t in (metadata.get('tracks') or [])[:MAX_LYRICS_TRACKS]
        ]
        # The album page says which songs have lyrics. Only those are opened.
        album = metadata.get('url') or ''
        if 'bandcamp.com/album/' in album:
            try:
                bandcamp_page(album, lambda: _fetch_page(album))
            except Exception as e:
                app_logger.debug(f"Album page not read for lyrics: {e}")
            without = songs_without_lyrics(album)
            entries = [e for e in entries if clean_url(e['url']) not in without]
    else:
        entries = [{'title': metadata.get('title', ''), 'url': metadata.get('url', '')}]

    def fetch(entry):
        url = entry['url']
        if cancelled() or 'bandcamp.com' not in url or not url.startswith('http'):
            return ''
        try:
            return _track_page_lyrics(url)
        except Exception as e:
            app_logger.debug(f"Lyrics fetch failed for {url}: {e}")
            return ''

    # A few pages at a time: one by one, an album waited here for a minute
    # after its files were already finished.
    with ThreadPoolExecutor(max_workers=LYRICS_WORKERS) as pool:
        pages = list(pool.map(fetch, entries))

    results = []
    for entry, lyrics in zip(entries, pages):
        if lyrics:
            results.append({'title': entry['title'], 'lyrics': lyrics,
                            'number': entry.get('number')})

    if results:
        app_logger.info(f"Fetched lyrics for {len(results)}/{len(entries)} tracks")
    return results


# The parts of a Bandcamp page the band writes itself. The rest of the page can
# carry YouTube links that aren't theirs. In order of trust: the sidebar links,
# then the bio, then the release's own text.
_BAND_AREAS = [
    re.compile(r'<(ol|ul)[^>]*\bid="band-links"[^>]*>(?P<area>.*?)</\1>', re.S),
    # The picture across the top of the page, with places on it to click.
    re.compile(r'<(map)\b[^>]*>(?P<area>.*?)</\1>', re.S),
    re.compile(r'<(p|div)[^>]*\bid="bio-text"[^>]*>(?P<area>.*?)</\1>', re.S),
    re.compile(r'<(div)[^>]*\bclass="[^"]*\btralbum-about\b[^"]*"[^>]*>(?P<area>.*?)</\1>', re.S),
    re.compile(r'<(div)[^>]*\bclass="[^"]*\btralbum-credits\b[^"]*"[^>]*>(?P<area>.*?)</\1>', re.S),
]
_YOUTUBE_RE = re.compile(
    r'(?:https?://)?(?:(?:www|m|music)\.)?(?:youtube\.com|youtu\.be)/[^\s"\'<>()]+', re.I)
_YOUTUBE_CHANNEL_RE = re.compile(r'youtube\.com/(?:@|channel/|c/|user/)', re.I)


def _find_youtube_link(page: str) -> str:
    found = []
    for area_re in _BAND_AREAS:
        for area in area_re.finditer(page):
            # Bandcamp's long texts carry <wbr> inside addresses.
            text = re.sub(r'</?wbr\s*/?>', '', html.unescape(area.group('area')))
            found += [m.rstrip('.,;:!?') for m in _YOUTUBE_RE.findall(text)]
    # A channel beats a link to one video, wherever each was written.
    link = next((f for f in found if _YOUTUBE_CHANNEL_RE.search(f)),
                found[0] if found else '')
    if link and not link.lower().startswith('http'):
        link = f'https://{link}'
    return link


def fetch_bandcamp_youtube(metadata: dict) -> str:
    """The YouTube link the band puts on its Bandcamp page, or ''."""
    url = metadata.get('url') or ''
    if 'bandcamp.com' not in url or not url.startswith('http'):
        return ''
    try:
        return _find_youtube_link(bandcamp_page(url, lambda: _fetch_page(url)))
    except Exception as e:
        app_logger.debug(f"YouTube link lookup failed for {url}: {e}")
        return ''
