"""Lyrics in cover videos: timing, matching, and a track that starts off."""
import json
import shutil
import subprocess

import pytest

from backend.config import settings
from backend.utils import synced_lyrics as sl

LRC = "[00:01.00]Cold light\n[00:02.50]Nobody home\n[00:04.00]\n[ar:Someone]"


def test_lines_end_where_the_next_begins_and_pauses_are_kept():
    srt = sl.to_srt([(0, 6, LRC)])
    assert "00:00:01,000 --> 00:00:02,500\nCold light" in srt
    assert "00:00:02,500 --> 00:00:04,000\nNobody home" in srt
    assert srt.count('-->') == 2


def test_merged_album_moves_each_song_to_its_start():
    srt = sl.to_srt([(0, 6, LRC), (3600, 6, LRC)])
    assert "01:00:01,000 --> 01:00:02,500" in srt


def _record(**kw):
    return {'duration': 200, 'syncedLyrics': LRC, 'plainLyrics': 'Cold light', **kw}


def test_a_different_recording_is_refused(monkeypatch):
    monkeypatch.setattr(sl, '_PAUSE', 0)
    monkeypatch.setattr(sl, '_get', lambda path, params:
                        _record(duration=260) if path == 'get' else [_record(duration=190)])
    assert sl.lookup('A', 'Song', '', 200) == {'plain': '', 'synced': ''}


def test_upload_titled_artist_dash_song_is_looked_up_under_both(monkeypatch):
    monkeypatch.setattr(sl, '_PAUSE', 0)
    monkeypatch.setattr(sl, '_get', lambda path, p: (
        _record() if (p['artist_name'], p['track_name']) == ('Band', 'Song') and path == 'get'
        else None))
    assert sl.lookup('SomeChannel', 'Band - Song', '', 200)['synced'] == LRC


def test_lookup_stops_when_asked_to_and_keeps_the_bands_own_text(monkeypatch, tmp_path):
    calls, saved = [], []

    def paused(*a):
        calls.append(a)
        raise sl.LookupPaused()
    monkeypatch.setattr(sl, 'lookup', paused)
    monkeypatch.setattr(sl, 'add_to_video', lambda *a: saved.append(a) or True)
    for n in (1, 2):
        (tmp_path / f'00{n} - Song {n}.mp4').touch()
    meta = {'is_playlist': True, 'artist': 'A', 'tracks': [
        {'index': n, 'title': f'Song {n}', 'duration': 5} for n in range(1, 12)]}
    sl.add_lyrics_to_download(str(tmp_path), meta, [{'title': 'Song 2', 'lyrics': 'own'}])
    assert len(calls) <= sl._LOOKUPS_AT_ONCE
    assert sorted(saved)[1][1:3] == ('', 'own')


def test_lookup_can_be_switched_off(monkeypatch, tmp_path):
    monkeypatch.setattr(settings, 'LYRICS_LOOKUP', False)
    monkeypatch.setattr(sl, 'lookup', lambda *a: pytest.fail('looked up'))
    sl.add_lyrics_to_download(str(tmp_path / 'x.mp4'), {'title': 'S', 'artist': 'A', 'duration': 5})


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs ffmpeg')
@pytest.mark.parametrize('ext,codecs', [
    ('mp4', ['-c:v', 'libx264', '-c:a', 'aac']),
    ('mkv', ['-c:v', 'libx264', '-c:a', 'aac']),
    ('webm', ['-c:v', 'libvpx-vp9', '-deadline', 'realtime', '-c:a', 'libopus']),
])
def test_track_is_added_but_off(tmp_path, ext, codecs):
    video = tmp_path / f'v.{ext}'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:d=6:r=1',
                    '-f', 'lavfi', '-i', 'sine=d=6', *codecs, str(video)], check=True)
    assert sl.add_to_video(str(video), sl.to_srt([(0, 6, LRC)]), 'Cold light')
    probe = json.loads(subprocess.run(
        ['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(video)],
        capture_output=True, text=True, check=True).stdout)
    kinds = [s['codec_type'] for s in probe['streams']]
    assert kinds == ['video', 'audio', 'subtitle']
    assert probe['streams'][2]['disposition']['default'] == 0
    tags = {k.lower(): v for k, v in probe['format']['tags'].items()}
    assert 'Cold light' in (tags.get('lyrics') or tags.get('lyrics-eng') or '')
    assert [f.name for f in tmp_path.iterdir()] == [video.name]


def test_unreachable_service_is_not_asked_for_every_song(monkeypatch, tmp_path):
    from backend.utils import synced_lyrics as sl
    calls = []

    def down(*a, **k):
        calls.append(1)
        raise TimeoutError('slow')
    monkeypatch.setattr(sl.urllib.request, 'urlopen', down)
    monkeypatch.setattr(sl.settings, 'LYRICS_LOOKUP', True)
    tracks = [{'index': n, 'title': f's{n}', 'duration': 100} for n in range(1, 20)]
    sl.add_lyrics_to_download(str(tmp_path), {
        'is_playlist': True, 'artist': 'x', 'album': 'y', 'tracks': tracks})
    assert len(calls) <= sl._LOOKUPS_AT_ONCE


def test_cancel_leaves_the_video_alone(tmp_path):
    from backend.utils import synced_lyrics as sl
    video = tmp_path / 'v.mkv'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'color=s=64x64:d=2:r=5',
                    str(video)], check=True)
    before = video.read_bytes()
    assert not sl.add_to_video(str(video), '1\n00:00:00,000 --> 00:00:01,000\nhi\n', '',
                               lambda: True)
    assert video.read_bytes() == before
    assert [f.name for f in tmp_path.iterdir()] == ['v.mkv']
