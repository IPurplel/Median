"""Followed artists: look for new albums now and then, and say so.

Bandcamp only for now. A new album is announced, and downloaded by itself only
for artists where that was switched on, with the choices saved at that moment.
"""
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend.config import settings
from backend.db_models import get_db
from backend.discography import _clean_url, _fetch_page, artist_pages, resolve_discography, split_releases
from backend.logger import app_logger

FOLLOWABLE = ('bandcamp',)
_PAUSE_BETWEEN = 5   # seconds between artists, to stay a polite visitor
_checking = asyncio.Lock()


class PageUnreachable(Exception):
    """The artist's page gave nothing, so it says nothing about new albums."""


def _now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


async def _releases(url: str, artist: str) -> tuple:
    """(albums on the artist's page, artist name)."""
    found = await resolve_discography(url, {'artist': artist}, force_refresh=True)
    if found.get('unsure'):
        raise PageUnreachable("Could not read this artist's page. Try again later.")
    # Following a label isn't following everyone it releases.
    albums = [a for a in split_releases(found, artist)[0] if not a.get('single')]
    # A band with a single release has no list, which looks the same as a page
    # that failed to load. Taking one for the other would later announce every
    # old album as new.
    if not albums and not await _fetch_page(artist_pages(url)[0]):
        raise PageUnreachable("Could not read this artist's page. Try again later.")
    return albums, found.get('artist') or artist


def _row(follow_id: str):
    db = get_db()
    try:
        return db.execute("SELECT * FROM follows WHERE id = ?", (follow_id,)).fetchone()
    finally:
        db.close()


def _save(follow_id: str, **fields):
    db = get_db()
    try:
        db.execute(
            f"UPDATE follows SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
            (*fields.values(), follow_id))
        db.commit()
    finally:
        db.close()


def public(row) -> dict:
    """What the page is shown for one artist."""
    options = json.loads(row['options'] or '{}')
    return {
        'id': row['id'], 'platform': row['platform'], 'artist': row['artist'],
        'page_url': row['page_url'], 'auto_download': bool(row['auto_download']),
        'download_type': options.get('download_type', ''), 'format': options.get('format', ''),
        'new': json.loads(row['fresh'] or '[]'),
        'checked_at': row['checked_at'], 'error': row['error'] or '',
    }


def list_follows() -> list:
    db = get_db()
    try:
        return [public(r) for r in db.execute(
            "SELECT * FROM follows ORDER BY artist COLLATE NOCASE").fetchall()]
    finally:
        db.close()


async def follow(url: str, platform: str, artist: str) -> dict:
    """Start following. Albums already out don't count as new."""
    page = artist_pages(url)[0]
    db = get_db()
    try:
        row = db.execute("SELECT * FROM follows WHERE page_url = ?", (page,)).fetchone()
    finally:
        db.close()
    if row:
        return public(row)

    albums, name = await _releases(url, artist)
    follow_id = str(uuid.uuid4())
    db = get_db()
    try:
        db.execute(
            "INSERT OR IGNORE INTO follows (id, platform, artist, page_url, known, checked_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (follow_id, platform, name or page, page,
             json.dumps([a['url'] for a in albums] or [_clean_url(url)]), _now()))
        db.commit()
        row = db.execute("SELECT * FROM follows WHERE page_url = ?", (page,)).fetchone()
    finally:
        db.close()
    app_logger.info(f"Following {name or page}")
    return public(row)


def unfollow(follow_id: str) -> bool:
    db = get_db()
    try:
        gone = db.execute("DELETE FROM follows WHERE id = ?", (follow_id,)).rowcount
        db.commit()
        return bool(gone)
    finally:
        db.close()


def set_auto(follow_id: str, on: bool, options: Optional[dict]) -> Optional[dict]:
    if not _row(follow_id):
        return None
    fields = {'auto_download': int(on)}
    if options:
        fields['options'] = json.dumps(options)
    _save(follow_id, **fields)
    return public(_row(follow_id))


def dismiss(follow_id: str, url: str = '') -> Optional[dict]:
    """Take one new album off the list, or all of them."""
    row = _row(follow_id)
    if not row:
        return None
    left = [a for a in json.loads(row['fresh'] or '[]') if url and a['url'] != url]
    _save(follow_id, fresh=json.dumps(left))
    return public(_row(follow_id))


async def _download(row, album: dict) -> str:
    from backend.queue_manager import enqueue_download
    return await enqueue_download({
        **json.loads(row['options'] or '{}'),
        'url': album['url'],
        'source': 'follow',
        # Nobody may be there to save it in time, so cleanup leaves it.
        'keep_file': True,
        'metadata': {
            'is_playlist': True, 'platform': row['platform'], 'title': album['title'],
            'album': album['title'], 'artist': row['artist'], 'track_count': 0,
            'url': album['url'], 'needs_resolve': True,
        },
    })


async def check(follow_id: str) -> Optional[dict]:
    """Look at one artist's page now."""
    async with _checking:
        row = _row(follow_id)
        if not row:
            return None
        try:
            albums, _ = await _releases(row['page_url'], row['artist'])
        except Exception as e:
            app_logger.warning(f"Follow check failed for {row['artist']}: {e}")
            _save(follow_id, checked_at=_now(), error=str(e))
            return public(_row(follow_id))

        # Read again: it may have been changed or removed during the lookup.
        row = _row(follow_id)
        if not row:
            return None
        known = json.loads(row['known'] or '[]')
        fresh = json.loads(row['fresh'] or '[]')
        added = [a for a in albums if a['url'] not in known]
        for album in added:
            item = {'url': album['url'], 'title': album['title'], 'found_at': _now()}
            if row['auto_download'] and row['options']:
                try:
                    item['download_id'] = await _download(row, album)
                except Exception as e:
                    app_logger.error(f"Could not queue {album['url']}: {e}")
            fresh.append(item)
        _save(follow_id, known=json.dumps(known + [a['url'] for a in added]),
              fresh=json.dumps(fresh), checked_at=_now(), error='')
        if added:
            app_logger.info(f"{len(added)} new album(s) by {row['artist']}")
        return public(_row(follow_id))


async def check_due():
    """Check every artist not looked at for FOLLOW_CHECK_HOURS."""
    due = (datetime.now(timezone.utc) - timedelta(hours=settings.FOLLOW_CHECK_HOURS)
           ).strftime('%Y-%m-%d %H:%M:%S')
    db = get_db()
    try:
        ids = [r['id'] for r in db.execute(
            "SELECT id FROM follows WHERE checked_at IS NULL OR checked_at <= ?", (due,))]
    finally:
        db.close()
    for n, follow_id in enumerate(ids):
        if n:
            await asyncio.sleep(_PAUSE_BETWEEN)
        await check(follow_id)
