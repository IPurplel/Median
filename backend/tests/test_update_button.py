"""The update button: what the site may ask for, and the updater itself with a
real git repository and a stand-in for docker."""
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module
from backend.config import settings
from backend.utils import self_update

UPDATER = Path(__file__).resolve().parents[2] / 'updater' / 'update.sh'


# ── the site ─────────────────────────────────────────────────────────────────

@pytest.fixture
def folder(tmp_path, monkeypatch):
    monkeypatch.setattr(settings, 'UPDATER_FOLDER', str(tmp_path))
    (tmp_path / 'request').mkdir()
    (tmp_path / 'status').mkdir()
    return tmp_path


def _status(folder, *lines):
    (folder / 'status' / 'status').write_text('\n'.join(lines) + '\n')


@pytest.fixture
def site():
    return TestClient(app_module.app)


def test_without_an_updater_there_is_no_button(folder, site):
    assert site.get('/api/update').json()['installed'] is False
    assert site.post('/api/update').status_code == 404


def test_the_button_leaves_one_request(folder, site):
    _status(folder, 'state=idle', 'behind=2', 'change=One = two', 'change=Three')
    seen = site.get('/api/update').json()
    assert (seen['behind'], seen['changes']) == (2, ['One = two', 'Three'])

    assert site.post('/api/update').status_code == 200
    assert [f.name for f in (folder / 'request').iterdir()] == ['update']
    # It counts as running from the press on, before the updater has noticed.
    assert site.get('/api/update').json()['state'] == 'working'
    assert site.post('/api/update').status_code == 409


def test_a_new_ytdlp_asks_for_a_full_rebuild(folder, site, monkeypatch):
    monkeypatch.setattr(app_module, 'available_update', lambda: '2099.1.1')
    _status(folder, 'state=idle', 'behind=0')
    assert site.post('/api/update').status_code == 200
    assert (folder / 'request' / 'update-fresh').exists()


def test_another_site_cannot_press_it(folder, site):
    _status(folder, 'state=idle', 'behind=1')
    assert site.post('/api/update', headers={'Origin': 'https://evil.example'}).status_code == 403
    assert site.post('/api/update/check', headers={'Origin': 'http://testserver:8080'}).status_code == 200


def test_an_update_cut_off_by_a_reboot_can_be_tried_again(folder, monkeypatch):
    _status(folder, 'state=working', 'step=Building')
    assert self_update.read_status()['state'] == 'working'
    old = (folder / 'status' / 'status').stat().st_mtime - self_update._STUCK_AFTER - 5
    os.utime(folder / 'status' / 'status', (old, old))
    assert self_update.read_status()['state'] == 'failed'


# ── the updater ──────────────────────────────────────────────────────────────

# Knows one container. "bad" in the code makes a version that doesn't start,
# "broken" one that can't be built. A commit's own name can hold "bad" too.
DOCKER = r'''#!/usr/bin/env bash
S="$DOCKER_STATE"; echo "$*" >> "$S/log"
case "$*" in
  "compose ps -aq median") echo c1 ;;
  "inspect -f {{.Image}} c1") cat "$S/running" ;;
  "inspect -f {{.Config.Image}} c1") echo app ;;
  "image inspect -f {{.Id}} app:previous") cat "$S/app:previous" 2>/dev/null || exit 1 ;;
  "tag "*) if [ -f "$S/$2" ]; then v=$(cat "$S/$2"); else v="$2"; fi; echo "$v" > "$S/$3" ;;
  "compose build"*) grep -q broken code && exit 1; echo "$GIT_COMMIT-$(cat code)" > "$S/app" ;;
  "compose up"*) cp "$S/app" "$S/running"; ! grep -q -- '-bad$' "$S/running" ;;
  "compose exec -T median python -") cat > /dev/null ;;
  "compose exec -T nginx wget"*) echo "{\"build\":\"$(cut -d- -f1 "$S/running")\"}" ;;
esac
'''


def _git(cwd, *args):
    return subprocess.run(['git', '-c', 'user.name=t', '-c', 'user.email=t@t', *args],
                          cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()


@pytest.mark.skipif(not all(map(shutil.which, ('bash', 'git', 'flock'))), reason='needs bash, git and flock')
class TestUpdater:
    @pytest.fixture
    def server(self, tmp_path):
        origin, here, state = tmp_path / 'origin', tmp_path / 'here', tmp_path / 'state'
        for d in (origin, state, tmp_path / 'bin'):
            d.mkdir()
        _git(origin, 'init', '-q', '-b', 'main')
        (origin / 'updater').mkdir()
        shutil.copy(UPDATER, origin / 'updater' / 'update.sh')
        (origin / '.gitignore').write_text('updater/request/\nupdater/status/\n')
        (origin / 'code').write_text('one')
        _git(origin, 'add', '-A')
        _git(origin, 'commit', '-qm', 'First')
        _git(tmp_path, 'clone', '-q', str(origin), str(here))
        docker = tmp_path / 'bin' / 'docker'
        docker.write_text(DOCKER)
        docker.chmod(0o755)
        first = _git(here, 'rev-parse', '--short', 'HEAD')
        for name in ('app', 'running'):
            (state / name).write_text(f'{first}-one\n')

        class Server:
            running = property(lambda s: (state / 'running').read_text().strip())
            head = property(lambda s: _git(here, 'rev-parse', '--short', 'HEAD'))
            log = property(lambda s: (state / 'log').read_text())

            def release(s, code):
                (origin / 'code').write_text(code)
                _git(origin, 'commit', '-qam', f'Make it {code}')
                return _git(origin, 'rev-parse', '--short', 'HEAD')

            def run(s, request=None):
                if request:
                    (here / 'updater' / 'request').mkdir(parents=True, exist_ok=True)
                    (here / 'updater' / 'request' / request).touch()
                subprocess.run(['bash', str(here / 'updater' / 'update.sh')], capture_output=True, env={
                    **os.environ, 'PATH': f"{docker.parent}:{os.environ['PATH']}",
                    'DOCKER_STATE': str(state), 'MEDIAN_UPDATE_PAUSE': '0'})
                assert not list((here / 'updater' / 'request').iterdir())
                lines = (here / 'updater' / 'status' / 'status').read_text().splitlines()
                return dict(line.split('=', 1) for line in lines)

        server = Server()
        server.here, server.first = here, first
        return server

    def test_looking_changes_nothing(self, server):
        server.release('two')
        seen = server.run()
        assert (seen['state'], seen['behind'], seen['change']) == ('idle', '1', 'Make it two')
        assert int(seen['checked_at']) > 0
        assert server.head == server.first

    def test_it_installs_the_newest(self, server):
        new = server.release('two')
        seen = server.run('update')
        assert (seen['state'], seen['behind'], seen['current']) == ('done', '0', new)
        assert server.running == f'{new}-two'
        assert '--no-cache' not in server.log

    def test_a_new_ytdlp_rebuilds_without_new_code(self, server):
        assert server.run('update-fresh')['state'] == 'done'
        assert 'compose build --no-cache median' in server.log

    @pytest.mark.parametrize('code, word', [('bad', "didn't start"), ('broken', "couldn't be built")])
    def test_a_version_that_fails_is_taken_back(self, server, code, word):
        server.release(code)
        seen = server.run('update')
        assert seen['state'] == 'failed' and word in seen['error'] and 'before it' in seen['error']
        assert server.running == f'{server.first}-one' and server.head == server.first
        # A later version is not held up by it.
        fixed = server.release('three')
        assert server.run('update')['state'] == 'done'
        assert server.running == f'{fixed}-three'

    def test_files_changed_by_hand_are_kept(self, server):
        server.release('two')
        (server.here / 'code').write_text('mine')
        assert 'by hand' in server.run('update')['error']
        assert (server.here / 'code').read_text() == 'mine'
        assert 'compose build' not in server.log

    def test_no_connection(self, server):
        shutil.rmtree(server.here.parent / 'origin')
        assert "Couldn't look" in server.run()['error']
        assert server.run('update')['state'] == 'failed'
        assert server.running == f'{server.first}-one'
