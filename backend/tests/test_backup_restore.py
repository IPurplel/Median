"""Backups hold the database and can be brought back without losing anything."""
import sqlite3
import zipfile

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module, backup_manager, db_models
from backend.config import settings


@pytest.fixture
def site(tmp_path, monkeypatch):
    for name in ('downloads', 'backups'):
        (tmp_path / name).mkdir()
    monkeypatch.setattr(settings, 'DATABASE_PATH', str(tmp_path / 'm.db'))
    monkeypatch.setattr(settings, 'UPLOAD_FOLDER', str(tmp_path / 'downloads'))
    monkeypatch.setattr(settings, 'BACKUP_FOLDER', str(tmp_path / 'backups'))
    monkeypatch.setattr(backup_manager, '_SPACE_TO_LEAVE', 0)
    db_models.init_db()
    return TestClient(app_module.app)


def _sql(statement, *values):
    db = db_models.get_db()
    try:
        rows = [dict(r) for r in db.execute(statement, values)]
        db.commit()
        return rows
    finally:
        db.close()


def _album(tmp_path):
    folder = tmp_path / 'downloads' / 'Band - Album'
    folder.mkdir()
    for n in (1, 2):
        (folder / f'0{n} - Song.mp3').write_bytes(b'song %d' % n)
    _sql("INSERT INTO downloads (id, url, title, status, file_path, completed_at, batch_id) "
         "VALUES ('a', 'https://x', 'Album', 'completed', ?, '2020-01-01 00:00:00', 'b')", str(folder))
    _sql("INSERT INTO history (download_id, url, title, completed_at) "
         "VALUES ('a', 'https://x', 'Album', '2020-01-01 00:00:00')")
    _sql("INSERT INTO follows (id, platform, artist, page_url) "
         "VALUES ('f', 'bandcamp', 'Band', 'https://band.bandcamp.com/music')")
    return folder


def _wipe(folder):
    for f in folder.iterdir():
        f.unlink()
    folder.rmdir()
    for table in ('downloads', 'history', 'follows'):
        _sql(f'DELETE FROM {table}')


def test_a_backup_brings_everything_back(site, tmp_path):
    folder = _album(tmp_path)
    made = site.post('/api/backup', json={}).json()
    _wipe(folder)

    assert site.post(f"/api/backup/{made['id']}/restore").json() == {
        'history': 1, 'follows': 1, 'downloads': 1}
    assert (folder / '02 - Song.mp3').read_bytes() == b'song 2'
    [row] = _sql('SELECT * FROM downloads')
    # Kept, or the next cleanup would take the old files away again.
    assert (row['status'], row['keep_file'], row['batch_id']) == ('completed', 1, None)
    assert site.get('/api/history').json()['items'][0]['available']


def test_restoring_adds_only_what_is_missing(site, tmp_path):
    folder = _album(tmp_path)
    made = site.post('/api/backup', json={}).json()
    (folder / '01 - Song.mp3').write_bytes(b'mine')
    _sql("INSERT INTO history (download_id, url, title) VALUES ('new', 'https://y', 'Later')")

    for _ in range(2):
        assert site.post(f"/api/backup/{made['id']}/restore").json() == {
            'history': 0, 'follows': 0, 'downloads': 0}
    assert (folder / '01 - Song.mp3').read_bytes() == b'mine'
    assert len(_sql('SELECT * FROM history')) == 2


def test_cleaned_files_come_back_under_the_same_download(site, tmp_path):
    folder = _album(tmp_path)
    made = site.post('/api/backup', json={}).json()
    for f in folder.iterdir():
        f.unlink()
    folder.rmdir()
    _sql("UPDATE downloads SET status = 'cleaned'")

    assert site.post(f"/api/backup/{made['id']}/restore").json()['downloads'] == 1
    assert len(list(folder.iterdir())) == 2
    assert _sql('SELECT status FROM downloads') == [{'status': 'completed'}]


def test_a_saved_backup_can_be_added_on_another_server(site, tmp_path):
    folder = _album(tmp_path)
    made = site.post('/api/backup', json={}).json()
    saved = site.get(f"/api/backup/{made['id']}/download").content
    site.delete(f"/api/backup/{made['id']}")
    _wipe(folder)

    added = site.post('/api/backup/upload', content=saved).json()
    assert added['file_count'] == 2
    assert site.post(f"/api/backup/{added['id']}/restore").json()['downloads'] == 1


def test_downloads_can_be_kept_elsewhere_on_the_other_server(site, tmp_path, monkeypatch):
    folder = _album(tmp_path)
    made = site.post('/api/backup', json={}).json()
    _wipe(folder)
    monkeypatch.setattr(settings, 'UPLOAD_FOLDER', str(tmp_path / 'music'))

    assert site.post(f"/api/backup/{made['id']}/restore").json()['downloads'] == 1
    there = tmp_path / 'music' / 'Band - Album'
    assert (there / '01 - Song.mp3').read_bytes() == b'song 1'
    assert _sql('SELECT file_path FROM downloads') == [{'file_path': str(there)}]


def test_a_song_missing_from_an_album_comes_back(site, tmp_path):
    folder = _album(tmp_path)
    made = site.post('/api/backup', json={}).json()
    (folder / '01 - Song.mp3').write_bytes(b'mine')
    (folder / '02 - Song.mp3').unlink()

    assert site.post(f"/api/backup/{made['id']}/restore").json()['downloads'] == 1
    assert (folder / '01 - Song.mp3').read_bytes() == b'mine'
    assert (folder / '02 - Song.mp3').read_bytes() == b'song 2'


def test_something_else_is_not_taken_for_a_backup(site, tmp_path):
    assert site.post('/api/backup/upload', content=b'hello').status_code == 400
    assert list((tmp_path / 'backups').iterdir()) == []
    assert site.post('/api/backup/nope/restore').status_code == 400


def test_a_forged_backup_cannot_reach_outside_the_downloads(site, tmp_path):
    """file_path decides what is served and deleted later."""
    victim = tmp_path / 'victim.txt'
    victim.write_text('secret')
    db = sqlite3.connect(tmp_path / 'forged.db')
    db_models.get_db().backup(db)
    for i, path in enumerate((str(victim), str(tmp_path / 'downloads'),
                              str(tmp_path / 'downloads' / '..' / 'victim.txt'))):
        db.execute("INSERT INTO downloads (id, url, status, file_path) "
                   "VALUES (?, 'u', 'completed', ?)", (str(i), path))
    db.execute("INSERT INTO follows (id, platform, page_url) "
               "VALUES ('f', 'bandcamp', 'http://127.0.0.1/admin')")
    db.commit()
    db.close()
    forged = tmp_path / 'forged.zip'
    with zipfile.ZipFile(forged, 'w') as zf:
        zf.comment = str(tmp_path).encode()   # would turn ../ into a way out
        zf.write(tmp_path / 'forged.db', backup_manager.DATABASE_IN_ZIP)
        zf.writestr('../victim.txt', 'replaced')
        zf.writestr('loose.mp3', 'x')

    added = site.post('/api/backup/upload', content=forged.read_bytes()).json()
    done = site.post(f"/api/backup/{added['id']}/restore").json()
    assert done == {'history': 0, 'follows': 0, 'downloads': 0}
    assert victim.read_text() == 'secret'
    assert {r['file_path'] for r in _sql('SELECT file_path FROM downloads')} == {None}
    assert not (tmp_path / 'downloads' / 'loose.mp3').exists()
