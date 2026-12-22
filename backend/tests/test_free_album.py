"""An album given away as one file replaces its 128 kbps streams."""
import html
import io
import json
import shutil
import subprocess
import zipfile

import pytest

from backend.utils import free_album, site_reads
from backend.utils.ydl_opts_builder import new_ydl
from backend.tests.test_site_reads import ALBUM, SONG, _page

pytestmark = pytest.mark.skipif(not shutil.which('ffmpeg'), reason='needs ffmpeg')
WANT = 'bestaudio[format_id=mp3-320]/bestaudio/best'


@pytest.fixture
def site(monkeypatch, tmp_path):
    """Answers for the pages and the file. Songs 2 and 1 are in it, 3 isn't."""
    packed = io.BytesIO()
    with zipfile.ZipFile(packed, 'w') as z:
        for n in (2, 1):
            subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'sine=f={n}00:d=1', '-b:a', '320k',
                            '-metadata', f'track={n}/3', str(tmp_path / f'{n}.mp3')], check=True)
            z.write(tmp_path / f'{n}.mp3', f'../../Band - Record - 0{n} x.mp3')
        z.writestr('cover.jpg', b'x')
    state = {'zip': packed.getvalue(), 'song_free': False, 'asked': []}
    blob = {'digital_items': [{'downloads': {'mp3-320': {'url': 'https://p.bandcamp.com/download/album?enc=mp3-320'}}}]}

    def text(ydl, url, accept=''):
        state['asked'].append(url)
        if '/statdownload/' in url:
            return ('if ( window.Downloads ) { Downloads.statResult( '
                    '{"result": "ok", "retry_url": "https://p.bandcamp.com/file"} ) };')
        if '/track/' in url:
            return _page([1], free=state['song_free'])
        if '/album/' in url:
            return _page([1, 2, 3], free=True)
        return f'<div data-blob="{html.escape(json.dumps(blob))}">'
    monkeypatch.setattr(free_album, '_text', text)
    monkeypatch.setattr(free_album, '_fetch', lambda ydl, url, target, *a: target.write_bytes(state['zip']))
    site_reads.forget_reads()
    yield state
    site_reads.forget_reads()


def _format(n):
    with new_ydl({'quiet': True}) as ydl:
        return ydl.get_info_extractor('Bandcamp').extract(f'{SONG}{n}')['formats'][0]


def test_its_songs_are_matched_by_number(site, tmp_path):
    folder = tmp_path / 'free'
    assert free_album.use_free_album(ALBUM, WANT, folder) == 2
    first, second = _format(1), _format(2)
    assert first['format_id'] == 'mp3-320' and first['url'].startswith('file://')
    assert (first['url'][-7:], second['url'][-7:]) == ('001.mp3', '000.mp3')
    assert sorted(f.name for f in folder.iterdir()) == ['000.mp3', '001.mp3']   # nothing outside it


def test_songs_that_are_free_themselves_go_side_by_side(site, tmp_path):
    site['song_free'] = True
    assert free_album.use_free_album(ALBUM, WANT, tmp_path / 'free') == 0
    assert site['asked'] == [ALBUM, f'{SONG}1']


def test_a_broken_file_falls_back_to_the_streams(site, tmp_path):
    site['zip'] = b'not a zip'
    assert free_album.use_free_album(ALBUM, WANT, tmp_path / 'free') is None


@pytest.mark.parametrize('reply', [
    '{"retry_url": "https://p/file"}',
    'if ( window.Downloads ) { Downloads.statResult( {"retry_url": "https://p/file"} ) };',
])
def test_both_replies_of_bandcamp_are_read(reply):
    assert free_album._answer(reply) == {'retry_url': 'https://p/file'}


@pytest.mark.parametrize('ext', ['m4a', 'mp3', 'flac'])
def test_songs_that_carry_a_cover_can_be_merged(tmp_path, ext):
    """Bandcamp's own files do, unlike its streams."""
    import asyncio
    from PIL import Image
    from backend.concatenation_engine import concatenate_audio, create_cover_audio_video
    from backend.utils.ffmpeg_handler import get_media_info

    Image.new('RGB', (64, 64), 'red').save(tmp_path / 'c.jpg')
    songs = []
    for n in (1, 2):
        songs.append(str(tmp_path / f'{n}.{ext}'))
        subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', f'sine=f={n}00:d=3', '-i', str(tmp_path / 'c.jpg'),
                        '-map', '0', '-map', '1', '-c:v', 'mjpeg', '-disposition:v', 'attached_pic', songs[-1]], check=True)
    meta = [{'title': f'S{n}', 'duration': 3} for n in (1, 2)]
    merged, video = str(tmp_path / f'all.{ext}'), str(tmp_path / 'all.mp4')
    assert asyncio.run(concatenate_audio(songs, merged, meta))
    assert asyncio.run(create_cover_audio_video(songs, str(tmp_path / 'c.jpg'), video, meta, bitrate='320'))
    for made in (merged, video):
        assert abs(get_media_info(made)['duration'] - 6) < 0.3
