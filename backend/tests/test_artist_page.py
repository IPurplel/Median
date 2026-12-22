"""A band's front page opens its first album instead of reading all of them."""
import asyncio

from backend import discography, metadata_handler as mh
from backend.utils.lyrics_fetcher import _find_youtube_link


def _open(monkeypatch, albums):
    async def listing(url, *a, **k):
        return {'albums': [{'url': u, 'title': 'x'} for u in albums]}
    monkeypatch.setattr(discography, 'resolve_discography', listing)
    real, opened = mh._do_extract, []

    async def extract(url):
        if '/album/' in url:
            opened.append(url)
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


def test_a_page_without_albums_says_what_to_do(monkeypatch):
    assert 'one album or song' in _open(monkeypatch, [])[0]['error']


def test_a_link_drawn_into_the_header_picture_is_found():
    page = ('<map name="m"><area shape="rect" href="https://facebook.com/x">'
            '<area shape="rect" href="https://www.youtube.com/@band"></map>')
    assert _find_youtube_link(page) == 'https://www.youtube.com/@band'
