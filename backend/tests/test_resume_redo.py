"""Restarts, missing songs, other versions of a Spotify song, and the player."""
import asyncio
import json
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module, downloader, queue_manager as qm
from backend.config import settings
from backend.db_models import get_db, init_db
from backend.utils import yt_match
from backend.utils.yt_match import Match

V = 'https://www.youtube.com/watch?v='
OLD, NEW = V + 'aaaaaaaaaaa', V + 'bbbbbbbbbbb'


def _song(path, seconds=2):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                    f'sine=d={seconds}', str(path)], check=True)


@pytest.fixture
def server(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'UPLOAD_FOLDER', str(tmp_path / 'dl'))
    monkeypatch.setattr(settings, 'DATABASE_PATH', str(tmp_path / 'm.db'), raising=False)
    (tmp_path / 'dl').mkdir()
    init_db()
    db = get_db()
    db.execute("DELETE FROM downloads")
    db.commit()
    db.close()
    fetched = []

    async def fetch(sources, opts, label, download_id=None):
        fetched.append(sources[0])
        _song(opts['outtmpl'].replace('%(ext)s', 'mp3'))
        return True
    monkeypatch.setattr(downloader, '_fetch_with_fallback', fetch)

    async def no_cover(*a, **k):
        return None
    monkeypatch.setattr(downloader, '_resolve_cover_file', no_cover)
    monkeypatch.setattr(qm, '_dl_semaphore', None)
    monkeypatch.setattr(qm, '_stopping', False)
    return fetched


def _params(**extra):
    return {
        'url': 'https://open.spotify.com/album/x', 'download_type': 'audio', 'format': 'mp3',
        'bitrate': '320', 'metadata': {
            'is_playlist': True, 'platform': 'spotify', 'needs_yt_match': True,
            'album': 'Album', 'title': 'Album', 'artist': 'Band', 'track_count': 2,
            'tracks': [{'index': n, 'title': f'S{n}', 'artist': 'Band', 'duration': 2}
                       for n in (1, 2)]}, **extra}


def _row(download_id):
    db = get_db()
    try:
        return dict(db.execute("SELECT * FROM downloads WHERE id = ?", (download_id,)).fetchone())
    finally:
        db.close()


async def _finish(download_id):
    task = qm.active_downloads.get(download_id)
    if task:
        await task
    return _row(download_id)


def _matches(monkeypatch, found):
    monkeypatch.setattr(yt_match, 'match_track_sync',
                        lambda title, artist, duration=0: found.get(title))


def test_swapping_one_song_downloads_only_that_song(server, monkeypatch):
    _matches(monkeypatch, {
        'S1': Match('u1', 0.9, 'S1'),
        'S2': Match(OLD, 0.3, 'S2 live', options=[
            {'url': OLD, 'title': 'S2 live', 'channel': 'fan', 'duration': 2},
            {'url': NEW, 'title': 'S2', 'channel': 'Band - Topic', 'duration': 2}])})

    async def run():
        first = await qm.enqueue_download(_params())
        await _finish(first)
        assert qm.get_download_status(first)['unsure'] == 1
        assert [m['sure'] for m in qm.get_matches(first)] == [True, False]
        server.clear()
        again = (await qm.redo_download(first, {2: NEW}))['download_id']
        return first, again, await _finish(again)
    first, again, row = asyncio.run(run())
    assert row['status'] == 'completed', row['error_message']
    assert server == [NEW]
    assert sorted(f.name for f in Path(row['file_path']).iterdir()) == ['001 - S1.mp3', '002 - S2.mp3']
    # The first one is untouched, and the choice is now the match on record.
    assert len(list(Path(_row(first)['file_path']).iterdir())) == 2
    assert qm.get_matches(again)[1]['channel'] == 'Band - Topic'
    assert 'matches' not in qm.get_download_status(again)


def test_only_the_missing_song_is_fetched_later(server, monkeypatch):
    found = {'S1': Match('u1', 0.9, 'S1')}
    _matches(monkeypatch, found)

    async def run():
        first = await qm.enqueue_download(_params())
        row = await _finish(first)
        assert json.loads(row['media_info'])['missing'] == 1
        found['S2'] = Match('u2', 0.9, 'S2')
        server.clear()
        return await _finish((await qm.redo_download(first))['download_id'])
    row = asyncio.run(run())
    assert server == ['u2'] and 'missing' not in json.loads(row['media_info'])


def test_a_restart_carries_on_where_the_album_stopped(server, monkeypatch):
    monkeypatch.setattr(qm, 'active_downloads', {})   # none from other tests' loops
    _matches(monkeypatch, {'S1': Match('u1', 0.9), 'S2': Match('u2', 0.9)})
    root = Path(settings.UPLOAD_FOLDER)

    async def killed():
        reached = asyncio.Event()
        real = downloader._fetch_with_fallback

        async def stuck(sources, opts, label, download_id=None):
            if sources[0] == 'u2':
                reached.set()
                while True:   # what the real transfer does once told to stop
                    downloader._check_cancelled(download_id)
                    await asyncio.sleep(0.01)
            return await real(sources, opts, label, download_id)
        monkeypatch.setattr(downloader, '_fetch_with_fallback', stuck)
        i = await qm.enqueue_download(_params())
        await reached.wait()
        await qm.stop_downloads()
        monkeypatch.setattr(downloader, '_fetch_with_fallback', real)
        return i
    download_id = asyncio.run(killed())
    assert _row(download_id)['status'] == 'downloading'
    half_done = Path(json.loads(_row(download_id)['request'])['partial_folder'])
    assert [f.name for f in half_done.iterdir()] == ['001 - S1.mp3']
    server.clear()
    monkeypatch.setattr(qm, '_dl_semaphore', None)

    async def started():
        assert qm.resume_downloads(init_db()) == 1
        return await _finish(download_id)
    row = asyncio.run(started())
    assert row['status'] == 'completed' and server == ['u2']
    assert len(list(Path(row['file_path']).iterdir())) == 2
    assert [d for d in root.iterdir()] == [Path(row['file_path'])]


def test_a_job_that_keeps_dying_is_given_up(server):
    async def run():
        i = await qm.enqueue_download(_params(starts=qm.MAX_STARTS))
        qm.active_downloads.pop(i).cancel()
        assert qm.resume_downloads([i]) == 0
    asyncio.run(run())


def test_songs_cut_short_are_not_reused(server, tmp_path):
    old, new = Path(settings.UPLOAD_FOLDER) / 'old', Path(settings.UPLOAD_FOLDER) / 'new'
    old.mkdir(), new.mkdir()
    _song(old / '001 - Whole.mp3', 10)
    _song(old / '002 - Short.mp3', 3)
    _song(old / '003 - Busy.mp3', 10)
    (old / '003 - Busy.jpg').touch()
    tracks = [{'index': n, 'duration': 10} for n in (1, 2, 3)]
    assert list(downloader._bring_finished_songs(old, new, tracks, check=True)) == [1]
    # Never from, or deleting, anything outside the download folder.
    outside = tmp_path / 'outside'
    outside.mkdir()
    _song(outside / '001 - Whole.mp3', 10)
    assert downloader._bring_finished_songs(outside, new, tracks, check=True) == {}
    assert outside.is_dir()


@pytest.mark.parametrize('link,ok', [
    ('https://youtu.be/bbbbbbbbbbb?si=1', True),
    ('https://music.youtube.com/watch?v=bbbbbbbbbbb&list=PL1', True),
    ('youtube.com/watch?list=PL1&v=bbbbbbbbbbb', True),
    ('https://www.youtube.com/playlist?list=PL1', False),
    ('https://evil.example/watch?v=bbbbbbbbbbb', False),
    ('http://169.254.169.254/', False)])
def test_a_pasted_version_must_be_one_youtube_video(link, ok):
    if ok:
        assert app_module.RedoRequest(sources={2: link}).sources == {2: NEW}
    else:
        with pytest.raises(ValueError):
            app_module.RedoRequest(sources={2: link})


def test_the_player_gets_the_pieces_it_asks_for(server):
    root = Path(settings.UPLOAD_FOLDER)
    folder = root / 'Album'
    folder.mkdir()
    data = bytes(range(256)) * 4
    (folder / '001 - A.mp3').write_bytes(data)
    (root / 'secret.mp3').write_bytes(b'x')
    db = get_db()
    db.execute("INSERT INTO downloads (id, url, platform, status, file_path) "
               "VALUES ('p', 'u', 'youtube', 'completed', ?)", (str(folder),))
    db.commit()
    db.close()
    client = TestClient(app_module.app)
    url = '/api/download/p/play'

    def ask(rng=None, track='001 - A.mp3'):
        return client.get(url, params={'track': track}, headers={'Range': rng} if rng else {})
    whole = ask()
    assert (whole.status_code, whole.content, whole.headers['content-type']) == (200, data, 'audio/mpeg')
    part = ask('bytes=10-19')
    assert (part.status_code, part.content) == (206, data[10:20])
    assert part.headers['content-range'] == f'bytes 10-19/{len(data)}'
    assert ask('bytes=1000-').content == data[1000:]
    assert ask('bytes=-5').content == data[-5:]
    assert ask('bytes=5000-').status_code == 416
    assert ask(track='../secret.mp3').status_code == 400
    assert client.get(url).status_code == 404


def test_a_retry_leaves_a_finished_album_of_the_same_name_alone(server, monkeypatch):
    """The failed job's folder name goes to the next download of that album."""
    _matches(monkeypatch, {'S1': Match('u1', 0.9), 'S2': Match('u2', 0.9)})
    good = downloader._fetch_with_fallback

    async def broken(*a, **k):
        raise RuntimeError('Video unavailable')

    async def run():
        monkeypatch.setattr(downloader, '_fetch_with_fallback', broken)
        failed = await qm.enqueue_download(_params())
        assert (await _finish(failed))['status'] == 'error'
        monkeypatch.setattr(downloader, '_fetch_with_fallback', good)
        fine = await _finish(await qm.enqueue_download(_params()))
        again = await _finish((await qm.retry_download(failed))['download_id'])
        return Path(fine['file_path']), Path(again['file_path'])
    fine, again = asyncio.run(run())
    assert fine != again
    assert len(list(fine.iterdir())) == len(list(again.iterdir())) == 2
    # And a folder never consumes itself.
    downloader._bring_finished_songs(fine, fine, [], check=True)
    assert fine.is_dir()


def test_a_late_progress_report_does_not_reopen_a_finished_job(server, monkeypatch):
    """Threads report through the event loop, so one can come in after the end."""
    _matches(monkeypatch, {'S1': Match('u1', 0.9), 'S2': Match('u2', 0.9)})

    async def run():
        download_id = await qm.enqueue_download(_params())
        await _finish(download_id)
        qm._record_progress(download_id, 40, '1MB/s', '9s')
        return _row(download_id)
    row = asyncio.run(run())
    assert (row['status'], row['progress'], row['speed']) == ('completed', 100, '')
