"""A finished job is what was asked for, and what was chosen can be repeated."""
import asyncio
import json
import shutil
import subprocess
import threading
import time

import pytest
from PIL import Image

from backend import downloader, image_processor, queue_manager
from backend.app import DownloadRequest, _downloaded_before, _use_cover_video
from backend.db_models import get_db
from backend.downloader import NOT_A_VIDEO, _parallel_tracks, verify_delivery
from backend.metadata_handler import _predict_outputs
from backend.utils.validators import link_key
from backend.utils.ydl_opts_builder import get_ydl_opts

needs_ffmpeg = pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs ffmpeg')


# ── never an MP3 in place of a video ──────────────────────────────────────────

@needs_ffmpeg
def test_audio_in_a_video_container_is_not_accepted_as_a_video(tmp_path):
    fake = tmp_path / 'x.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=d=1', str(fake)], check=True)
    with pytest.raises(RuntimeError, match=NOT_A_VIDEO):
        verify_delivery({'file_path': str(fake)}, 'video', 'mp4')
    assert not fake.exists()


def test_mp3_is_not_accepted_as_a_video(tmp_path):
    (tmp_path / '001 - a.mp3').write_bytes(b'x')
    with pytest.raises(RuntimeError, match=NOT_A_VIDEO):
        verify_delivery({'file_path': str(tmp_path)}, 'cover_audio', 'mp4')


@pytest.mark.parametrize('platform,expected', [
    ('soundcloud', 'cover_audio'), ('bandcamp', 'cover_audio'),
    ('youtube', 'video'), ('spotify', 'video')])
def test_video_from_a_site_without_videos_uses_the_cover(platform, expected):
    req = DownloadRequest(url='https://x', download_type='video', format='mkv')
    _use_cover_video(req, platform)
    assert (req.download_type, req.format) == (expected, 'mkv')
    if expected == 'cover_audio':
        assert req.cover_settings.output_format == 'mkv'


# ── resolution ────────────────────────────────────────────────────────────────

def _video(h, codec, ext, w=None):
    return {'format_id': f'{h}{codec}', 'url': 'x', 'ext': ext, 'protocol': 'https', 'acodec': 'none',
            'vcodec': codec, 'width': w or h * 16 // 9, 'height': h, 'fps': 30, 'tbr': h}


FORMATS = [
    {'format_id': '140', 'url': 'x', 'ext': 'm4a', 'protocol': 'https', 'vcodec': 'none',
     'acodec': 'mp4a.40.2', 'abr': 129, 'tbr': 129},
    {'format_id': '251', 'url': 'x', 'ext': 'webm', 'protocol': 'https', 'vcodec': 'none',
     'acodec': 'opus', 'abr': 140, 'tbr': 140},
    _video(720, 'avc1', 'mp4'), _video(1080, 'avc1', 'mp4'), _video(1080, 'av01', 'mp4'),
    _video(1080, 'vp9', 'webm'), _video(2160, 'vp9', 'webm'), _video(2160, 'av01', 'mp4'),
]


def test_only_existing_resolutions_and_the_right_stream_for_each():
    out = _predict_outputs({'formats': FORMATS, 'duration': 100})
    assert {k.split(':')[2] for k in out if k.startswith('video:')} == {'2160', '1080', '720'}
    assert (out['video:mp4:1080']['height'], out['video:mp4:1080']['vcodec']) == (1080, 'avc1')
    assert (out['video:mp4:2160']['height'], out['video:mp4:2160']['vcodec']) == (2160, 'av01')
    assert out['video:mkv:720']['height'] == 720
    assert out['video:webm:1080']['vcodec'] == 'vp9'


def test_default_resolution_is_1080():
    assert 'res:1080' in get_ydl_opts('video', 'mkv', '', 'x')['format_sort']


# ── covers ────────────────────────────────────────────────────────────────────

def _render(tmp_path, size, ratio, resolution, **kw):
    src = tmp_path / 'c.png'
    img = Image.new('RGB', size, (200, 30, 40))
    img.paste((20, 20, 20), (0, 0, size[0] // 3, size[1]))
    img.save(src)
    out = asyncio.run(image_processor.process_cover_image(
        str(src), ratio, resolution, use_cache=False, **kw))
    return Image.open(out).convert('RGB')


@pytest.mark.parametrize('ratio,resolution,expected', [
    ('16:9', 'original', (1138, 640)), ('1:1', 'high', (640, 640)),
    ('16:9', 'high', (1138, 640)), ('original', 'high', (640, 640)),
    ('16:9', 'low', (854, 480)),
])
def test_cover_is_never_enlarged(tmp_path, ratio, resolution, expected):
    assert _render(tmp_path, (640, 640), ratio, resolution).size == expected


def test_background_color_comes_from_the_cover(tmp_path):
    img = _render(tmp_path, (640, 640), '16:9', 'original', background='color')
    r, g, b = img.getpixel((5, 5))
    assert abs(r - 200) < 8 and abs(g - 30) < 8 and abs(b - 40) < 8
    assert img.getpixel((5, 600)) == img.getpixel((5, 5))


def test_blur_strength_changes_the_render_and_its_cache_key(tmp_path):
    soft = _render(tmp_path, (640, 640), '16:9', 'original', blur=100)
    crisp = _render(tmp_path, (640, 640), '16:9', 'original', blur=5)
    assert soft.tobytes() != crisp.tobytes()
    src = str(tmp_path / 'c.png')
    assert (image_processor.get_cache_key(src, '16:9', 'high', 'blur', 5)
            != image_processor.get_cache_key(src, '16:9', 'high', 'blur', 100))


# ── several songs at a time ─────────────────────────────────────────────────────

def test_how_many_songs_download_side_by_side():
    assert _parallel_tracks('soundcloud') == _parallel_tracks('bandcamp') == 8
    assert _parallel_tracks('youtube') == _parallel_tracks('spotify') == 5


class _FakeYDL:
    lock = threading.Lock()
    running = most = 0
    refuse = set()

    def __init__(self, opts):
        self.opts = opts

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def download(self, urls):
        cls = _FakeYDL
        for n in [int(x) for x in self.opts['playlist_items'].split(',')]:
            with cls.lock:
                cls.running += 1
                cls.most = max(cls.most, cls.running)
            time.sleep(0.02)
            with cls.lock:
                cls.running -= 1
                refused = n in cls.refuse
                cls.refuse.discard(n)
            if refused:
                self.opts['logger'].error('HTTP Error 429: Too Many Requests')
                continue
            path = self.opts['outtmpl'].replace('%(playlist_index,autonumber)03d', f'{n:03d}')
            path = path.replace('%(title)s', f'Song {n}').replace('%(ext)s', 'mp3')
            open(path, 'wb').close()
            for hook in self.opts['progress_hooks']:
                hook({'status': 'finished', 'info_dict': {'playlist_index': n}})


@pytest.mark.parametrize('refuse', [set(), {2, 5}])
def test_album_side_by_side_keeps_numbers_and_retries_refusals(monkeypatch, tmp_path, refuse):
    monkeypatch.setattr(downloader, 'new_ydl', _FakeYDL)
    monkeypatch.setattr(downloader.settings, 'UPLOAD_FOLDER', str(tmp_path))
    real_sleep = asyncio.sleep
    monkeypatch.setattr(downloader.asyncio, 'sleep', lambda s: real_sleep(0))
    _FakeYDL.most, _FakeYDL.refuse = 0, set(refuse)
    meta = {'is_playlist': True, 'platform': 'soundcloud', 'artist': 'A', 'album': 'B', 'track_count': 7,
            'tracks': [{'index': n, 'title': f'Song {n}', 'duration': 10} for n in range(1, 8)]}
    result = asyncio.run(downloader.download_playlist('https://x', 'audio', 'mp3', '320', meta))
    from pathlib import Path
    names = sorted(f.name for f in Path(result['file_path']).glob('*.mp3'))
    assert names == [f'{n:03d} - Song {n}.mp3' for n in range(1, 8)]
    assert 1 < _FakeYDL.most <= 8


# ── downloaded before, and retry ──────────────────────────────────────────────

@pytest.mark.parametrize('a,b', [
    ('https://youtu.be/abc?si=x', 'https://www.youtube.com/watch?v=abc&t=10s'),
    ('https://music.youtube.com/watch?v=abc&list=RD1', 'https://youtube.com/watch?v=abc'),
    ('https://soundcloud.com/a/b?utm_source=c', 'https://m.soundcloud.com/a/b/'),
])
def test_one_link_written_two_ways(a, b):
    assert link_key(a) == link_key(b)


def test_different_links_stay_different():
    assert link_key('https://youtube.com/watch?v=abc') != link_key('https://youtube.com/watch?v=abd')
    assert (link_key('https://youtube.com/playlist?list=A')
            != link_key('https://youtube.com/playlist?list=B'))


@pytest.fixture
def db_env(tmp_path, monkeypatch):
    from backend import db_models
    monkeypatch.setattr(db_models.settings, 'DATABASE_PATH', str(tmp_path / 'm.db'), raising=False)
    db_models.init_db()
    return tmp_path


def test_downloaded_before(db_env):
    assert _downloaded_before('https://soundcloud.com/a/b') is None
    db = get_db()
    db.execute("INSERT INTO history (download_id, url, format) VALUES ('d', 'https://soundcloud.com/a/b?si=1', 'mp4')")
    db.commit()
    db.close()
    before = _downloaded_before('https://soundcloud.com/a/b')
    assert before['format'] == 'mp4' and before['download_id'] is None


def test_retry_repeats_the_same_options_once(db_env, monkeypatch):
    started = []

    async def fake(download_id, params):
        started.append(params)
    monkeypatch.setattr(queue_manager, 'process_download', fake)
    params = {'url': 'https://soundcloud.com/a/b', 'download_type': 'cover_audio', 'format': 'mkv',
              'bitrate': '256', 'quality': '1080', 'cover_settings': {'ratio': '16:9', 'blur': 80},
              'metadata': {'title': 'T', 'artist': 'A', 'platform': 'soundcloud'}}

    async def run():
        first = await queue_manager.enqueue_download(params)
        assert await queue_manager.retry_download(first) is None   # still running
        db = get_db()
        db.execute("UPDATE downloads SET status = 'error' WHERE id = ?", (first,))
        db.commit()
        db.close()
        again = await queue_manager.retry_download(first)
        assert again['download_id'] != first
        assert await queue_manager.retry_download(first) is None   # already retried
        await asyncio.sleep(0)
    asyncio.run(run())
    assert started[1] == json.loads(json.dumps(params))


def _tone(path, *extra, seconds=3, rate=44100, channels=2):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                    f'sine=frequency=330:duration={seconds}:sample_rate={rate}',
                    '-ac', str(channels), *extra, str(path)], check=True)
    return str(path)


def _picture(path):
    from PIL import Image
    Image.new('RGB', (320, 320), (90, 60, 140)).save(path)
    return str(path)


def test_mono_song_becomes_a_webm_video(tmp_path):
    from backend.concatenation_engine import create_cover_audio_video
    from backend.utils.ffmpeg_handler import get_media_info
    out = tmp_path / 'v.webm'
    assert asyncio.run(create_cover_audio_video(
        [_tone(tmp_path / 'a.mp3', channels=1)], _picture(tmp_path / 'c.png'),
        str(out), [{'title': 'a', 'duration': 3}], bitrate='320'))
    assert get_media_info(str(out))['acodec'] == 'opus'


def test_crossfaded_mkv_is_not_saved_as_flac(tmp_path):
    from backend.concatenation_engine import create_cover_audio_video
    from backend.utils.ffmpeg_handler import get_media_info
    songs = [_tone(tmp_path / f'{n}.m4a', '-c:a', 'aac', seconds=5) for n in 'ab']
    out = tmp_path / 'v.mkv'
    assert asyncio.run(create_cover_audio_video(
        songs, _picture(tmp_path / 'c.png'), str(out),
        [{'title': n, 'duration': 5} for n in 'ab'],
        crossfade=True, crossfade_duration=1, bitrate='original'))
    assert get_media_info(str(out))['acodec'] == 'aac'


def test_mixed_songs_keep_the_chosen_bitrate(tmp_path):
    from backend.concatenation_engine import _merge_audio, _audio_signature
    from backend.utils.ffmpeg_handler import get_media_info
    songs = [_tone(tmp_path / 'a.mp3'), _tone(tmp_path / 'b.mp3'),
             _tone(tmp_path / 'c.mp3', channels=1, rate=22050)]
    out = str(tmp_path / 'all.mp3')
    assert asyncio.run(_merge_audio(songs, out, [], bitrate='128')) == 0.0
    assert int(_audio_signature(out)[1]) == 44100
    assert get_media_info(out)['abr'] <= 140


def test_cancelled_file_with_brackets_is_removed(tmp_path):
    from backend import downloader as d
    f = tmp_path / 'Band - Song [Live].mp4'
    f.write_bytes(b'x')
    d.remove_temp_entries([('stem', str(f))])
    assert not f.exists()


def test_a_spotify_cover_wins_over_the_video_frame(tmp_path, monkeypatch):
    """The sound comes from YouTube, so the picture beside it is a video frame."""
    import asyncio
    from backend import downloader as dl

    frame = tmp_path / 'frame.jpg'
    frame.write_bytes(b'frame')
    release = tmp_path / 'release.jpg'

    async def fetch(url, path):
        if url == 'gone':
            return None
        release.write_bytes(b'release')
        return str(release)

    monkeypatch.setattr(dl, 'download_cover_image', fetch)

    def pick(url, **kw):
        return asyncio.run(dl._resolve_cover_file(None, [str(frame)], url, str(release), **kw))

    assert pick('https://cover', release_first=True) == str(release)
    assert pick('gone', release_first=True) == str(frame)
    assert pick('https://cover') == str(frame)


@pytest.mark.parametrize('codec,got,asked,said', [
    ('mp3', 128, '320', True), ('mp3', 128, '192kbps', True), ('mp3', 192, '192', False),
    ('mp3', 128, 'original', False), ('aac', 128, '320', True), ('aac', 255, '320', False),
    ('flac', 900, '', False)])
def test_less_than_was_asked_for_is_said(codec, got, asked, said):
    note = downloader._low_source_note({'acodec': codec, 'abr': got}, asked)
    assert bool(note) == said and (not said or f'{got} kbps' in note)
