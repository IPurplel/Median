"""Cover videos that are small and quick to make, and many downloads at once."""
import asyncio
import re
import subprocess
from pathlib import Path

import pytest
from PIL import Image

from backend import discography, downloader, queue_manager
from backend.app import CoverPreviewRequest, CoverSettings
from backend.concatenation_engine import create_cover_audio_video
from backend.config import settings
from backend.utils.ffmpeg_handler import get_media_chapters, get_media_info
from backend.utils.tag_writer import read_title, write_tags

ROOT = Path(__file__).resolve().parents[2]


def _out(*cmd):
    return subprocess.run(cmd, capture_output=True, text=True, check=True).stdout


def _song(path, seconds=70, rate='128k'):
    _out('ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', f'anoisesrc=d={seconds}:r=44100:a=0.1',
         '-ac', '2', '-c:a', 'libmp3lame', '-b:a', rate, str(path))
    return str(path)


@pytest.fixture
def cover(tmp_path):
    # Detail everywhere, like a photo: what used to make the files big.
    Image.effect_noise((600, 600), 60).convert('RGB').save(tmp_path / 'c.png')
    return str(tmp_path / 'c.png')


def _video(songs, cover, out, bitrate='320', **kw):
    assert asyncio.run(create_cover_audio_video(
        songs, cover, str(out), [{'title': Path(s).stem, 'duration': 0} for s in songs],
        cover_ratio='16:9', cover_resolution='high', cover_blur=20, bitrate=bitrate, **kw))
    return get_media_info(str(out))


def _pictures(path):
    """[(second, size, is a full picture)] of the video stream."""
    rows = _out('ffprobe', '-v', 'error', '-select_streams', 'v:0', '-show_entries',
                'packet=pts_time,size,flags', '-of', 'csv=p=0', str(path)).split()
    return [(float(t), int(size), 'K' in flags) for t, size, flags in
            (r.strip(',').split(',')[:3] for r in rows)]


def test_the_picture_costs_bits_only_once_every_half_minute(tmp_path, cover):
    _video([_song(tmp_path / 'a.mp3')], cover, tmp_path / 'v.mp4')
    pictures = _pictures(tmp_path / 'v.mp4')
    assert [t for t, _, full in pictures if full] == [0, 30, 60]
    full = sum(size for _, size, f in pictures if f)
    assert sum(size for _, size, f in pictures if not f) < full * 0.05


def test_the_last_picture_looks_like_the_first(tmp_path, cover):
    _video([_song(tmp_path / 'a.mp3', 35)], cover, tmp_path / 'v.mp4')
    for n, at in enumerate(('0', '29')):
        _out('ffmpeg', '-v', 'error', '-y', '-ss', at, '-i', str(tmp_path / 'v.mp4'),
             '-frames:v', '1', str(tmp_path / f'{n}.png'))
    said = subprocess.run(['ffmpeg', '-i', str(tmp_path / '0.png'), '-i', str(tmp_path / '1.png'),
                           '-lavfi', 'ssim', '-f', 'null', '-'], capture_output=True, text=True).stderr
    assert float(re.search(r'All:([\d.]+)', said).group(1)) > 0.99


@pytest.mark.parametrize('source,asked,keep,expected', [
    ('128k', '320', True, 'mp3'), ('320k', '320', True, 'mp3'), ('128k', 'original', True, 'mp3'),
    ('320k', '128', True, 'aac'),       # bigger than what was asked for
    ('128k', '320', False, 'aac')])
def test_an_mp3_goes_into_the_mp4_untouched(tmp_path, cover, monkeypatch, source, asked, keep, expected):
    monkeypatch.setattr(settings, 'COVER_KEEP_MP3', keep)
    song = _song(tmp_path / 'a.mp3', 8, source)
    info = _video([song], cover, tmp_path / 'v.mp4', asked)
    assert info['acodec'] == expected and abs(info['duration'] - 8) < 0.2
    if expected == 'mp3':
        # The same bytes, short of at most the last frame (a fortieth of a second).
        sound = []
        for f in (song, tmp_path / 'v.mp4'):
            _out('ffmpeg', '-v', 'error', '-y', '-i', str(f), '-map', '0:a', '-c', 'copy',
                 '-write_xing', '0', '-id3v2_version', '0', str(tmp_path / 'x.mp3'))
            sound.append((tmp_path / 'x.mp3').read_bytes())
        assert sound[0].startswith(sound[1]) and len(sound[0]) - len(sound[1]) < 2200


def test_tags_and_chapters_work_with_an_mp3_inside(tmp_path, cover):
    songs = [_song(tmp_path / f'{n}.mp3', 6) for n in 'ab']
    out = tmp_path / 'v.mp4'
    assert _video(songs, cover, out, add_chapters=True)['acodec'] == 'mp3'
    write_tags(str(out), title='Both', artist='A', album='', year='', genre='', cover_path=cover)
    assert read_title(str(out)) == 'Both'
    assert len(get_media_chapters(str(out))) == 2
    assert _out('ffmpeg', '-v', 'error', '-i', str(out), '-f', 'null', '-') == ''


# ── many at once ──────────────────────────────────────────────────────────────

@pytest.fixture
def queue(monkeypatch):
    monkeypatch.setattr(queue_manager, '_dl_semaphore', None)
    monkeypatch.setattr(queue_manager, '_song_semaphore', None)
    monkeypatch.setattr(discography, '_busy_until', 0.0)


def _job(platform, album=False):
    return {'metadata': {'platform': platform, 'is_playlist': album}}


def test_songs_do_not_wait_behind_albums(queue):
    async def go():
        for _ in range(settings.MAX_CONCURRENT_DOWNLOADS):
            await queue_manager._take_slot(_job('bandcamp', album=True))
        for n in range(settings.MAX_CONCURRENT_SONGS):
            await asyncio.wait_for(queue_manager._take_slot(_job('soundcloud' if n % 2 else 'bandcamp')), 1)
        for full in (_job('bandcamp'), _job('youtube'), _job('spotify'), _job('soundcloud', True), {}):
            with pytest.raises(asyncio.TimeoutError):
                await asyncio.wait_for(queue_manager._take_slot(full), 0.02)
    asyncio.run(go())


def test_a_refusal_holds_back_bandcamp_only(queue, monkeypatch):
    waits, real = [], asyncio.sleep

    async def sleep(seconds):
        waits.append(seconds)
        monkeypatch.setattr(discography, '_busy_until', 0.0)
        await real(0)
    discography.note_refusal()
    monkeypatch.setattr(queue_manager.asyncio, 'sleep', sleep)

    async def go():
        await queue_manager._take_slot(_job('youtube'))
        assert not waits
        slots = await queue_manager._take_slot(_job('bandcamp'))
        assert slots._value == settings.MAX_CONCURRENT_SONGS - 1
    asyncio.run(go())
    assert len(waits) == 1 and 290 < waits[0] < 310


def test_a_refused_download_waits_before_asking_again(queue, monkeypatch):
    said, waits = [], []

    async def sleep(seconds):
        waits.append(seconds)

    async def say(pct, message='', **_):
        said.append((pct, message))
    monkeypatch.setattr(downloader.asyncio, 'sleep', sleep)
    asyncio.run(downloader.wait_for_bandcamp(say))
    assert waits[0] >= 300 and discography.busy_left() > 290
    assert said[0][0] is None and '5 minutes' in said[0][1]


def test_albums_share_the_places_for_making_videos(monkeypatch):
    monkeypatch.setattr(downloader, '_parallel_renders', lambda: 2)

    async def go():
        assert downloader._render_slots() is downloader._render_slots()
        return downloader._render_slots()
    assert asyncio.run(go()) is not asyncio.run(go())   # a loop's own, never a closed one's


# ── what the page starts with ─────────────────────────────────────────────────

def test_page_and_server_start_with_the_same_choices():
    script = (ROOT / 'frontend/app.js').read_text()
    start = script[script.index('const prefs = {'):script.index('(function loadPrefs')]
    picked = CoverSettings()
    for key in ('ratio', 'resolution', 'background', 'blur'):
        value = re.search(rf"\b{key}: '?([^',]+)'?,", start).group(1)
        assert value == str(getattr(picked, key)) == str(getattr(CoverPreviewRequest(), key))
    assert (picked.ratio, picked.resolution, picked.blur) == ('16:9', 'high', 20)
    page = (ROOT / 'frontend/index.html').read_text()
    assert re.findall(r'class="(?:ratio|res)-pill active" data-\w+="([^"]+)"', page) == ['16:9', 'high']
