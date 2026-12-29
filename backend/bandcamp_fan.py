"""The artists a Bandcamp account follows, from its public page.

No login is needed: the account's page names its id, and the request the page
itself makes when it is scrolled gives the whole list. That list has no genres,
so those are looked up one artist at a time, when they are asked for.

Bandcamp answers too many requests by blocking the whole network they came
from. Everything here asks one thing at a time and keeps what it learned.
"""
import asyncio
import html
import json
import re
import time
import urllib.error
import urllib.request
from typing import Callable, Optional
from urllib.parse import urlparse

from backend.db_models import get_db
from backend.logger import app_logger
from backend.utils.cache_manager import metadata_cache

_CACHE_PREFIX = 'bandcamp-following::'
_CACHE_TTL = 6 * 3600
_GENRE_PREFIX = 'bandcamp-genre::'
_GENRE_TTL = 90 * 86400
_NO_GENRE_TTL = 14 * 86400

_FOLLOWING_API = 'https://bandcamp.com/api/fancollection/1/following_bands'
_SEARCH_API = 'https://bandcamp.com/api/bcsearch_public_api/1/autocomplete_elastic'
_PAGE_SIZE = 1000
_MAX_PAGES = 10
MAX_GENRES = 12
_PAUSE_BETWEEN = 1            # seconds between two requests
_PAUSE_AFTER_429 = 15 * 60    # without genre lookups

_NAME_RE = re.compile(r'[A-Za-z0-9_-][A-Za-z0-9_.-]{0,99}')
_SUBDOMAIN_RE = re.compile(r'[a-z0-9_-]{1,63}', re.IGNORECASE)
_PAGEDATA_RE = re.compile(r'id="pagedata"[^>]*?\sdata-blob="([^"]*)"')
# Bandcamp's own pages, which sit where an account's page would.
_NOT_ACCOUNTS = frozenset((
    'about', 'api', 'artists', 'contact', 'discover', 'fans', 'feed', 'help',
    'labels', 'login', 'search', 'settings', 'signup', 'tag', 'tags', 'terms_of_use',
))
_CHANGED = "Bandcamp's page couldn't be read. It may have changed, or be busy. Try again later."

_asking = asyncio.Lock()
_last_genre = 0.0      # time.monotonic() after the last genre lookup
_paused_until = 0.0


class FanError(Exception):
    """What went wrong, with the HTTP status that says it."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def parse_fan(text: str) -> str:
    """The account name in what was typed: a name, @name or a profile link."""
    name = (text or '').strip().removeprefix('@')
    if '/' in name or '.' in name:
        try:
            link = urlparse(name if '://' in name else f'https://{name}')
            host = (link.hostname or '').lower()
        except ValueError:
            raise FanError(400, "That doesn't look like a Bandcamp username.")
        if host.endswith('.bandcamp.com') and host != 'www.bandcamp.com':
            raise FanError(400, "That is an artist's link. Paste it in the link box, "
                                "or type your own Bandcamp username here.")
        if host not in ('bandcamp.com', 'www.bandcamp.com'):
            raise FanError(400, "That isn't a Bandcamp profile. Its link looks like "
                                "bandcamp.com/username.")
        name = link.path.strip('/').split('/')[0].removeprefix('@')
    if not _NAME_RE.fullmatch(name):
        raise FanError(400, "Type a Bandcamp username, or a link like bandcamp.com/username.")
    return name


async def _fetch(url: str, payload: Optional[dict] = None) -> str:
    """GET a page, or POST `payload` as JSON. Raises FanError on any failure."""

    def _read():
        headers = {'User-Agent': 'Mozilla/5.0 (Median)'}
        body = None
        if payload is not None:
            headers['Content-Type'] = 'application/json'
            body = json.dumps(payload).encode()
        try:
            req = urllib.request.Request(url, data=body, headers=headers)
            with urllib.request.urlopen(req, timeout=20) as resp:
                return resp.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as exc:
            if exc.code == 429:
                raise FanError(429, "Bandcamp is refusing requests for now. "
                                    "Wait a few minutes, then try again.")
            if exc.code == 404 and payload is None:
                raise FanError(404, "Bandcamp has no account with this name.")
            app_logger.warning(f"Bandcamp account lookup: HTTP {exc.code}")
            raise FanError(502, _CHANGED)
        except Exception as exc:
            app_logger.warning(f"Bandcamp account lookup: {type(exc).__name__}")
            raise FanError(502, "Couldn't reach Bandcamp. Try again later.")

    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(None, _read)
    except FanError as exc:
        if exc.status == 429:
            global _paused_until
            _paused_until = time.monotonic() + _PAUSE_AFTER_429
        raise


# ── The list ──────────────────────────────────────────────────────────────────

def _fan_data(page_html: str) -> dict:
    """The account described on its page."""
    blob = _PAGEDATA_RE.search(page_html)
    try:
        fan = json.loads(html.unescape(blob.group(1))).get('fan_data')
    except (AttributeError, ValueError):
        raise FanError(502, _CHANGED)
    if not isinstance(fan, dict) or not fan.get('fan_id'):
        raise FanError(404, "Bandcamp has no account with this name.")
    return fan


def _artist(item: dict) -> Optional[dict]:
    """One followed artist, or None without a usable address."""
    subdomain = (item.get('url_hints') or {}).get('subdomain')
    if not isinstance(subdomain, str) or not _SUBDOMAIN_RE.fullmatch(subdomain):
        return None
    image_id = item.get('image_id')
    return {
        'id': int(item['band_id']),
        'name': str(item.get('name') or '').strip() or subdomain,
        'url': f'https://{subdomain.lower()}.bandcamp.com/music',
        'location': str(item.get('location') or '').strip(),
        'image': (f'https://f4.bcbits.com/img/{image_id:010d}_7.jpg'
                  if isinstance(image_id, int) and image_id > 0 else ''),
    }


async def _followed(fan_id: int) -> tuple:
    """(everything on the list, whether some was left out), newest first."""
    items, token = [], f'{int(time.time())}:0'
    for page in range(_MAX_PAGES):
        if page:
            await asyncio.sleep(_PAUSE_BETWEEN)
        text = await _fetch(_FOLLOWING_API, {
            'fan_id': fan_id, 'older_than_token': token, 'count': _PAGE_SIZE})
        try:
            data = json.loads(text)
            items += data['followeers']   # their spelling
        except (KeyError, TypeError, ValueError):
            raise FanError(502, _CHANGED)
        if not data.get('more_available'):
            return items, False
        if data.get('last_token') in (None, '', token):
            break
        token = data['last_token']
    return items, True


def _list_key(name: str) -> str:
    return f'{_CACHE_PREFIX}{name.lower()}'


def _with_genres(result: dict) -> dict:
    known = _known_genres()
    return {**result, 'artists': [{**a, 'genre': known.get(a['id'])} for a in result['artists']]}


async def following(user: str, refresh: bool = False) -> dict:
    """{'user', 'total', 'truncated', 'artists'} for an account name or link."""
    name = parse_fan(user)
    if name.lower() in _NOT_ACCOUNTS:
        raise FanError(404, "Bandcamp has no account with this name.")

    cached = None if refresh else metadata_cache.get(_list_key(name))
    if cached:
        return _with_genres(cached)

    async with _asking:
        # Someone may have fetched it while this waited.
        cached = None if refresh else metadata_cache.get(_list_key(name))
        if cached:
            return _with_genres(cached)
        fan = _fan_data(await _fetch(f'https://bandcamp.com/{name}'))
        items, truncated = await _followed(fan['fan_id'])

    try:
        artists = [a for a in map(_artist, items) if a]
    except (AttributeError, KeyError, TypeError, ValueError):
        raise FanError(502, _CHANGED)
    total = fan.get('following_bands_count')
    result = {
        'user': name,
        'total': total if isinstance(total, int) else len(artists),
        'truncated': truncated,
        'artists': artists,
    }
    metadata_cache.set(_list_key(name), result, ttl=_CACHE_TTL)
    return _with_genres(result)


# ── Genres ────────────────────────────────────────────────────────────────────

def _known_genres() -> dict:
    """{band id: genre} for every artist looked up before. '' means none."""
    db = get_db()
    try:
        rows = db.execute(
            "SELECT url, data FROM metadata_cache WHERE url LIKE ? "
            "AND (julianday('now') - julianday(cached_at)) * 86400 < ttl",
            (f'{_GENRE_PREFIX}%',)).fetchall()
    finally:
        db.close()
    return {int(r['url'][len(_GENRE_PREFIX):]): json.loads(r['data'])['genre'] for r in rows}


def _genre_in(text: str, band_id: int) -> str:
    """The genre of this artist in a search answer. Names are shared, ids aren't."""
    try:
        for found in json.loads(text)['auto']['results']:
            if found.get('type') == 'b' and found.get('id') == band_id:
                genre = found.get('genre_name') or (found.get('tag_names') or [''])[0]
                return str(genre or '').strip()
    except (AttributeError, KeyError, TypeError, ValueError):
        raise FanError(502, _CHANGED)
    return ''


async def _look_up_genre(band_id: int, name: str) -> str:
    """Ask Bandcamp, and remember the answer. Call with _asking held."""
    global _last_genre
    await asyncio.sleep(max(0, _last_genre + _PAUSE_BETWEEN - time.monotonic()))
    try:
        text = await _fetch(_SEARCH_API, {
            'search_text': name, 'search_filter': 'b', 'full_page': False, 'fan_id': None})
    finally:
        _last_genre = time.monotonic()
    genre = _genre_in(text, band_id)
    metadata_cache.set(f'{_GENRE_PREFIX}{band_id}', {'genre': genre},
                       ttl=_GENRE_TTL if genre else _NO_GENRE_TTL)
    return genre


async def genres(user: str, ids: list, gone: Callable[[], bool]) -> dict:
    """{'genres': {id: genre}, 'paused'} for artists on this account's list.

    What couldn't be looked up now is left out. `gone` says whether whoever
    asked has left, and nothing more is looked up for them then.
    """
    if len(ids) > MAX_GENRES:
        raise FanError(400, f"Ask for at most {MAX_GENRES} artists at a time.")
    listed = metadata_cache.get(_list_key(parse_fan(user)))
    if not listed:
        raise FanError(409, "Open the list of artists again first.")
    names = {a['id']: a['name'] for a in listed['artists']}
    wanted = [i for i in dict.fromkeys(ids) if i in names]

    known = _known_genres()
    result = {str(i): known[i] for i in wanted if i in known}
    failed = 0
    for band_id in wanted:
        if band_id in known:
            continue
        async with _asking:
            if gone():
                break
            stored = metadata_cache.get(f'{_GENRE_PREFIX}{band_id}')
            if stored:   # by another request while this one waited
                result[str(band_id)] = stored['genre']
                continue
            if time.monotonic() < _paused_until:
                return {'genres': result, 'paused': True}
            try:
                result[str(band_id)] = await _look_up_genre(band_id, names[band_id])
            except FanError as exc:
                if exc.status == 429:
                    return {'genres': result, 'paused': True}
                failed += 1
                if failed > 1:   # not about this artist
                    break
    return {'genres': result, 'paused': False}
