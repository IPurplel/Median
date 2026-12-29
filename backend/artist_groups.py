"""Several Bandcamp artists chosen at once: one artist after another.

Any number can wait here. The next artist is only looked up once the queue has
room, which keeps the visits to Bandcamp few, lets other downloads in between,
and leaves time to see that the disk is filling up. It all lives in the
database, so it carries on after a restart and needs no page open.

Every artist's releases are one batch, like "Download everything by this
artist", with a zip of its own.
"""
import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone
from typing import Optional

from backend import discography
from backend.config import settings
from backend.db_models import get_db
from backend.logger import app_logger

_TICK = 2                # seconds between looks at the queue
_PAUSE_BETWEEN = 3       # seconds between two artists' pages
_MAX_REFUSALS = 5        # waits for Bandcamp, for one artist, before giving up
_HOLD_HOURS = 24         # a long run ends when nobody is looking

# waiting → downloading → done, or failed when nothing could be queued.
# A paused artist waits for the person to press Continue; one that already has a
# batch was cut off by a full disk.
_OPEN = "('waiting', 'paused', 'downloading')"

_DISK_NOTE = ('The disk is almost full. Save the finished artists, or delete downloads '
              'you no longer need, then press Continue.')

_worker: Optional[asyncio.Task] = None
_cooling = False         # waiting for Bandcamp to accept requests again


def _now() -> str:
    return datetime.now(timezone.utc).strftime('%Y-%m-%d %H:%M:%S')


def _query(sql: str, *args) -> list:
    db = get_db()
    try:
        return db.execute(sql, args).fetchall()
    finally:
        db.close()


def _change(sql: str, *args) -> int:
    db = get_db()
    try:
        changed = db.execute(sql, args).rowcount
        db.commit()
        return changed
    finally:
        db.close()


def _set(row_id: int, **fields) -> bool:
    """False when the artist was taken off the list meanwhile."""
    fields['updated_at'] = _now()
    return bool(_change(
        f"UPDATE artist_queue SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
        *fields.values(), row_id))


# ── What the page asks for ────────────────────────────────────────────────────

def add(artists: list, options: dict) -> int:
    """Put [{'url', 'name'}] at the end of the list. Returns how many are new."""
    db = get_db()
    try:
        # Rows of old runs only served to keep their files.
        db.execute("DELETE FROM artist_queue WHERE updated_at < ? "
                   f"AND state NOT IN {_OPEN}",
                   ((datetime.now(timezone.utc) - timedelta(days=7))
                    .strftime('%Y-%m-%d %H:%M:%S'),))
        rows = db.execute(f"SELECT url, run_id FROM artist_queue WHERE state IN {_OPEN}").fetchall()
        run_id = rows[0]['run_id'] if rows else str(uuid.uuid4())
        listed = {r['url'] for r in rows}
        added = 0
        for artist in artists:
            if artist['url'] in listed:
                continue
            listed.add(artist['url'])
            db.execute(
                "INSERT INTO artist_queue (run_id, url, name, options, state, updated_at) "
                "VALUES (?, ?, ?, ?, 'waiting', ?)",
                (run_id, artist['url'], artist['name'], json.dumps(options), _now()))
            added += 1
        db.commit()
    finally:
        db.close()
    if added:
        app_logger.info(f"{added} artist(s) added to the list")
    wake()
    return added


def stop() -> int:
    """Take off the artists not started yet. The one downloading finishes."""
    _change("UPDATE artist_queue SET state = 'done', updated_at = ? "
            "WHERE state = 'paused' AND batch_id IS NOT NULL", _now())
    return _change("DELETE FROM artist_queue WHERE state IN ('waiting', 'paused')")


def go_on() -> int:
    changed = _change("UPDATE artist_queue SET state = CASE WHEN batch_id IS NULL THEN 'waiting' "
                      "ELSE 'downloading' END, note = NULL, refusals = 0, updated_at = ? WHERE state = 'paused'", _now())
    wake()
    return changed


def status() -> dict:
    """The run going on, or the last one."""
    rows = _query("SELECT * FROM artist_queue WHERE run_id = "
                  "(SELECT run_id FROM artist_queue ORDER BY id DESC LIMIT 1) ORDER BY id")
    count = {state: sum(r['state'] == state for r in rows)
             for state in ('waiting', 'paused', 'downloading', 'done', 'failed')}
    paused = [r for r in rows if r['state'] == 'paused']
    note = (paused[0]['note'] or '') if paused else ''
    if not paused and _cooling:
        note = 'Bandcamp is refusing requests for now. Median waits a few minutes and goes on by itself.'
    return {
        'active': bool(count['waiting'] or count['downloading']),
        'paused': bool(paused),
        'note': note,
        'total': len(rows),
        'finished': count['done'] + count['failed'],
        'left': count['waiting'] + count['paused'],
        'now': [r['name'] for r in rows if r['state'] == 'downloading'],
        'batches': [{'batch_id': r['batch_id'], 'artist': r['name'], 'total': r['releases'],
                     'open': r['state'] == 'downloading'}
                    for r in rows if r['batch_id']],
        'problems': [{'artist': r['name'], 'note': r['note']}
                     for r in rows if r['note'] and r['state'] != 'paused'],
    }


# ── What the rest of Median asks for ──────────────────────────────────────────

def unsettled() -> set:
    """Batches that may still get a retry, so they aren't finished yet."""
    return {r['batch_id'] for r in _query(
        "SELECT batch_id FROM artist_queue WHERE state = 'downloading'")}


def keeps(batch_id: str) -> bool:
    """Whether cleanup should leave this artist's files: until a day after the
    whole run, whose first artists finish hours before the last."""
    rows = _query("SELECT state, updated_at FROM artist_queue WHERE run_id = "
                  "(SELECT run_id FROM artist_queue WHERE batch_id = ?)", batch_id)
    if any(r['state'] in ('waiting', 'downloading') for r in rows):
        return True
    since = (datetime.now(timezone.utc) - timedelta(hours=_HOLD_HOURS)).strftime('%Y-%m-%d %H:%M:%S')
    return any(r['updated_at'] > since for r in rows)


# ── The worker ────────────────────────────────────────────────────────────────

def wake():
    """Start working through the list, unless that is happening already."""
    global _worker
    if _worker is None or _worker.done():
        _worker = asyncio.create_task(_work())


def resume():
    """After a restart: carry on with what was left."""
    if _query("SELECT 1 FROM artist_queue WHERE state IN ('waiting', 'downloading') LIMIT 1"):
        wake()


async def halt():
    if _worker and not _worker.done():
        _worker.cancel()
        await asyncio.gather(_worker, return_exceptions=True)


async def _work():
    from backend.queue_manager import active_downloads, disk_is_low
    run_id = None
    try:
        while True:
            await _settle()
            rows = _query("SELECT * FROM artist_queue WHERE state IN ('waiting', 'downloading') "
                          "ORDER BY id")
            if not rows:
                break
            run_id = rows[0]['run_id']
            nxt = next((r for r in rows if r['state'] == 'waiting'), None)
            if nxt is None or len(active_downloads) >= settings.MAX_CONCURRENT_DOWNLOADS:
                await asyncio.sleep(_TICK)
            elif disk_is_low():
                _pause(_DISK_NOTE)
            else:
                await _start(nxt)
                await asyncio.sleep(_PAUSE_BETWEEN)
        # The day the files are kept for starts now, for all of them.
        if run_id:
            _change("UPDATE artist_queue SET updated_at = ? WHERE run_id = ?", _now(), run_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        app_logger.error(f"The list of artists stopped: {e}", exc_info=True)
        _pause('Something went wrong. Press Continue to go on.')


def _pause(note: str):
    app_logger.warning(f"List of artists paused: {note}")
    _change("UPDATE artist_queue SET state = 'paused', note = ?, updated_at = ? "
            "WHERE state = 'waiting'", note, _now())


async def _cool_down():
    """Bandcamp refuses the whole network, so nothing is asked for a while."""
    global _cooling
    _cooling = True
    try:
        await asyncio.sleep(discography.busy_seconds())
    finally:
        _cooling = False


async def _start(row):
    """Queue everything by one artist."""
    from backend.queue_manager import enqueue_download
    try:
        found = await discography.resolve_discography(row['url'], {'artist': row['name']})
    except discography.SiteBusy:
        if row['refusals'] >= _MAX_REFUSALS:
            _pause('Bandcamp keeps refusing requests. Press Continue later.')
        else:
            _set(row['id'], refusals=row['refusals'] + 1)
            await _cool_down()
        return
    except Exception as e:
        app_logger.warning(f"Releases of {row['name']} not read: {e}")
        found = {}
    releases = found.get('albums') or []
    if not releases:
        _set(row['id'], state='failed', note='Nothing could be found on this page.')
        return

    batch_id = str(uuid.uuid4())
    note = (f'Has more than {len(releases)} releases. Only the first {len(releases)} are downloaded.'
            if found.get('truncated') else None)
    if not _set(row['id'], state='downloading', batch_id=batch_id,
                releases=len(releases), note=note):
        return   # taken off the list during the lookup
    options = json.loads(row['options'])
    for release in releases:
        await enqueue_download(discography.release_job(
            release['url'], release.get('title') or release['url'], row['name'],
            'bandcamp', options, batch_id))
    app_logger.info(f"{len(releases)} release(s) by {row['name']} queued [{batch_id[:8]}]")


async def _settle():
    """Close the artists whose downloads have all ended."""
    from backend.queue_manager import DISK_IS_LOW, disk_is_low, retry_download
    for row in _query("SELECT * FROM artist_queue WHERE state = 'downloading'"):
        jobs = _query("SELECT id, status, error_message, request FROM downloads "
                      "WHERE batch_id = ?", row['batch_id'])
        if any(j['status'] in ('pending', 'queued', 'downloading') for j in jobs):
            continue
        no_room = [j['id'] for j in jobs if j['status'] == 'error' and j['request']
                   and j['error_message'] == DISK_IS_LOW]
        if no_room:
            if disk_is_low():
                _set(row['id'], state='paused', note=_DISK_NOTE)
                _pause(_DISK_NOTE)
                continue
            for download_id in no_room:
                await retry_download(download_id)
            continue
        refused = [j['id'] for j in jobs if j['status'] == 'error' and j['request']
                   and 'HTTP Error 429' in (j['error_message'] or '')]
        if refused and row['refusals'] < _MAX_REFUSALS:
            _set(row['id'], refusals=row['refusals'] + 1)
            await _cool_down()
            for download_id in refused:
                await retry_download(download_id)
            continue
        _set(row['id'], state='done')
