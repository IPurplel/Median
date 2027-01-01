"""Several Bandcamp artists chosen at once. No network, no real downloads."""
import asyncio
import io
import json
import shutil
import zipfile
from collections import namedtuple

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module, artist_groups as groups, discography, queue_manager, scheduler
from backend.db_models import get_db, init_db

OPTIONS = {'download_type': 'cover_audio', 'format': 'mp4', 'bitrate': '320'}


_real_enqueue = queue_manager.enqueue_download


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


async def _work_and_confirm(**choice):
    """Let the pages be read, then download what was found."""
    await asyncio.wait_for(groups._worker, 20)
    if groups.status()['review']:
        groups.confirm(**{'leave_out': [], 'with_others': [], 'again': False, **choice})
        await asyncio.wait_for(groups._worker, 20)


def _run(*artists, options=OPTIONS, **choice):
    async def go():
        added = groups.add(list(artists), options)
        await _work_and_confirm(**choice)
        return added
    return asyncio.run(go())


def _look(*artists):
    """Only read the pages."""
    async def go():
        groups.add(list(artists), OPTIONS)
        await asyncio.wait_for(groups._worker, 20)
    asyncio.run(go())
    return groups.review()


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
        await asyncio.wait_for(groups._worker, 20)
        groups.confirm([], [], False)
        await asyncio.sleep(0.05)
        before = list(site.jobs)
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
        await _work_and_confirm()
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
    assert site.jobs == [] and 'disk' in groups.status()['note']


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


def test_a_disk_that_takes_no_more_while_space_counts_as_free(site, monkeypatch):
    """As with several disks in one folder that each keep some space back."""
    site.free = 18
    monkeypatch.setattr(queue_manager, 'full_at', 0)

    async def refused(*args, **kwargs):
        started.append(1)
        raise OSError(28, 'No space left on device', '/downloads/A')
    started = []
    monkeypatch.setattr(queue_manager, 'download_single', refused)
    monkeypatch.setattr(queue_manager, 'enqueue_download', _real_enqueue)

    def release(n):
        return {'url': f'https://band1.bandcamp.com/album/{n}', 'download_type': 'audio',
                'format': 'mp3', 'source': 'discography',
                'metadata': {'title': n, 'artist': 'B', 'platform': 'bandcamp'}}

    async def go():
        for n in ('a', 'b', 'c'):
            await queue_manager.enqueue_download(release(n))
            await asyncio.gather(*queue_manager.active_downloads.values())
    asyncio.run(go())
    assert len(started) == 2   # the first one and its second try, none of the others
    assert {r['error_message'] for r in _sql("SELECT error_message FROM downloads")} == {
        queue_manager.DISK_IS_LOW}
    assert queue_manager.disk_is_low()
    site.free = 40
    assert not queue_manager.disk_is_low()
    site.free = 18
    asyncio.run(_continue())
    assert queue_manager.full_at == 0


async def _continue():
    groups.go_on()
    await asyncio.wait_for(groups._worker, 20)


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


def test_stop_ends_what_is_downloading_too(site, monkeypatch):
    """The artist that had started used to go on to its last release."""
    _run(_artist(1))
    done, busy = (r['id'] for r in _sql("SELECT id FROM downloads ORDER BY rowid"))
    _sql("UPDATE downloads SET status = 'completed' WHERE id = ?", done)
    _sql("UPDATE downloads SET status = 'queued' WHERE id = ?", busy)
    _sql("UPDATE artist_queue SET state = 'downloading'")
    slots = asyncio.Semaphore(0)   # no free place: it waits, like most of an artist's releases
    monkeypatch.setattr(queue_manager, '_get_semaphore', lambda: slots)

    async def go():
        task = asyncio.create_task(queue_manager.process_download(busy, {}))
        queue_manager.active_downloads[busy] = task
        await asyncio.sleep(0)
        groups.stop()
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
    asyncio.run(go())
    assert [r['status'] for r in _sql("SELECT status FROM downloads ORDER BY rowid")] == ['completed', 'cancelled']
    assert not queue_manager.active_downloads
    state = groups.status()
    assert (state['active'], state['now'], state['ready']['artists']) == (False, [], 1)
    assert 'Stopped' in state['problems'][0]['note']


def test_stop_while_releases_are_being_queued(site, monkeypatch):
    async def first_only(params):
        groups.stop()
        return await site.enqueue(params)
    monkeypatch.setattr(queue_manager, 'enqueue_download', first_only)
    _run(_artist(1), _artist(2))
    assert ([j['metadata']['title'] for j in site.jobs], _states()) == (['Band 1 one'], ['done'])


def test_stop_during_a_wait_for_bandcamp_tries_nothing_again(site, monkeypatch):
    site.ends = {'Band 1 two': ['ERROR: HTTP Error 429: Too Many Requests']}

    async def stopped():
        monkeypatch.setattr(groups, '_cooling', True)
        assert 'goes on by itself' in groups.status()['note']
        groups.stop()
        assert groups.status()['note'] == ''
    monkeypatch.setattr(groups, '_cool_down', stopped)
    _run(_artist(1))
    assert (len(site.jobs), _states()) == (2, ['done'])


def test_more_artists_join_the_run(site):
    async def go():
        groups.add([_artist(1)], OPTIONS)
        groups.add([_artist(1), _artist(2)], OPTIONS)
        await _work_and_confirm()
    asyncio.run(go())
    assert groups.status()['total'] == 2
    _run(_artist(3))
    assert groups.status()['total'] == 1


def test_it_carries_on_after_a_restart(site):
    _sql("INSERT INTO artist_queue (run_id, url, name, options, state, updated_at) "
         "VALUES ('r', ?, 'Band 1', ?, 'waiting', datetime('now'))", _artist(1)['url'], json.dumps(OPTIONS))

    async def go():
        groups.resume()
        await _work_and_confirm()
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
        return client.get(f'/api/discography/batch/{batch}').json()['all_done']
    assert done()
    _sql("UPDATE artist_queue SET state = 'downloading'")
    assert not done()


# ── One zip for all of them ───────────────────────────────────────────────────

@pytest.fixture
def saved(site, tmp_path, monkeypatch):
    """Downloads leave a folder with one song."""
    monkeypatch.setattr(app_module.settings, 'UPLOAD_FOLDER', str(tmp_path))
    enqueue = site.enqueue

    async def with_files(params):
        n = await enqueue(params)
        folder = tmp_path / f"{params['metadata']['artist']} - {n}"
        folder.mkdir()
        (folder / '001 - Someone - Song.mp3').write_bytes(b'abc')
        _sql("UPDATE downloads SET file_path = ?, file_size = 3, album = title, is_playlist = 1, "
             "platform = 'bandcamp' WHERE id = ?", str(folder), n)
        return n
    monkeypatch.setattr(queue_manager, 'enqueue_download', with_files)
    return site


def _zip(status=200):
    r = TestClient(app_module.app).get('/api/bandcamp/artists/file')
    assert r.status_code == status
    if status == 200:
        return r, zipfile.ZipFile(io.BytesIO(r.content))


def test_one_zip_has_a_folder_for_every_artist(saved):
    _run(_artist(1), _artist(2))
    assert groups.status()['ready'] == {'artists': 2, 'size': 12}
    # No card of its own for each artist.
    assert TestClient(app_module.app).get('/api/discography/batches').json() == {'batches': []}
    r, z = _zip()
    assert '2 Bandcamp artists.zip' in r.headers['content-disposition']
    assert sorted(z.namelist()) == [
        'Band 1/Band 1 one/Song.mp3', 'Band 1/Band 1 two/Song.mp3',
        'Band 2/Band 2 one/Song.mp3', 'Band 2/Band 2 two/Song.mp3']
    assert groups.status()['ready'] == {'artists': 0, 'size': 0}
    _zip(404)


def test_the_next_zip_has_only_what_came_after(saved):
    _run(_artist(1), _artist(2))
    _sql("UPDATE artist_queue SET state = 'downloading' WHERE name = 'Band 2'")
    r, z = _zip()
    assert 'Band 1.zip' in r.headers['content-disposition']
    assert {n.split('/')[0] for n in z.namelist()} == {'Band 1'}
    assert groups.status()['releases'] == {'total': 2, 'finished': 2}
    _sql("UPDATE artist_queue SET state = 'done'")
    assert {n.split('/')[0] for n in _zip()[1].namelist()} == {'Band 2'}


def test_artists_with_the_same_name_keep_their_own_folder(saved):
    _run(_artist(1), {'url': 'https://other.bandcamp.com/music', 'name': 'band 1'})
    assert {n.split('/')[0] for n in _zip()[1].namelist()} == {'Band 1', 'band 1 (2)'}


def test_files_moved_elsewhere_are_not_ready(saved):
    _run(_artist(1), _artist(2))
    for r in _sql("SELECT file_path FROM downloads WHERE artist = 'Band 1'"):
        shutil.rmtree(r['file_path'])
    assert groups.status()['ready'] == {'artists': 1, 'size': 6}
    assert {n.split('/')[0] for n in _zip()[1].namelist()} == {'Band 2'}


def test_a_release_downloaded_again_is_in_the_zip_once(saved):
    _run(_artist(1))
    _run(_artist(1), again=True)
    _sql("UPDATE downloads SET file_path = (SELECT file_path FROM downloads d "
         "WHERE d.title = downloads.title ORDER BY id LIMIT 1)")
    assert groups.status()['ready'] == {'artists': 1, 'size': 6}
    assert sorted(_zip()[1].namelist()) == ['Band 1/Band 1 one/Song.mp3', 'Band 1/Band 1 two/Song.mp3']
    assert groups.status()['ready'] == {'artists': 0, 'size': 0}   # the older ones don't come back


def test_a_name_in_another_script(saved):
    _run({'url': 'https://a.bandcamp.com/music', 'name': 'أحمد فكرون'})
    r, z = _zip()
    assert all(n.startswith('أحمد فكرون/') for n in z.namelist())


def test_what_failed_is_listed_and_can_still_be_tried_again(saved):
    saved.ends = {'Band 1 two': ['This album is private'],
                  'Band 2 two': [queue_manager.DISK_IS_LOW]}
    saved.free = 50
    _run(_artist(1), _artist(3))
    assert groups.status()['problems'] == [
        {'artist': 'Band 1', 'note': "1 release couldn't be downloaded."}]
    note = _zip()[1].read('MISSING ALBUMS.txt').decode()
    assert 'Band 1: Band 1 two' in note and 'private' in note
    left = _sql("SELECT title FROM downloads WHERE collected_at IS NULL")
    assert [r['title'] for r in left] == ['Band 1 two']


def test_saving_the_zip_makes_room_and_the_run_goes_on(saved):
    _run(_artist(1))
    saved.free = 4
    _run(_artist(2))
    assert groups.status()['paused'] and groups.status()['ready']['artists'] == 1
    _zip()
    _sql("UPDATE downloads SET collected_at = datetime('now', '-1 hour')")

    async def clean(free):
        saved.free = free
        await scheduler.cleanup_collected_batches()
        if groups._worker and not groups._worker.done():
            await asyncio.wait_for(groups._worker, 20)
    asyncio.run(clean(50))
    assert _states() == ['done', 'done']
    assert groups.status()['ready']['artists'] == 1
    assert {n.split('/')[0] for n in _zip()[1].namelist()} == {'Band 2'}


def test_a_pause_for_another_reason_waits_for_continue(site):
    _run(_artist(1))
    _sql("UPDATE artist_queue SET state = 'paused', note = 'Bandcamp keeps refusing requests.'")
    groups.room_made()
    assert _states() == ['paused']


def test_a_paused_run_keeps_its_files(site):
    _run(_artist(1))
    _sql("UPDATE artist_queue SET updated_at = datetime('now', '-30 days'), state = 'paused'")
    assert groups.keeps(site.jobs[0]['batch_id'])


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


# ── Seeing what there is before it is downloaded ──────────────────────────────

LABEL = {'url': 'https://label.bandcamp.com/music', 'name': 'Dream Label'}


def _label_page():
    return {'owner': 'Dream Label', 'total': 4, 'albums': [
        {'url': 'https://label.bandcamp.com/album/sampler', 'title': 'Sampler'},
        {'url': 'https://label.bandcamp.com/album/both', 'title': 'Both', 'by': 'Dream Label & Ann'},
        {'url': 'https://label.bandcamp.com/album/ann', 'title': 'Ann alone', 'by': 'Ann'}]}


def _titles(site):
    return [j['metadata']['title'] for j in site.jobs]


def test_nothing_is_downloaded_before_it_is_confirmed(site):
    found = _look(_artist(1), _artist(2))
    assert ([(a['name'], a['releases'], a['had']) for a in found], site.jobs) == (
        [('Band 1', 2, 0), ('Band 2', 2, 0)], [])
    state = groups.status()
    assert (state['active'], state['review'], state['left']) == (False, 2, 2)


def test_an_artist_can_be_left_out(site):
    found = _look(_artist(1), _artist(2))

    async def go():
        assert groups.confirm([found[0]['id']], [], False) == 2
        await asyncio.wait_for(groups._worker, 20)
    asyncio.run(go())
    assert (_titles(site), _states()) == (['Band 2 one', 'Band 2 two'], ['done'])


def test_what_a_label_lists_by_others_is_left_out(site):
    site.pages = {LABEL['url']: [_label_page()]}
    found = _look(LABEL)[0]
    assert (found['releases'], found['others'], found['others_total']) == (
        2, [{'title': 'Ann alone', 'by': 'Ann'}], 2)   # one more than is listed

    async def go():
        groups.confirm([], [], False)
        await asyncio.wait_for(groups._worker, 20)
    asyncio.run(go())
    assert _titles(site) == ['Sampler', 'Both']


def test_what_is_by_others_can_be_asked_for(site):
    site.pages = {LABEL['url']: [_label_page()]}
    found = _look(LABEL)[0]

    async def go():
        groups.confirm([], [found['id']], False)
        await asyncio.wait_for(groups._worker, 20)
    asyncio.run(go())
    assert _titles(site) == ['Sampler', 'Both', 'Ann alone']


def test_a_page_that_does_not_say_who_made_what_is_not_downloaded(site):
    site.pages = {LABEL['url']: [{**_label_page(), 'unsure': True}]}
    _run(LABEL)
    assert (site.jobs, _states()) == ([], ['failed'])


@pytest.mark.parametrize('status, source, again, expected', [
    ('completed', 'discography', False, ['Band 1 two']),
    ('cleaned', 'discography', False, ['Band 1 two']),
    ('error', 'discography', False, ['Band 1 one', 'Band 1 two']),
    ('completed', 'discography', True, ['Band 1 one', 'Band 1 two']),
    # Some of its songs may have been left out.
    ('completed', 'manual', False, ['Band 1 one', 'Band 1 two']),
])
def test_what_was_downloaded_before_is_not_downloaded_again(site, status, source, again, expected):
    _sql("INSERT INTO downloads (id, url, status, source) VALUES ('old', ?, ?, ?)",
         'https://band1.bandcamp.com/album/one', status, source)
    _run(_artist(1), again=again)
    assert _titles(site) == expected


def test_an_artist_with_nothing_new_leaves_the_list(site):
    for t in ('one', 'two'):
        _sql("INSERT INTO downloads (id, url, status, source) VALUES (?, ?, 'completed', 'discography')",
             t, f'https://band1.bandcamp.com/album/{t}')
    assert _look(_artist(1))[0]['had'] == 2
    assert groups.confirm([], [], False) == 0
    assert (_states(), site.jobs) == ([], [])


def test_a_release_on_two_pages_is_downloaded_once(site):
    same = {'url': 'https://band1.bandcamp.com/album/one', 'title': 'Same'}
    site.pages = {_artist(1)['url']: [{'albums': [same]}], _artist(2)['url']: [{'albums': [same]}]}
    _run(_artist(1), _artist(2), again=True)
    assert _titles(site) == ['Same']


def test_pages_are_read_while_others_download(site, monkeypatch):
    """What was confirmed doesn't wait for artists added later."""
    _look(_artist(1))
    order = []
    resolve, enqueue = site.resolve, site.enqueue

    async def looked(*args, **kw):
        order.append('read')
        return await resolve(*args, **kw)

    async def queued(params):
        order.append('download')
        return await enqueue(params)
    monkeypatch.setattr(discography, 'resolve_discography', looked)
    monkeypatch.setattr(queue_manager, 'enqueue_download', queued)

    async def go():
        groups.confirm([], [], False)
        groups.add([_artist(2), _artist(3)], OPTIONS)
        await asyncio.wait_for(groups._worker, 20)
    asyncio.run(go())
    assert order == ['download', 'download', 'read', 'read']
    assert _states() == ['done', 'review', 'review']


def test_stop_drops_what_was_not_confirmed(site):
    _look(_artist(1))
    groups.stop()
    assert (_states(), groups.status()['review']) == ([], 0)


def test_the_page_can_show_and_confirm_it(site, monkeypatch):
    found = _look(_artist(1), _artist(2))
    monkeypatch.setattr(groups, 'wake', lambda: None)
    client = TestClient(app_module.app)
    assert client.get('/api/bandcamp/artists/review').json() == {'artists': found}
    r = client.post('/api/bandcamp/artists/confirm', json={'leave_out': [found[0]['id']]}).json()
    assert (r['confirmed'], r['review'], r['left']) == (2, 0, 1)
