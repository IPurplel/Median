"""A band's front page opens its first album instead of reading all of them."""
import asyncio
import urllib.error
import urllib.request

from backend import discography, metadata_handler as mh
from backend.utils.lyrics_fetcher import _find_youtube_link


def _open(monkeypatch, albums, broken=(), error='unreadable'):
    async def listing(url, *a, **k):
        return {'albums': [{'url': u, 'title': 'x'} for u in albums]}
    monkeypatch.setattr(discography, 'resolve_discography', listing)
    real, opened = mh._do_extract, []

    async def extract(url):
        if '/album/' in url:
            opened.append(url)
            if url in broken:
                return {'error': error}
            return {'title': 'First', 'is_playlist': True}
        return await real(url)
    monkeypatch.setattr(mh, '_do_extract', extract)
    monkeypatch.setattr(mh.metadata_cache, 'get', lambda *a: None)
    monkeypatch.setattr(mh.metadata_cache, 'set', lambda *a, **k: None)
    return asyncio.run(extract('https://band.bandcamp.com/music')), opened


def test_only_the_first_album_is_read(monkeypatch):
    urls = [f'https://band.bandcamp.com/album/{n}' for n in 'abc']
    meta, opened = _open(monkeypatch, urls)
    assert meta['use_url'] == urls[0] and opened == urls[:1]


def test_a_release_that_cannot_be_read_does_not_hide_the_others(monkeypatch):
    urls = [f'https://band.bandcamp.com/album/{n}' for n in 'abcd']
    meta, opened = _open(monkeypatch, urls, broken=urls[:1])
    assert meta['use_url'] == urls[1] and opened == urls[:2]


def test_no_more_releases_are_tried_when_bandcamp_refuses(monkeypatch):
    urls = [f'https://band.bandcamp.com/album/{n}' for n in 'abcd']
    meta, opened = _open(monkeypatch, urls, broken=urls, error='HTTP Error 429: Too Many Requests')
    assert '429' in meta['error'] and opened == urls[:1]


def test_a_label_is_listed_by_its_own_page(monkeypatch):
    """Its first release can be on the page of one of its bands."""
    meta, _ = _open(monkeypatch, ['https://signed.bandcamp.com/album/x'])
    assert meta['artist_page'] == 'https://band.bandcamp.com/music'


def test_a_refusal_is_not_an_artist_without_albums(monkeypatch):
    asked = []

    def refuse(req, timeout=0):
        asked.append(req.full_url)
        raise urllib.error.HTTPError(req.full_url, 429, 'Too Many Requests', {}, None)

    async def nothing(*a, **k):
        raise AssertionError('asked again while refused')
    monkeypatch.setattr(urllib.request, 'urlopen', refuse)
    monkeypatch.setattr(discography, '_flat_entries', nothing)
    monkeypatch.setattr(discography, '_busy_until', 0.0)
    monkeypatch.setattr(discography.metadata_cache, 'get', lambda *a: None)
    for band in ('one', 'two'):
        meta = asyncio.run(mh._do_extract(f'https://{band}.bandcamp.com/music'))
        assert 'refusing requests' in meta['error']
    # The second wasn't even tried.
    assert asked == ['https://one.bandcamp.com/music']


def test_the_list_of_releases_says_bandcamp_refuses(monkeypatch):
    from fastapi.testclient import TestClient

    from backend import app as app_module

    async def refuse(*a, **k):
        raise discography.SiteBusy()

    async def meta(*a, **k):
        return {}
    monkeypatch.setattr(discography, 'resolve_discography', refuse)
    monkeypatch.setattr(app_module, 'extract_metadata', meta)
    answer = TestClient(app_module.app).post(
        '/api/discography', json={'url': 'https://band.bandcamp.com/music'})
    assert answer.status_code == 429 and 'refusing requests' in answer.json()['detail']


def test_a_page_without_albums_says_what_to_do(monkeypatch):
    assert 'one album or song' in _open(monkeypatch, [])[0]['error']


def test_a_link_drawn_into_the_header_picture_is_found():
    page = ('<map name="m"><area shape="rect" href="https://facebook.com/x">'
            '<area shape="rect" href="https://www.youtube.com/@band"></map>')
    assert _find_youtube_link(page) == 'https://www.youtube.com/@band'
