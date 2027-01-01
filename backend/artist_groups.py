"""Several Bandcamp artists chosen at once: one artist after another.

Any number can wait here. Their pages are read first, slowly, and nothing is
downloaded until the person has seen how much there is and confirmed it. Then the
next artist starts once the queue has room, which lets other downloads in between
and leaves time to see that the disk is filling up. It all lives in the database,
so it carries on after a restart and needs no page open.

What a label's page lists by others is left out, and so is what Median downloaded
before, unless the person asks for it.

Every artist's releases are one batch, like "Download everything by this
artist", but one zip holds all the artists that are ready, a folder for each. It
can be saved during a run too: the next one then has only what came after.
"""
import asyncio
import json
import os
import uuid
from collections import Counter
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

# checking → review → waiting → downloading → done, or failed when nothing could
# be read. An artist in review waits for the person to confirm it. A paused one
# waits for them to press Continue: one that already has a batch was cut off by a
# full disk, and one that was never read goes back to checking.
_OPEN = "('checking', 'review', 'waiting', 'paused', 'downloading')"

_DISK_FULL = 'The disk is almost full.'
_DISK_NOTE = (f'{_DISK_FULL} Save the zip: a few minutes later its files are removed here and '
              'Median goes on by itself. Or delete other downloads and press Continue.')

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
                "VALUES (?, ?, ?, ?, 'checking', ?)",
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
    """Stop everything: the artists still waiting and what is downloading. The
    releases that are finished stay, and can be saved."""
    running = unsettled()
    # Closed first, so that nothing is tried again.
    _change("UPDATE artist_queue SET state = 'done', updated_at = ?, "
            "note = CASE WHEN state = 'paused' THEN NULL ELSE 'Stopped before it was finished.' END "
            "WHERE state IN ('paused', 'downloading') AND batch_id IS NOT NULL", _now())
    for batch_id in running:
        _cancel_jobs(batch_id)
    return _change("DELETE FROM artist_queue "
                   "WHERE state IN ('checking', 'review', 'waiting', 'paused')")


def _cancel_jobs(batch_id: str):
    from backend.queue_manager import cancel_download
    for job in _query("SELECT id FROM downloads WHERE batch_id = ? "
                      "AND status IN ('pending', 'queued', 'downloading')", batch_id):
        cancel_download(job['id'])


async def _queue_all(row, queue_one, items):
    """Queue these one by one, unless the person stops the run meanwhile."""
    for item in items:
        if not _query("SELECT 1 FROM artist_queue WHERE id = ? AND state = 'downloading'", row['id']):
            return
        await queue_one(item)


def go_on() -> int:
    from backend import queue_manager
    queue_manager.full_at = 0   # the person may have made room in another way
    changed = _change("UPDATE artist_queue SET state = CASE WHEN batch_id IS NOT NULL THEN 'downloading' "
                      "WHEN found IS NULL THEN 'checking' ELSE 'waiting' END, "
                      "note = NULL, refusals = 0, updated_at = ? WHERE state = 'paused'", _now())
    wake()
    return changed


def _downloaded() -> set:
    """The releases Median has downloaded, also when the files were removed since.

    One started from its own link may have had songs left out, so it only counts
    when it is a single song.
    """
    return {discography._clean_url(r['url']) for r in _query(
        "SELECT url FROM downloads WHERE status IN ('completed', 'cleaned') "
        "AND (source IN ('discography', 'follow') OR url LIKE '%/track/%')")}


def review() -> list:
    """What was found for each artist that waits to be confirmed."""
    had = _downloaded()

    def old(releases):
        return sum(r['url'] in had for r in releases)
    artists = []
    for row in _query("SELECT * FROM artist_queue WHERE state = 'review' ORDER BY id"):
        found = json.loads(row['found'])
        artists.append({
            'id': row['id'], 'name': row['name'], 'url': row['url'], 'note': row['note'] or '',
            'releases': len(found['own']), 'had': old(found['own']),
            'others': [{'title': r['title'], 'by': r['by']} for r in found['others']],
            'others_had': old(found['others']), 'others_total': found['others_total'],
        })
    return artists


def confirm(leave_out: list, with_others: list, again: bool) -> int:
    """Download what was shown. Returns how many releases that is.

    `leave_out` and `with_others` are ids of artists: not to be downloaded at all,
    and with what their page lists by others as well."""
    # Chosen on two pages, a release is still downloaded once.
    taken = set() if again else _downloaded()
    count = 0
    for row in _query("SELECT id, found FROM artist_queue WHERE state = 'review' ORDER BY id"):
        found = json.loads(row['found'])
        wanted = [] if row['id'] in leave_out else (
            found['own'] + (found['others'] if row['id'] in with_others else []))
        wanted = [r for r in wanted if r['url'] not in taken]
        if wanted:
            _set(row['id'], state='waiting', found=json.dumps(wanted), releases=len(wanted))
            taken |= {r['url'] for r in wanted}
            count += len(wanted)
        else:
            _change("DELETE FROM artist_queue WHERE id = ?", row['id'])
    if count:
        app_logger.info(f"{count} release(s) confirmed")
        wake()
    return count


def room_made():
    """Files were removed: go on, if the disk was what stopped the run."""
    from backend.queue_manager import disk_is_low
    if (_query("SELECT 1 FROM artist_queue WHERE state = 'paused' AND note LIKE ? LIMIT 1",
               f'{_DISK_FULL}%') and not disk_is_low()):
        go_on()


def ready(columns: str = 'd.*, q.name AS artist_name') -> list:
    """The downloaded releases nobody saved yet, artist by artist. An artist
    still downloading isn't among them, and neither is a release whose files were
    moved elsewhere. One downloaded again is in the same folder, so it counts once."""
    rows = _query(f"SELECT {columns}, d.id, d.file_path, d.collected_at FROM artist_queue q "
                  "JOIN downloads d ON d.batch_id = q.batch_id "
                  "WHERE q.state != 'downloading' AND d.status = 'completed' "
                  "ORDER BY q.id, d.created_at")
    newest = {r['file_path']: r['id'] for r in rows}
    return [r for r in rows if not r['collected_at'] and (not r['file_path'] or (
        newest[r['file_path']] == r['id'] and os.path.exists(r['file_path'])))]


def failed() -> list:
    """The releases that couldn't be downloaded. Those the disk had no room for
    are left out, since they are tried again."""
    from backend.queue_manager import DISK_IS_LOW
    return _query("SELECT d.*, q.name AS artist_name, q.run_id FROM artist_queue q "
                  "JOIN downloads d ON d.batch_id = q.batch_id "
                  "WHERE q.state != 'downloading' AND d.status IN ('error', 'cancelled') "
                  "AND COALESCE(d.error_message, '') != ? ORDER BY q.id, d.created_at", DISK_IS_LOW)


def batch_ids() -> set:
    """The batches that belong to the one zip, not to a card of their own."""
    return {r['batch_id'] for r in _query(
        "SELECT batch_id FROM artist_queue WHERE batch_id IS NOT NULL")}


def status() -> dict:
    """The run going on, or the last one."""
    rows = _query("SELECT * FROM artist_queue WHERE run_id = "
                  "(SELECT run_id FROM artist_queue ORDER BY id DESC LIMIT 1) ORDER BY id")
    count = {state: sum(r['state'] == state for r in rows)
             for state in ('checking', 'review', 'waiting', 'paused', 'downloading', 'done', 'failed')}
    paused = [r for r in rows if r['state'] == 'paused']
    note = (paused[0]['note'] or '') if paused else ''
    running = [j['status'] for j in _query(
        "SELECT d.status FROM artist_queue q JOIN downloads d ON d.batch_id = q.batch_id "
        "WHERE q.state = 'downloading'")]
    saveable = ready('d.batch_id, d.file_size')
    problems = [{'artist': r['name'], 'note': r['note']}
                for r in rows if r['note'] and r['state'] != 'paused']
    lost = Counter(r['artist_name'] for r in failed() if r['status'] == 'error' and r['run_id'] == rows[0]['run_id'])
    problems += [{'artist': name, 'note': f"{n} release{'s' if n > 1 else ''} couldn't be downloaded."}
                 for name, n in lost.items()]
    active = bool(count['checking'] or count['waiting'] or count['downloading'])
    if active and not paused and _cooling:
        note = 'Bandcamp is refusing requests for now. Median waits a few minutes and goes on by itself.'
    return {
        'active': active,
        'paused': bool(paused),
        'note': note,
        'total': len(rows),
        'finished': count['done'] + count['failed'],
        'left': count['checking'] + count['review'] + count['waiting'] + count['paused'],
        'checking': count['checking'],
        # Shown when all of them are read, so it is asked once.
        'review': 0 if count['checking'] else count['review'],
        'now': [r['name'] for r in rows if r['state'] == 'downloading'],
        'releases': {'total': len(running),
                     'finished': sum(s not in ('pending', 'queued', 'downloading') for s in running)},
        'ready': {'artists': len({r['batch_id'] for r in saveable}),
                  'size': sum(r['file_size'] or 0 for r in saveable)},
        'problems': problems,
    }


# ── What the rest of Median asks for ──────────────────────────────────────────

def unsettled() -> set:
    """Batches that may still get a retry, so they aren't finished yet."""
    return {r['batch_id'] for r in _query(
        "SELECT batch_id FROM artist_queue WHERE state = 'downloading'")}


def keeps(batch_id: str) -> bool:
    """Whether cleanup should leave this artist's files: until a day after the
    whole run, whose first artists finish hours before the last. A paused run
    isn't over."""
    rows = _query("SELECT state, updated_at FROM artist_queue WHERE run_id = "
                  "(SELECT run_id FROM artist_queue WHERE batch_id = ?)", batch_id)
    if any(r['state'] in ('checking', 'waiting', 'paused', 'downloading') for r in rows):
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
    # From before pages were read first.
    _change("UPDATE artist_queue SET state = 'checking' WHERE state = 'waiting' AND found IS NULL")
    if _query("SELECT 1 FROM artist_queue WHERE state IN ('checking', 'waiting', 'downloading') LIMIT 1"):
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
            rows = _query("SELECT * FROM artist_queue "
                          "WHERE state IN ('checking', 'waiting', 'downloading') ORDER BY id")
            if not rows:
                break
            run_id = rows[0]['run_id']
            unread = next((r for r in rows if r['state'] == 'checking'), None)
            nxt = next((r for r in rows if r['state'] == 'waiting'), None)
            if nxt and len(active_downloads) < settings.MAX_CONCURRENT_DOWNLOADS:
                if disk_is_low():
                    _pause(_DISK_NOTE)
                else:
                    await _start(nxt)
            if unread:
                await _look(unread)
            await asyncio.sleep(_PAUSE_BETWEEN if unread or nxt else _TICK)
        # The day the files are kept for starts now, for all of them.
        if run_id:
            _change("UPDATE artist_queue SET updated_at = ? WHERE run_id = ?", _now(), run_id)
    except asyncio.CancelledError:
        raise
    except Exception as e:
        app_logger.error(f"The list of artists stopped: {e}", exc_info=True)
        _pause('Something went wrong. Press Continue to go on.')
        _pause('Something went wrong. Press Continue to go on.', 'checking')


def _pause(note: str, state: str = 'waiting'):
    app_logger.warning(f"List of artists paused: {note}")
    _change("UPDATE artist_queue SET state = 'paused', note = ?, updated_at = ? "
            "WHERE state = ?", note, _now(), state)


async def _cool_down():
    """Bandcamp refuses the whole network, so nothing is asked for a while."""
    global _cooling
    _cooling = True
    try:
        await asyncio.sleep(discography.busy_seconds())
    finally:
        _cooling = False


async def _look(row):
    """Read one artist's page, and keep what is on it to be confirmed."""
    try:
        found = await discography.resolve_discography(row['url'], {'artist': row['name']})
    except discography.SiteBusy:
        if row['refusals'] >= _MAX_REFUSALS:
            _pause('Bandcamp keeps refusing requests. Press Continue later.', 'checking')
        else:
            _set(row['id'], refusals=row['refusals'] + 1)
            await _cool_down()
        return
    except Exception as e:
        app_logger.warning(f"Releases of {row['name']} not read: {e}")
        found = {}
    releases = found.get('albums') or []
    # Without the page itself nothing says which releases are by others.
    if not releases or found.get('unsure'):
        _set(row['id'], state='failed', note='Nothing could be found on this page.')
        return

    def keep(release):
        return {'url': release['url'], 'title': release.get('title') or release['url'],
                'by': release.get('by') or ''}
    own, others = discography.split_releases(found, row['name'])
    cut = found.get('truncated') and not others
    _set(row['id'], state='review', releases=len(own),
         note=(f'Has more than {len(own)} releases. Only the first {len(own)} are downloaded.'
               if cut else None),
         found=json.dumps({
             'own': [keep(r) for r in own], 'others': [keep(r) for r in others],
             'others_total': 0 if cut else found.get('total', len(releases)) - len(own)}))


async def _start(row):
    """Queue what was confirmed for one artist."""
    from backend.queue_manager import enqueue_download
    releases = json.loads(row['found'])
    batch_id = str(uuid.uuid4())
    if not _set(row['id'], state='downloading', batch_id=batch_id):
        return   # taken off the list meanwhile
    options = json.loads(row['options'])
    await _queue_all(row, enqueue_download, [discography.release_job(
        release['url'], release['title'], row['name'],
        'bandcamp', options, batch_id) for release in releases])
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
            await _queue_all(row, retry_download, no_room)
            continue
        refused = [j['id'] for j in jobs if j['status'] == 'error' and j['request']
                   and 'HTTP Error 429' in (j['error_message'] or '')]
        if refused and row['refusals'] < _MAX_REFUSALS:
            _set(row['id'], refusals=row['refusals'] + 1)
            await _cool_down()
            await _queue_all(row, retry_download, refused)
            continue
        _set(row['id'], state='done')
