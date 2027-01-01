"""Resolve an artist's full discography from the URL of one album or song.

Given any URL Median already accepts, work out where that platform lists the
artist's other releases, then return every album found there, and after them
the songs released on their own (marked 'single'). Each is queued as its own
download, so the library ends up with one folder per release instead of
everything flattened together.

Only the album URLs and titles are collected here — resolving every album's
full tracklist up front would take minutes for a large discography. That work
happens per album inside the download queue.
"""
import asyncio
import re
import time
import unicodedata
from typing import Optional
from urllib.parse import parse_qs, urlencode, urljoin, urlparse, urlunparse

from backend.config import settings
from backend.logger import app_logger
from backend.utils.cache_manager import metadata_cache
from backend.utils.validators import detect_platform
from backend.utils.ydl_opts_builder import new_ydl

# Cache key prefix — the discography listing is stored in the same table as
# track metadata, so it needs a namespace that can never collide with a URL.
# The number goes up when the listing changes, so an old one isn't used.
_CACHE_PREFIX = 'discography3::'
_CACHE_TTL = 6 * 3600

# A /music page is read whole, since a label's own releases can be anywhere on it.
_BANDCAMP_PAGE_LIMIT = 5000

_BANDCAMP_HOST_RE = re.compile(r'^([\w-]+\.bandcamp\.com)$', re.IGNORECASE)
_SOUNDCLOUD_USER_RE = re.compile(r'^/([\w-]+)', re.IGNORECASE)


def _clean_url(url: str) -> str:
    """Normalize an album URL so the same album can't appear twice.

    Tracking junk (Bandcamp's ?from=hp, #fragments) is dropped, but a YouTube
    album is identified *only* by its ?list= id — strip that and every album on
    a channel collapses into one unusable https://youtube.com/playlist.
    """
    p = urlparse(url)
    list_id = parse_qs(p.query).get('list', [''])[0]
    query = urlencode({'list': list_id}) if list_id else ''
    return urlunparse((p.scheme, p.netloc.lower(), p.path.rstrip('/'), '', query, ''))


def _title_from_url(url: str) -> str:
    """Human-readable title from an album slug, for platforms whose listing
    pages report links without titles (Bandcamp's /music grid). The real title
    replaces this once the album's own metadata is extracted at download time."""
    slug = urlparse(url).path.rstrip('/').rsplit('/', 1)[-1]
    words = [w for w in re.split(r'[-_]+', slug) if w]
    return ' '.join(w.capitalize() for w in words) or 'Untitled Album'


def artist_pages(url: str, metadata: Optional[dict] = None) -> list:
    """Candidate 'all releases by this artist' pages, best guess first.

    Each platform buries the discography somewhere different, and not every
    artist uses every tab — so return every plausible page and let the caller
    try them in order until one yields albums.
    """
    metadata = metadata or {}
    platform = detect_platform(url) or ''
    parsed = urlparse(url if '://' in url else f'https://{url}')

    if platform == 'bandcamp':
        if _BANDCAMP_HOST_RE.match(parsed.netloc):
            return [f'https://{parsed.netloc.lower()}/music']
        return []

    if platform == 'soundcloud':
        # A share link (on.soundcloud.com/Xy7Kp2) carries a code, not a user —
        # reading its path gave soundcloud.com/Xy7Kp2. The uploader URL from
        # the extracted metadata names the real account (BE-035).
        uploader = (metadata.get('artist_url') or '').strip()
        if uploader and urlparse(uploader).netloc.lower().endswith('soundcloud.com'):
            parsed = urlparse(uploader)
        elif parsed.netloc.lower().startswith('on.'):
            return []
        m = _SOUNDCLOUD_USER_RE.match(parsed.path)
        if not m:
            return []
        user = m.group(1)
        # /sets holds both albums and user-made playlists; /albums is the
        # narrower "releases" view but is empty for most accounts.
        return [
            f'https://soundcloud.com/{user}/albums',
            f'https://soundcloud.com/{user}/sets',
        ]

    if platform == 'youtube':
        # A YouTube album is a playlist, and playlist URLs carry no artist —
        # the channel comes from the extracted metadata's uploader/channel URL.
        base = (metadata.get('artist_url') or '').rstrip('/')
        if not base.startswith('http'):
            return []
        return [f'{base}/releases', f'{base}/playlists']

    return []


def _is_album_entry(entry: dict, platform: str) -> bool:
    """Keep album/playlist entries, drop loose singles and non-music links."""
    if not entry:
        return False
    entry_url = entry.get('url') or entry.get('webpage_url') or ''
    if not entry_url.startswith('http'):
        return False

    if platform == 'bandcamp':
        # A Bandcamp /music grid mixes albums and standalone tracks.
        return '/album/' in entry_url
    if platform == 'youtube':
        return 'list=' in entry_url
    if platform == 'soundcloud':
        return '/sets/' in entry_url
    return True


def _is_single_entry(entry: dict, platform: str) -> bool:
    """A song's own page. Whether it is on an album too is not said here."""
    url = urlparse((entry or {}).get('url') or (entry or {}).get('webpage_url') or '')
    if platform == 'bandcamp':
        return bool(url.netloc) and '/track/' in url.path
    if platform == 'soundcloud':
        return (url.netloc.lower() in ('soundcloud.com', 'www.soundcloud.com')
                and len(url.path.strip('/').split('/')) == 2)
    return False


def _entries_to_albums(entries: list, platform: str, wanted=_is_album_entry,
                       limit: int = 0) -> list:
    limit = limit or settings.MAX_DISCOGRAPHY_ALBUMS
    albums = []
    seen = set()
    for entry in entries or []:
        if not wanted(entry, platform):
            continue
        raw_url = entry.get('url') or entry.get('webpage_url')
        album_url = _clean_url(raw_url)
        if album_url in seen:
            continue
        seen.add(album_url)

        title = (entry.get('title') or '').strip()
        albums.append({
            'url': album_url,
            'title': title or _title_from_url(album_url),
            'title_is_guess': not title,
            'thumbnail': entry.get('thumbnail') or '',
            'track_count': int(entry.get('playlist_count') or 0),
            'single': wanted is _is_single_entry,
        })
        if len(albums) >= limit:
            app_logger.warning(f"Discography truncated to {limit} albums")
            break
    return albums


def _entries_to_singles(entries: list, platform: str) -> list:
    # One more than is used, so _list_releases can tell that some were left out.
    return _entries_to_albums(entries, platform, _is_single_entry,
                              settings.MAX_DISCOGRAPHY_ALBUMS + 1)


# What stands between the names of a release by several artists.
_BETWEEN = (r'(?:\s*[/&+,;|•·×、・()\[\]]\s*|\s+[-–—]\s+'
            r'|\s*\b(?:and|with|x|vs\.?|feat\.?|ft\.?|featuring|meets)\s+)')


def _fold(name: str) -> str:
    """A name as it is compared: "The  MICROGRAM" is "microgram". Bandcamp puts
    invisible characters around a slash."""
    name = ''.join(c for c in unicodedata.normalize('NFKC', name or '')
                   if unicodedata.category(c) != 'Cf')
    name = ' '.join(name.casefold().split())
    return name.removeprefix('the ')


def _credits(credit: str, artist: str) -> bool:
    """Whether `artist` is the one named, or one of several: "HKE and Halo Acid"
    is by HKE, "Stella Maris" isn't by Stella."""
    credit, artist = _fold(credit), _fold(artist)
    if not artist:
        return False
    if re.match(r'(?:feat|ft)\b', credit):   # a guest of the owner
        return True
    letters = [''.join(c for c in name if c.isalnum()) for name in (credit, artist)]
    if credit == artist or (letters[0] and letters[0] == letters[1]):
        return True
    return bool(re.search(
        rf'(?:^|{_BETWEEN}+)(?:the )?{re.escape(artist)}(?:$|{_BETWEEN})', credit))


def split_releases(found: dict, *artists: str) -> tuple:
    """(releases by the owner of the page or by one of `artists`, the rest).

    A label's page lists the releases of all its artists. Following the label
    isn't following them, so the rest is only taken when it is asked for.
    """
    names = [n for n in (found.get('owner'), *artists) if n]
    # One page for two names of its owner: "Skee Mask / SCNTST".
    names += [part for n in names if ' / ' in n for part in n.split(' / ')]
    own, others = [], []
    for release in found.get('albums') or []:
        by = release.get('by')
        (own if not by or any(_credits(by, n) for n in names) else others).append(release)
    return own, others


def artist_of_link(url: str, metadata: dict) -> str:
    """Who made the release behind this link. An artist's or label's page opens
    its first release, which says nothing about whose page it is."""
    path = urlparse(url).path
    return (metadata.get('artist') or '') if '/album/' in path or '/track/' in path else ''


def _list_releases(result: dict, albums: list, singles: list, more: bool = False) -> None:
    """Albums first, so a long list of songs can't push one out, and what is by
    others last of all, for the same reason."""
    limit = settings.MAX_DISCOGRAPHY_ALBUMS
    found = albums + singles
    own, others = split_releases({
        'albums': found, 'owner': result.get('owner') or result.get('artist')})
    found = own + others
    result['total'] = len(found)
    result['albums'] = found[:limit]
    result['truncated'] = more or len(found) > limit


async def _flat_entries(page_url: str, limit: int = 0) -> list:
    """Flat-extract a listing page. Returns [] instead of raising — a 404 on
    one candidate page just means we should try the next one."""

    opts = {
        'quiet': True, 'no_warnings': True,
        'extract_flat': 'in_playlist',
        'skip_download': True,
        'socket_timeout': 30,
        # One more than is used, to know when something was left out.
        'playlistend': limit or settings.MAX_DISCOGRAPHY_ALBUMS + 1,
    }

    def _extract():
        try:
            with new_ydl(opts) as ydl:
                return ydl.extract_info(page_url, download=False)
        except Exception as exc:
            app_logger.debug(f"Discography page {page_url!r} failed: {exc}")
            return None

    loop = asyncio.get_running_loop()
    info = await loop.run_in_executor(None, _extract)
    if not info:
        return []
    return list(info.get('entries') or [])


# Bandcamp keeps album titles in two places on a /music page: the first screen
# of releases is server-rendered into the grid, and the rest sit in a JSON blob
# the page uses to lazy-load them. yt-dlp's flat listing reports neither — only
# the links — so without this the picker would show URL slugs.
_BC_CLIENT_ITEMS_RE = re.compile(r'data-client-items="([^"]*)"')
_BC_GRID_LI_RE = re.compile(r'<li[^>]*data-item-id="[^"]*".*?</li>', re.S)
_BC_HREF_RE = re.compile(r'href="([^"]+)"')
_BC_TITLE_RE = re.compile(r'<p class="title"[^>]*>(.*?)</p>', re.S)
_BC_ARTIST_SPAN_RE = re.compile(r'<span class="artist-override"[^>]*>(.*?)</span>', re.S)
_BC_BAND_RE = re.compile(r'\sdata-band="([^"]*)"')
_TAG_RE = re.compile(r'<[^>]+>')
# Classic "indexpage" layout, which some artists still use instead of the
# music grid: <div class="ipCellLabel1"><a href="/album/x">Title</a></div>
_BC_IPCELL_RE = re.compile(
    r'class="ipCellLabel1"[^>]*>\s*<a href="([^"]+)"[^>]*>(.*?)</a>', re.S
)
_BC_ALBUM_HREF_RE = re.compile(r'href="((?:https?://[\w.-]+)?/album/[^"?#]+)')


def _album_path(url: str) -> str:
    return urlparse(url).path.rstrip('/').lower()


def _bandcamp_titles(page_html: str) -> dict:
    """{album path: real title} scraped from a Bandcamp /music page."""
    import html as html_mod
    import json

    titles = {}

    for li in _BC_GRID_LI_RE.findall(page_html):
        href = _BC_HREF_RE.search(li)
        raw_title = _BC_TITLE_RE.search(li)
        if not href or not raw_title:
            continue
        # The title block may carry a second line naming featured artists —
        # drop it so the picker shows the album name alone.
        text = _BC_ARTIST_SPAN_RE.sub('', raw_title.group(1))
        text = html_mod.unescape(_TAG_RE.sub(' ', text))
        title = ' '.join(text.split())
        if title:
            titles[_album_path(href.group(1))] = title

    for href, raw in _BC_IPCELL_RE.findall(page_html):
        title = ' '.join(html_mod.unescape(_TAG_RE.sub(' ', raw)).split())
        if title:
            titles.setdefault(_album_path(href), title)

    blob = _BC_CLIENT_ITEMS_RE.search(page_html)
    if blob:
        try:
            for item in json.loads(html_mod.unescape(blob.group(1))):
                path, title = item.get('page_url'), (item.get('title') or '').strip()
                if path and title:
                    titles.setdefault(_album_path(path), title)
        except (ValueError, TypeError, AttributeError) as e:
            app_logger.debug(f"Bandcamp client-items parse failed: {e}")

    return titles


def _bandcamp_credits(page_html: str) -> tuple:
    """(whose page this is, {release path: artist}) from a /music page.

    Bandcamp names the artist of a release only when it isn't the page's owner.
    """
    import html as html_mod
    import json

    owner, credits = '', {}
    band = _BC_BAND_RE.search(page_html)
    try:
        owner = str(json.loads(html_mod.unescape(band.group(1))).get('name') or '').strip()
    except (AttributeError, ValueError):
        pass

    grid = _BC_GRID_LI_RE.findall(page_html)
    for li in grid:
        href, artist = _BC_HREF_RE.search(li), _BC_ARTIST_SPAN_RE.search(li)
        if href and artist:
            name = html_mod.unescape(_TAG_RE.sub(' ', artist.group(1)))
            credits[_album_path(href.group(1))] = ' '.join(name.split())

    blob = _BC_CLIENT_ITEMS_RE.search(page_html)
    if blob:
        try:
            for item in json.loads(html_mod.unescape(blob.group(1))):
                if item.get('page_url') and item.get('artist'):
                    credits.setdefault(_album_path(item['page_url']), str(item['artist']).strip())
        except (ValueError, TypeError, AttributeError) as e:
            app_logger.debug(f"Bandcamp client-items parse failed: {e}")

    # A page with a single release is that release: "Title, by Artist".
    own = _BC_PAGE_URL_RE.search(page_html)
    title = _BC_PAGE_TITLE_RE.search(page_html)
    if not grid and not blob and own and title:
        _, by, name = html_mod.unescape(title.group(1)).rpartition(', by ')
        if by and name.strip():
            credits[_album_path(own.group(1))] = name.strip()
    return owner, credits


class SiteBusy(Exception):
    """Bandcamp refuses requests from this address for a while (HTTP 429)."""

    def __init__(self):
        super().__init__("Bandcamp is refusing requests for now. "
                         "Wait a few minutes, then try again.")


_BUSY_SECONDS = 5 * 60
_busy_until = 0.0   # time.monotonic(); asking again sooner makes it last longer


def note_refusal():
    """Bandcamp answered 429 somewhere, so nothing here asks it for a while."""
    global _busy_until
    _busy_until = time.monotonic() + _BUSY_SECONDS


def busy_left() -> float:
    """Seconds until Bandcamp may be asked again, 0 when it may be now."""
    return max(0.0, _busy_until - time.monotonic())


def busy_seconds() -> float:
    """How long to leave Bandcamp alone after it refused."""
    return max(_BUSY_SECONDS, _busy_until - time.monotonic()) + 5


def release_job(url: str, title: str, artist: str, platform: str,
                options: dict, batch_id: str) -> dict:
    """One release of an artist, as the queue takes it."""
    return {
        **options,
        'url': url,
        # A single uploaded cover can't stand in for a whole discography —
        # each album keeps its own artwork.
        'cover_id': None,
        'source': 'discography',
        'batch_id': batch_id,
        # Held from auto-cleanup until the combined zip is fetched, so the
        # first albums don't expire while the last ones are still running.
        'keep_file': True,
        'metadata': {
            'is_playlist': True,
            'platform': platform,
            'title': title,
            'album': title,
            'artist': artist,
            'track_count': 0,
            'url': url,
            # Tells the queue to extract the real tracklist before starting.
            'needs_resolve': True,
        },
    }


async def _fetch_page(page_url: str) -> str:
    """GET a page's HTML, or '' on any failure but a refusal."""
    import urllib.error
    import urllib.request
    if busy_left():
        raise SiteBusy()

    def _fetch():
        try:
            req = urllib.request.Request(
                page_url, headers={'User-Agent': 'Mozilla/5.0 (Median)'}
            )
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise SiteBusy()
            app_logger.debug(f"Bandcamp page fetch failed for {page_url}: {exc}")
            return ''
        except Exception as exc:
            app_logger.debug(f"Bandcamp page fetch failed for {page_url}: {exc}")
            return ''

    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(None, _fetch)
    except SiteBusy:
        note_refusal()
        raise


def _bandcamp_entries_from_html(page_url: str, page_html: str) -> list:
    """Album entries scraped straight from a /music page.

    yt-dlp's Bandcamp user extractor only understands the music-grid layout;
    on the classic "indexpage" layout it returns no entries at all, so the
    discography came back empty for those artists.
    """
    try:
        titles = _bandcamp_titles(page_html)
    except Exception:
        titles = {}
    host = urlparse(page_url).netloc.lower()
    entries, seen = [], set()
    for href in _BC_ALBUM_HREF_RE.findall(page_html):
        url = urljoin(page_url, href)
        # Label/recommendation blocks link other artists' albums.
        if urlparse(url).netloc.lower() != host:
            continue
        path = _album_path(url)
        if path in seen:
            continue
        seen.add(path)
        entries.append({'url': url, 'title': titles.get(path, '')})
    return entries


_BC_SONG_PAGE_RE = re.compile(r'<meta property="og:type"\s+content="song"')
_BC_PAGE_URL_RE = re.compile(r'<meta property="og:url"\s+content="([^"]+)"')
_BC_PAGE_TITLE_RE = re.compile(r'<meta property="og:title"\s+content="([^"]+)"')


def _bandcamp_singles(page_url: str, page_html: str, entries: list) -> list:
    """Entries for the songs a band released on their own.

    A band with one release has no list: its page is that release. yt-dlp then
    reports the songs of that album, so a song only counts when the page lists
    it as a release.
    """
    songs = [e for e in entries if _is_single_entry(e, 'bandcamp')]
    if not page_html:
        # Beside an album it was a list.
        return songs if any(_is_album_entry(e, 'bandcamp') for e in entries) else []

    listed = _bandcamp_titles(page_html)
    found = [e for e in songs if _album_path(e['url']) in listed]
    if not found:   # the classic layout, which yt-dlp can't read
        found = [{'url': urljoin(page_url, path), 'title': title}
                 for path, title in listed.items() if path.startswith('/track/')]
    if not found and not listed and _BC_SONG_PAGE_RE.search(page_html):
        own = _BC_PAGE_URL_RE.search(page_html)
        # Its address may be on the band's own domain, which validate_url refuses.
        found = [{'url': urljoin(page_url, urlparse(own.group(1)).path)}] if own else []
    return found


_SOUNDCLOUD_SONGS = 500


async def _soundcloud_singles(user_page: str, albums: list) -> list:
    """Entries for the songs of an account that are on none of these albums."""
    songs = await _flat_entries(f'{user_page}/tracks', _SOUNDCLOUD_SONGS)
    if not songs:
        return []
    slots = asyncio.Semaphore(4)

    async def songs_of(album: dict) -> list:
        async with slots:
            return await _flat_entries(album['url'], _SOUNDCLOUD_SONGS)

    on_albums = {str(song.get('id'))
                 for found in await asyncio.gather(*map(songs_of, albums))
                 for song in found if song}
    return [s for s in songs if s and str(s.get('id')) not in on_albums]


async def _enrich_bandcamp_titles(page_url: str, albums: list, page_html: str = '') -> None:
    """Replace guessed slug titles with the real ones. Best-effort: on any
    failure the albums keep their slug titles and stay downloadable."""
    if not any(a['title_is_guess'] for a in albums):
        return

    page_html = page_html or await _fetch_page(page_url)
    if not page_html:
        return

    # Scraping is inherently brittle — a layout change must never take down
    # the whole lookup, only the nicer titles.
    try:
        titles = _bandcamp_titles(page_html)
    except Exception as e:
        app_logger.warning(f"Bandcamp title scrape failed (non-fatal): {e}")
        return

    for album in albums:
        if not album['title_is_guess']:
            continue
        real = titles.get(_album_path(album['url']))
        if real:
            album['title'] = real
            album['title_is_guess'] = False


async def _spotify_discography(url: str, metadata: dict) -> dict:
    """Releases of the artist behind a Spotify link, courtesy of MusicBrainz.

    Spotify won't serve a back catalogue without a paid API key — /embed/artist
    returns ten top tracks and the artist page is an empty JS shell — so only
    the artist's *name* comes from Spotify. MusicBrainz supplies the releases,
    and each album's tracklist is read from there too at download time.
    """
    from backend import spotify

    loop = asyncio.get_running_loop()
    artist = (metadata.get('artist') or '').strip()

    parsed = spotify.parse_spotify_url(url)
    if parsed and parsed[0] == 'artist':
        try:
            artist = await loop.run_in_executor(None, spotify.artist_name, parsed[1])
        except Exception as e:
            app_logger.warning(f"Spotify artist lookup failed for {url}: {e}")

    result = {'platform': 'spotify', 'artist': artist, 'source_page': '', 'albums': []}
    if not artist:
        result['note'] = "Median couldn't work out which artist this link belongs to."
        return result

    cache_key = f'{_CACHE_PREFIX}spotify::{artist.lower()}'
    cached = metadata_cache.get(cache_key)
    if cached:
        return cached

    try:
        problems = []
        albums = await loop.run_in_executor(
            None, spotify.artist_discography, artist, problems)
    except Exception as e:
        app_logger.warning(f"MusicBrainz discography failed for {artist!r}: {e}")
        result['note'] = "Couldn't reach MusicBrainz to list this artist's albums."
        return result

    _list_releases(result, [a for a in albums if not a.get('single')],
                   [a for a in albums if a.get('single')])
    result['source_page'] = 'https://musicbrainz.org'
    if not albums:
        result['note'] = (
            f"MusicBrainz doesn't list anything by {artist}."
        )
    else:
        result['note'] = (
            "List from MusicBrainz — Spotify doesn't publish an artist's "
            "releases without a paid key. Audio comes from YouTube."
        )

    if problems:
        app_logger.warning(f"MusicBrainz list for {artist!r} is incomplete: {problems}")
    else:
        metadata_cache.set(cache_key, result, ttl=_CACHE_TTL)
    return result


async def resolve_discography(
    url: str,
    metadata: Optional[dict] = None,
    force_refresh: bool = False,
) -> dict:
    """Every album by the artist behind `url`, then the songs released alone.

    Returns {'platform', 'artist', 'source_page', 'albums': [...], 'truncated'}.
    On Bandcamp a release by someone else than the page's owner names them in
    'by' (see split_releases), and 'unsure' says that this couldn't be read.
    An empty list is a normal outcome (artist with one release, a platform whose
    listing page is private) — not an error.
    """
    metadata = metadata or {}
    platform = detect_platform(url) or ''
    artist = (metadata.get('artist') or '').strip()

    if platform == 'spotify':
        return await _spotify_discography(url, metadata)

    pages = artist_pages(url, metadata)
    if not pages:
        return {
            'platform': platform,
            'artist': artist,
            'source_page': '',
            'albums': [],
            'note': "Median can't find an artist page for this URL.",
        }

    cache_key = f'{_CACHE_PREFIX}{pages[0]}'
    if not force_refresh:
        cached = metadata_cache.get(cache_key)
        if cached:
            app_logger.debug(f"Discography cache hit: {pages[0]}")
            return cached

    result = {
        'platform': platform,
        'artist': artist,
        'source_page': '',
        'albums': [],
    }

    for page in pages:
        # First, since only this read says when Bandcamp refuses.
        page_html = await _fetch_page(page) if platform == 'bandcamp' else ''
        room = _BANDCAMP_PAGE_LIMIT if platform == 'bandcamp' else 0
        entries = await _flat_entries(page, room)
        albums = _entries_to_albums(entries, platform, limit=room)
        singles = []
        if platform == 'bandcamp':
            if not albums and page_html:
                albums = _entries_to_albums(
                    _bandcamp_entries_from_html(page, page_html), platform, limit=room
                )
            try:
                singles = _entries_to_albums(
                    _bandcamp_singles(page, page_html, entries), platform,
                    _is_single_entry, room)
            except Exception as e:
                app_logger.warning(f"Bandcamp singles not read (non-fatal): {e}")
            if page_html:
                await _enrich_bandcamp_titles(page, albums + singles, page_html)
                result['owner'], credits = _bandcamp_credits(page_html)
                for release in albums + singles:
                    by = credits.get(_album_path(release['url']))
                    if by:
                        release['by'] = by
                if not (result['owner'] or credits or _bandcamp_titles(page_html)
                        or _BC_PAGE_URL_RE.search(page_html)):
                    result['unsure'] = True   # not an artist's page, such as a check for robots
            else:
                result['unsure'] = True
        elif platform == 'soundcloud' and (albums or page == pages[-1]):
            singles = _entries_to_singles(
                await _soundcloud_singles(page.rsplit('/', 1)[0], albums), platform)
        if albums or singles:
            result['source_page'] = page
            _list_releases(result, albums, singles, platform != 'bandcamp'
                           and len(entries) > settings.MAX_DISCOGRAPHY_ALBUMS)
            break

    if not result['albums']:
        # Not cached: an empty listing is as likely a transient fetch failure
        # as a one-album artist, and caching it hid the discography for hours.
        result['note'] = "Nothing else was found on this artist's page."
        return result

    if not result.get('unsure'):
        metadata_cache.set(cache_key, result, ttl=_CACHE_TTL)
    return result
