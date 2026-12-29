"""Every song carries the band that made it, also on an album several bands share."""
import asyncio
import html
import json
import subprocess

import pytest
from yt_dlp.extractor.bandcamp import BandcampBaseIE

from backend import downloader, metadata_handler
from backend.utils import site_reads
from backend.utils.edits import apply_edits, apply_edits_to_files
from backend.utils.site_reads import song_name

ALBUM = 'https://label.bandcamp.com/album/split'
SONGS = [('Kommit', 'Kommit - Hate Machine'), (None, 'Overdose'), (None, 'Stigmata - Requiem')]


def _page(numbers, free=False):
    one = len(numbers) == 1
    tralbum = {
        'artist': 'CØL', 'art_id': 42,
        'freeDownloadPage': 'https://bandcamp.com/download?x' if free else None,
        'current': {'title': 'Swell (Split)', 'publish_date': '01 Jan 2020 00:00:00 GMT',
                    'artist': SONGS[numbers[0] - 1][0] if one else None},
        'trackinfo': [{'track_id': n, 'title': SONGS[n - 1][1], 'artist': SONGS[n - 1][0],
                       'track_num': n, 'duration': 61.5, 'title_link': f'/track/song-{n}',
                       'file': {'mp3-128': f'https://t4.bcbits.com/stream/{n}'}} for n in numbers],
    }
    embed = {'artist': 'CØL', 'album_title': 'Swell (Split)'}
    return (f'<title>x</title><script data-tralbum="{html.escape(json.dumps(tralbum))}" '
            f'data-embed="{html.escape(json.dumps(embed))}"></script>')


def _tags(path):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_format', '-of', 'json', str(path)],
                         capture_output=True, text=True).stdout
    return {k.lower(): v for k, v in json.loads(out)['format'].get('tags', {}).items()}


@pytest.mark.parametrize('name, artist, expected', [
    ('Kommit - Hate Machine', 'Kommit', 'Hate Machine'),
    ('CØL, Thoughtless Mind - Hot Breath', 'CØL, Thoughtless Mind', 'Hot Breath'),
    ('Stigmata - Requiem', 'CØL', 'Stigmata - Requiem'),
    ('Kommitment - Song', 'Kommit', 'Kommitment - Song'),
    ('Kommit - ', 'Kommit', 'Kommit - '),
    ('Song', '', 'Song'), (None, 'Kommit', None),
])
def test_the_band_leaves_the_name(name, artist, expected):
    assert song_name(name, artist) == expected


@pytest.mark.parametrize('free', [False, True])
def test_a_split_names_the_band_of_every_song(monkeypatch, free):
    def page(self, url, *a, **k):
        if '/track/' in url:
            return _page([int(url.rsplit('-', 1)[1])])
        return _page([1, 2, 3], free=free)
    monkeypatch.setattr(BandcampBaseIE, '_download_webpage', page)
    monkeypatch.setattr(metadata_handler.metadata_cache, 'set', lambda *a, **k: None)
    site_reads.forget_reads()
    try:
        meta = asyncio.run(metadata_handler.extract_metadata(ALBUM, force_refresh=True))
    finally:
        site_reads.forget_reads()
    # The first song is by a guest; the album isn't.
    assert meta['artist'] == 'CØL'
    assert [(t['artist'], t['title']) for t in meta['tracks']] == [
        ('Kommit', 'Hate Machine'), ('CØL', 'Overdose'), ('CØL', 'Stigmata - Requiem')]


@pytest.mark.parametrize('track, platform, expected', [
    ({'artist': 'Kommit', 'credited': True}, 'bandcamp', 'Kommit'),
    ({'artist': 'Some Channel', 'credited': False}, 'youtube', 'Band'),
    ({'artist': 'Guest'}, 'spotify', 'Guest'),
    ({'artist': '', 'credited': True}, 'bandcamp', 'Band'),
    ({}, 'bandcamp', 'Band'),
])
def test_an_uploader_is_not_the_artist(track, platform, expected):
    assert downloader._song_artist(track, {'artist': 'Band', 'platform': platform}) == expected


def test_changing_the_year_leaves_the_bands_alone(tmp_path):
    f = tmp_path / '001 - Hate Machine.mp3'
    subprocess.run(['ffmpeg', '-v', 'error', '-f', 'lavfi', '-i', 'sine=duration=1',
                    '-metadata', 'artist=Kommit', str(f)], check=True)
    meta = {'is_playlist': True, 'artist': 'CØL', 'album': 'Swell (Split)',
            'tracks': [{'index': 1, 'title': 'Hate Machine', 'artist': 'Kommit'}]}
    edits = {'year': '2026'}
    apply_edits_to_files({'file_path': str(tmp_path)}, apply_edits(meta, edits), edits, 'audio')
    tags = _tags(f)
    assert (tags['artist'], tags['album_artist']) == ('Kommit', 'CØL')


def test_a_cover_video_carries_the_band_of_its_song(tmp_path, monkeypatch):
    """What goes into the file, not only what the page shows."""
    class Site:
        def __init__(self, opts):
            self.opts = opts

        def __enter__(self):
            return self

        def __exit__(self, *_):
            pass

        def download(self, _):
            folder = downloader.Path(self.opts['outtmpl']).parent
            subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i', 'color=s=64x64',
                            '-frames:v', '1', str(folder / 'cover.jpg')], check=True)
            for name in ('001 - Kommit - Hate Machine.mp3', '002 - CØL - Overdose.mp3'):
                subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                                'sine=duration=1', str(folder / name)], check=True)

    monkeypatch.setattr(downloader, 'new_ydl', Site)
    monkeypatch.setattr(downloader, '_parallel_tracks', lambda *_: 1)
    monkeypatch.setattr(downloader.settings, 'UPLOAD_FOLDER', str(tmp_path))
    meta = {'is_playlist': True, 'platform': 'bandcamp', 'artist': 'CØL', 'album': 'Swell (Split)',
            'title': 'Swell (Split)', 'track_count': 2, 'tracks': [
                {'index': 1, 'title': 'Hate Machine', 'artist': 'Kommit', 'credited': True},
                {'index': 2, 'title': 'Overdose', 'artist': 'CØL', 'credited': True}]}
    done = asyncio.run(downloader.download_playlist(
        ALBUM, 'cover_audio', 'mp4', '320', meta))
    found = [_tags(f) for f in sorted(downloader.Path(done['file_path']).glob('*.mp4'))]
    assert [(t['artist'], t['title'], t['album_artist']) for t in found] == [
        ('Kommit', 'Hate Machine', 'CØL'), ('CØL', 'Overdose', 'CØL')]
    assert [t['track'] for t in found] == ['1/2', '2/2']
