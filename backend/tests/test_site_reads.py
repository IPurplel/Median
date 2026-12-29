"""One read of a Bandcamp album page serves the check, the download and the lyrics."""
import asyncio
import html
import json

import pytest
from yt_dlp.extractor.bandcamp import BandcampBaseIE

from backend.utils import lyrics_fetcher, site_reads
from backend.utils.ydl_opts_builder import get_ydl_opts, new_ydl

ALBUM = 'https://band.bandcamp.com/album/record'
SONG = 'https://band.bandcamp.com/track/song-'
QUIET = {'quiet': True, 'no_warnings': True}


def _page(songs, free=False, lyrics=''):
    tralbum = {
        'artist': 'Band', 'art_id': 42, 'freeDownloadPage': 'https://bandcamp.com/download?x' if free else None,
        'current': {'title': 'Record', 'publish_date': '01 Jan 2020 00:00:00 GMT'},
        'trackinfo': [{'track_id': n, 'title': f'Song {n}', 'track_num': n, 'duration': 61.5,
                       'title_link': f'/track/song-{n}', 'has_lyrics': n == 2, 'lyrics': lyrics,
                       'file': {'mp3-128': f'https://t4.bcbits.com/stream/{n}'}} for n in songs],
    }
    return (f'<title>x</title><script data-tralbum="{html.escape(json.dumps(tralbum))}" '
            f'data-embed="{html.escape(json.dumps({"artist": "Band", "album_title": "Record"}))}"></script>'
            '<a class="tag" href="#">black metal</a>'
            '<ol id="band-links"><li><a href="https://www.youtube.com/@band">y</a></li></ol>')


@pytest.fixture
def site(monkeypatch):
    """Every page asked for, in order."""
    asked = []
    free = {'on': False}

    def page(url):
        asked.append(url)
        if '/track/' in url:
            return _page([int(url.rsplit('-', 1)[1])], lyrics='la la')
        return _page([1, 2, 3], free=free['on'])
    monkeypatch.setattr(BandcampBaseIE, '_download_webpage', lambda self, url, *a, **k: page(url))
    monkeypatch.setattr(lyrics_fetcher, '_fetch_page', page)
    site_reads.forget_reads()
    yield asked, free
    site_reads.forget_reads()


def _look(url=ALBUM):
    with new_ydl({**QUIET, 'skip_download': True}) as ydl:
        return ydl.extract_info(url, download=False)


def test_the_album_page_is_enough_for_every_song(site):
    asked, _ = site
    info = _look()
    assert asked == [ALBUM]
    first = info['entries'][0]
    assert (first['track'], first['artist'], first['album'], first['duration'], first['track_number'],
            first['tags'], first['thumbnail'], first['formats'][0]['abr']) == (
        'Song 1', 'Band', 'Record', 61.5, 1, ['black metal'],
        'https://f4.bcbits.com/img/a0000000042_10.jpg', 128)


def test_lyrics_open_only_the_songs_that_have_them(site):
    asked, _ = site
    _look()
    meta = {'is_playlist': True, 'url': ALBUM, 'tracks': [
        {'index': n, 'title': f'Song {n}', 'url': f'{SONG}{n}'} for n in (1, 2, 3)]}
    assert lyrics_fetcher.fetch_bandcamp_lyrics(meta) == [{'title': 'Song 2', 'lyrics': 'la la', 'number': 2}]
    assert lyrics_fetcher.fetch_bandcamp_youtube(meta) == 'https://www.youtube.com/@band'
    assert asked == [ALBUM, f'{SONG}2']


def test_a_failed_song_is_asked_for_anew(site):
    """The stream address from the album is used once; it may be what failed."""
    asked, _ = site
    _look()

    def fetch():
        with new_ydl(dict(QUIET)) as ydl:
            return ydl.extract_info(f'{SONG}1', download=False, process=False)
    fetch()
    assert asked == [ALBUM]
    fetch()
    assert asked == [ALBUM, f'{SONG}1']


def test_free_songs_still_open_their_own_page_to_download(site):
    """Only it leads to the full-quality files. Looking doesn't need it."""
    asked, free = site
    free['on'] = True
    assert _look()['entries'][1]['duration'] == 61.5
    assert asked == [ALBUM]
    with new_ydl(dict(QUIET)) as ydl:
        ydl.extract_info(f'{SONG}1', download=False, process=False)
    assert asked == [ALBUM, f'{SONG}1']


@pytest.mark.parametrize('kind,fmt,bitrate,want', [
    ('audio', 'mp3', '320', 'mp3-320'), ('audio', 'mp3', '128', 'mp3-320'), ('audio', 'flac', '', 'flac'),
    ('audio', 'aac', '320', 'mp3-320'), ('audio', 'mp3', 'original', 'flac'),
    ('cover_audio', 'mp4', '320', 'mp3-320'), ('cover_audio', 'mp4', 'original', 'flac'),
    ('cover_audio', 'mkv', '320', 'mp3-320'),
])
def test_free_files_are_taken_in_the_format_that_was_chosen(kind, fmt, bitrate, want):
    formats = [{'format_id': i, 'url': 'https://x/' + i, 'ext': e, 'acodec': i.split('-')[0], 'vcodec': 'none',
                'abr': r} for i, e, r in (('mp3-128', 'mp3', 128), ('aac-hi', 'm4a', None),
                                          ('mp3-320', 'mp3', None), ('flac', 'flac', None))]
    with new_ydl({**QUIET, 'format': get_ydl_opts(kind, fmt, bitrate, 'x')['format'], 'simulate': True}) as ydl:
        got = ydl.process_video_result({'id': '1', 'title': 't', 'formats': formats}, download=False)
    assert got['format_id'] == want


@pytest.mark.parametrize('fmt,bitrate,want', [('mp3', '320', 'mp3-320'), ('flac', '', 'flac'),
                                              ('mp3', 'original', 'flac')])
def test_only_the_chosen_free_file_is_asked_for(fmt, bitrate, want):
    asked = []

    class Site:
        _download_webpage = None

        def _download_json(self, url, video_id, note=None, *a, **k):
            asked.append(note)
            return {'retry_url': url} if len(asked) > 1 else None   # refused at first
    ie = Site()
    with new_ydl({**QUIET, 'format': get_ydl_opts('audio', fmt, bitrate, 'x')['format']}) as ydl:
        site_reads._read_pages_once(ie, site_reads.free_files(ydl.params['format'], True))
    got = [f for f in ('mp3-320', 'wav', 'falac', 'aac-hi', 'flac')
           if ie._download_json('https://x/statdownload/y', '1', f'Downloading {f} JSON')]
    assert got == [want] and asked == [f'Downloading {want} JSON'] * 2


def _release(genre, band='Band', page_of='Band'):
    about = {'@type': 'MusicAlbum', 'byArtist': {'name': band},
             'publisher': {'name': page_of, 'genre': genre and f'https://bandcamp.com/discover/{genre}'}}
    return f'<script type="application/ld+json">{json.dumps(about)}</script>'


@pytest.mark.parametrize('page, expected', [
    (_release('rock'), 'Rock'), (_release('hip-hop-rap'), 'Hip-Hop/Rap'),
    (_release('r-b-soul'), 'R&B/Soul'), (_release('rock', band='BAND'), 'Rock'),
    (_release('electronic', page_of='A Label'), ''), (_release(None), ''),
    ('<script type="application/ld+json">[]</script>', ''),
    ('<script type="application/ld+json">{oops</script>', ''), ('', ''), (None, ''),
])
def test_the_genre_a_band_chose(page, expected):
    assert site_reads.bandcamp_genre(page) == expected


@pytest.mark.parametrize('page_of, expected', [('Band', 'Rock'), ('A Label', 'black metal')])
@pytest.mark.parametrize('url', [ALBUM, f'{SONG}2'])
def test_the_chosen_genre_beats_the_first_tag(monkeypatch, url, page_of, expected):
    """The first tag was "edm" on a rock band's album."""
    from backend import metadata_handler
    about = _release('rock', page_of=page_of)
    monkeypatch.setattr(BandcampBaseIE, '_download_webpage',
                        lambda self, url, *a, **k: about + _page([2] if '/track/' in url else [1, 2, 3]))
    monkeypatch.setattr(metadata_handler.metadata_cache, 'set', lambda *a, **k: None)
    site_reads.forget_reads()
    try:
        meta = asyncio.run(metadata_handler.extract_metadata(url, force_refresh=True))
    finally:
        site_reads.forget_reads()
    assert (meta['genre'], meta['tags']) == (expected, ['black metal'])
    assert meta.get('track_number') == (2 if '/track/' in url else None)
