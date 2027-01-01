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


def _label_client(monkeypatch, found):
    from fastapi.testclient import TestClient
    from backend import app as app_module

    async def listing(url, *a, **k):
        return found

    async def meta(url):
        return {'artist': 'Ann'}

    async def queued(job):
        queued.urls.append(job['url'])
        return f'id{len(queued.urls)}'
    queued.urls = []
    monkeypatch.setattr(discography, 'resolve_discography', listing)
    monkeypatch.setattr(app_module, 'extract_metadata', meta)
    monkeypatch.setattr(app_module, 'enqueue_download', queued)
    app_module._rl_store.clear()
    return TestClient(app_module.app), queued.urls


_LABEL = {'owner': 'Label', 'albums': [
    {'url': 'https://band.bandcamp.com/album/own', 'title': 'Own'},
    {'url': 'https://band.bandcamp.com/album/ann', 'title': 'A', 'by': 'Ann'},
    {'url': 'https://band.bandcamp.com/album/bob', 'title': 'B', 'by': 'Bob'}]}


def test_the_list_marks_what_is_by_others(monkeypatch):
    client, _ = _label_client(monkeypatch, _LABEL)

    def others(url):
        r = client.post('/api/discography', json={'url': url}).json()
        return [a['title'] for a in r['albums'] if a.get('other')]
    assert others('https://band.bandcamp.com/music') == ['A', 'B']
    assert others('https://band.bandcamp.com/album/ann') == ['B']


def test_everything_by_a_label_is_only_its_own(monkeypatch):
    client, urls = _label_client(monkeypatch, _LABEL)
    body = {'url': 'https://band.bandcamp.com/music', 'download_type': 'audio', 'format': 'mp3'}
    assert client.post('/api/discography/download', json=body).status_code == 200
    assert urls == ['https://band.bandcamp.com/album/own']
    # What was ticked is what is downloaded.
    client.post('/api/discography/download', json={**body, 'albums': [{'url': _LABEL['albums'][2]['url']}]})
    assert urls[1:] == ['https://band.bandcamp.com/album/bob']


def test_everything_by_an_artist_needs_a_page_that_says_who_made_what(monkeypatch):
    client, urls = _label_client(monkeypatch, {**_LABEL, 'unsure': True})
    r = client.post('/api/discography/download', json={
        'url': 'https://band.bandcamp.com/music', 'download_type': 'audio', 'format': 'mp3'})
    assert (r.status_code, urls) == (502, [])
