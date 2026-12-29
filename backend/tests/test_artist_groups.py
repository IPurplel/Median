"""Several Bandcamp artists chosen at once. No network, no real downloads."""
import asyncio
import json
from collections import namedtuple

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module, artist_groups as groups, discography, queue_manager, scheduler
from backend.db_models import get_db, init_db

OPTIONS = {'download_type': 'cover_audio', 'format': 'mp4', 'bitrate': '320'}


def _artist(n):
    return {'url': f'https://band{n}.bandcamp.com/music', 'name': f'Band {n}'}


def _sql(sql, *args):
    db = get_db()
    try:
        rows = db.execute(sql, args).fetchall()
        db.commit()
        return rows
    finally:
        db.close()


class Site:
    """Two releases per artist. Downloads end when `finish` says how."""

    def __init__(self):
        self.asked, self.jobs, self.waits = [], [], 0
        self.pages = {}         # url -> answers to give first
        self.ends = {}          # title -> error messages to end with first
        self.free = 100

    async def resolve(self, url, metadata=None, **_):
        self.asked.append(url)
        answer = self.pages.get(url, [])
        answer = answer.pop(0) if answer else {'albums': [
            {'url': url.replace('/music', f'/album/{t}'), 'title': f'{metadata["artist"]} {t}'}
            for t in ('one', 'two')]}
        if isinstance(answer, Exception):
            raise answer
        return answer

    async def enqueue(self, params):
        self.jobs.append(params)
        n = f'job-{len(self.jobs)}'
        errors = self.ends.get(params['metadata']['title'], [])
        error = errors.pop(0) if errors else None
        _sql("INSERT INTO downloads (id, url, title, artist, status, error_message, batch_id, "
             "keep_file, request, completed_at) VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?, datetime('now'))",
             n, params['url'], params['metadata']['title'], params['metadata']['artist'],
             'error' if error else 'completed', error, params['batch_id'], json.dumps(params))
        return n


@pytest.fixture
def site(monkeypatch):
    init_db()
    _sql("DELETE FROM artist_queue")
    _sql("DELETE FROM downloads")
    fake = Site()
    monkeypatch.setattr(discography, 'resolve_discography', fake.resolve)
    monkeypatch.setattr(queue_manager, 'enqueue_download', fake.enqueue)
    monkeypatch.setattr(queue_manager, 'active_downloads', {})
    monkeypatch.setattr(groups, '_TICK', 0)
    monkeypatch.setattr(groups, '_PAUSE_BETWEEN', 0)
    monkeypatch.setattr(groups, '_worker', None)
    disk = namedtuple('usage', 'total used free')
    monkeypatch.setattr(queue_manager.shutil, 'disk_usage', lambda _: disk(100 << 30, 0, fake.free << 30))

    async def wait():
        fake.waits += 1
    monkeypatch.setattr(groups, '_cool_down', wait)
    app_module._rl_store.clear()
    yield fake
    _sql("DELETE FROM artist_queue")
    _sql("DELETE FROM downloads")


def _run(*artists, options=OPTIONS):
    async def go():
        added = groups.add(list(artists), options)
        await asyncio.wait_for(groups._worker, 20)
        return added
    return asyncio.run(go())


def _states():
    return [r['state'] for r in _sql("SELECT state FROM artist_queue ORDER BY id")]


def test_every_artist_gets_a_batch_in_the_order_chosen(site):
    assert _run(_artist(2), _artist(1), _artist(2)) == 2
    assert site.asked == [_artist(2)['url'], _artist(1)['url']]
    assert [j['metadata']['title'] for j in site.jobs] == [
        'Band 2 one', 'Band 2 two', 'Band 1 one', 'Band 1 two']
    assert len({j['batch_id'] for j in site.jobs}) == 2
    assert all((j['format'], j['keep_file'], j['metadata']['needs_resolve']) == ('mp4', True, True)
               for j in site.jobs)
    state = groups.status()
    assert (state['active'], state['finished'], state['total'], state['problems']) == (False, 2, 2, [])


def test_there_is_no_limit(site):
    assert _run(*[_artist(n) for n in range(600)]) == 600
    assert groups.status()['finished'] == 600


def test_the_next_artist_waits_for_room(site, monkeypatch):
    monkeypatch.setattr(groups.settings, 'MAX_CONCURRENT_DOWNLOADS', 1)

    async def go():
        queue_manager.active_downloads['mine'] = object()
        groups.add([_artist(1)], OPTIONS)
        await asyncio.sleep(0.05)
        before = list(site.asked)
        queue_manager.active_downloads.clear()
        await asyncio.wait_for(groups._worker, 20)
        return before
    assert asyncio.run(go()) == []
    assert len(site.jobs) == 2


def test_an_empty_or_broken_page_does_not_stop_the_rest(site):
    site.pages = {_artist(1)['url']: [{'albums': []}], _artist(2)['url']: [RuntimeError('x')]}
    _run(_artist(1), _artist(2), _artist(3))
    assert _states() == ['failed', 'failed', 'done']
    assert [p['artist'] for p in groups.status()['problems']] == ['Band 1', 'Band 2']


def test_a_cut_list_is_mentioned(site):
    site.pages = {_artist(1)['url']: [{'albums': [{'url': 'https://b.bandcamp.com/album/a'}],
                                       'truncated': True}]}
    _run(_artist(1))
    assert 'more than 1 releases' in groups.status()['problems'][0]['note']


def test_a_refused_page_is_asked_for_again_later(site):
    site.pages = {_artist(1)['url']: [discography.SiteBusy(), discography.SiteBusy()]}
    _run(_artist(1), _artist(2))
    assert (site.waits, _states()) == (2, ['done', 'done'])
    assert site.asked[:3] == [_artist(1)['url']] * 3


def test_endless_refusals_pause_and_continue_goes_on(site):
    site.pages = {_artist(1)['url']: [discography.SiteBusy()] * 6}
    _run(_artist(1), _artist(2))
    state = groups.status()
    assert (state['active'], state['paused'], state['left'], site.jobs) == (False, True, 2, [])
    assert 'Bandcamp' in state['note']

    async def go_on():
        groups.go_on()
        await asyncio.wait_for(groups._worker, 20)
    asyncio.run(go_on())
    assert _states() == ['done', 'done']


def test_a_refused_album_is_downloaded_again(site):
    site.ends = {'Band 1 two': ['ERROR: HTTP Error 429: Too Many Requests'],
                 'Band 1 one': ['ERROR: This album is private']}
    _run(_artist(1))
    assert site.waits == 1
    assert [j['metadata']['title'] for j in site.jobs] == ['Band 1 one', 'Band 1 two', 'Band 1 two']
    assert len({j['batch_id'] for j in site.jobs}) == 1
    assert _states() == ['done']


def test_a_full_disk_pauses(site):
    site.free = 4
    _run(_artist(1))
    assert site.asked == [] and 'disk' in groups.status()['note']


def test_a_disk_that_fills_up_during_an_artist(site, monkeypatch):
    enqueue = site.enqueue

    async def filling(params):
        if params['metadata']['title'] == 'Band 1 two' and site.free > 4 and not site.waits:
            site.free, site.waits = 4, 1
        site.ends = {params['metadata']['title']: [queue_manager.DISK_IS_LOW]} if site.free < 5 else {}
        return await enqueue(params)
    monkeypatch.setattr(queue_manager, 'enqueue_download', filling)
    _run(_artist(1), _artist(2))
    state = groups.status()
    assert (_states(), state['paused'], state['active']) == (['paused', 'paused'], True, False)
    assert 'disk' in state['note'] and not groups.unsettled()   # what is there can be saved

    site.free = 50

    async def go_on():
        groups.go_on()
        await asyncio.wait_for(groups._worker, 20)
    asyncio.run(go_on())
    assert _states() == ['done', 'done']
    assert [j['metadata']['title'] for j in site.jobs] == [
        'Band 1 one', 'Band 1 two', 'Band 1 two', 'Band 2 one', 'Band 2 two']
    assert len({j['batch_id'] for j in site.jobs}) == 2


def test_cancelling_after_a_full_disk_keeps_what_was_downloaded(site):
    _run(_artist(1))
    _sql("UPDATE artist_queue SET state = 'paused'")
    groups.stop()
    assert _states() == ['done']


@pytest.mark.parametrize('source', ['discography', 'manual'])
def test_a_release_does_not_start_on_a_full_disk(monkeypatch, source):
    init_db()
    monkeypatch.setattr(queue_manager, 'disk_is_low', lambda: True)

    async def started(*args, **kwargs):
        raise RuntimeError('started')
    monkeypatch.setattr(queue_manager, 'download_single', started)

    async def go():
        n = await queue_manager.enqueue_download({
            'url': 'https://band1.bandcamp.com/album/a', 'download_type': 'audio', 'format': 'mp3',
            'source': source, 'metadata': {'title': 'A', 'artist': 'B', 'platform': 'bandcamp'}})
        await asyncio.gather(queue_manager.active_downloads[n], return_exceptions=True)
        return n
    n = asyncio.run(go())
    message = _sql("SELECT error_message FROM downloads WHERE id = ?", n)[0]['error_message']
    _sql("DELETE FROM downloads WHERE id = ?", n)
    assert message == (queue_manager.DISK_IS_LOW if source == 'discography' else 'started')


def test_the_rest_can_be_cancelled_during_a_lookup(site, monkeypatch):
    async def slow(url, metadata=None, **_):
        groups.stop()
        return await site.resolve(url, metadata)
    monkeypatch.setattr(discography, 'resolve_discography', slow)
    _run(_artist(1), _artist(2))
    assert (_states(), site.jobs) == ([], [])


def test_more_artists_join_the_run(site):
    async def go():
        groups.add([_artist(1)], OPTIONS)
        groups.add([_artist(1), _artist(2)], OPTIONS)
        await asyncio.wait_for(groups._worker, 20)
    asyncio.run(go())
    assert groups.status()['total'] == 2
    _run(_artist(3))
    assert groups.status()['total'] == 1


def test_it_carries_on_after_a_restart(site):
    _sql("INSERT INTO artist_queue (run_id, url, name, options, state, updated_at) "
         "VALUES ('r', ?, 'Band 1', ?, 'waiting', datetime('now'))", _artist(1)['url'], json.dumps(OPTIONS))

    async def go():
        groups.resume()
        await asyncio.wait_for(groups._worker, 20)
    asyncio.run(go())
    assert _states() == ['done']


def test_files_stay_until_a_day_after_the_whole_run(site):
    _run(_artist(1))
    batch = site.jobs[0]['batch_id']
    _sql("UPDATE downloads SET completed_at = datetime('now', '-20 hours')")

    def held():
        asyncio.run(scheduler.release_stale_batches())
        return all(r['keep_file'] for r in _sql("SELECT keep_file FROM downloads"))
    assert held()
    _sql("UPDATE artist_queue SET updated_at = datetime('now', '-25 hours')")
    _sql("INSERT INTO artist_queue (run_id, url, options, state, updated_at) "
         "SELECT run_id, 'x', '{}', 'waiting', updated_at FROM artist_queue")
    assert groups.keeps(batch) and held()
    _sql("DELETE FROM artist_queue WHERE state = 'waiting'")
    assert not held()


def test_a_batch_that_may_be_retried_is_not_finished(site):
    _run(_artist(1))
    batch = site.jobs[0]['batch_id']
    client = TestClient(app_module.app)

    def done():
        return (client.get(f'/api/discography/batch/{batch}').json()['all_done'],
                client.get('/api/discography/batches').json()['batches'][0]['all_done'])
    assert done() == (True, True)
    _sql("UPDATE artist_queue SET state = 'downloading'")
    assert done() == (False, False)


def test_the_page_can_start_and_steer_it(site, monkeypatch):
    monkeypatch.setattr(groups, 'wake', lambda: None)
    client = TestClient(app_module.app)
    body = {**OPTIONS, 'artists': [_artist(1), {'url': 'https://band2.bandcamp.com'}]}
    r = client.post('/api/bandcamp/artists', json=body).json()
    assert (r['added'], r['left'], r['active']) == (2, 2, True)
    saved = _sql("SELECT name, options FROM artist_queue ORDER BY id")
    assert [r['name'] for r in saved] == ['Band 1', 'band2.bandcamp.com']
    assert json.loads(saved[0]['options'])['cover_settings']['output_format'] == 'mp4'
    assert client.get('/api/bandcamp/artists').json()['total'] == 2
    groups._pause('x')
    assert client.post('/api/bandcamp/artists/continue').json()['paused'] is False
    assert client.post('/api/bandcamp/artists/stop').json()['left'] == 0


@pytest.mark.parametrize('artists, status', [
    ([], 422), ([{'url': 'https://www.youtube.com/@band'}], 400), ([{'url': 'nonsense'}], 400),
])
def test_only_bandcamp_artists(site, artists, status):
    client = TestClient(app_module.app)
    assert client.post('/api/bandcamp/artists', json={**OPTIONS, 'artists': artists}).status_code == status
    assert _states() == []
