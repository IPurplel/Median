"""The artists a Bandcamp account follows, and their genres. No network."""
import asyncio
import html
import io
import json
import urllib.error

import pytest
from fastapi.testclient import TestClient

from backend import app as app_module, bandcamp_fan as fan, discography
from backend.db_models import get_db, init_db
from backend.utils.validators import validate_url


def _band(n, **extra):
    return {'band_id': n, 'image_id': 18288182, 'name': f'Band {n}', 'location': 'Portland, Oregon',
            'url_hints': {'subdomain': f'band{n}', 'custom_domain': None}, **extra}


def _page(**fan_data):
    blob = html.escape(json.dumps({'fan_data': fan_data or None}))
    return f'<div id="pagedata" data-blob="{blob}"></div>'


def _found(band_id, **extra):
    return {'type': 'b', 'id': band_id, 'name': 'Band', **extra}


class Bandcamp:
    """Stands in for the site, and counts what it was asked."""

    def __init__(self):
        self.page = _page(fan_id=7, following_bands_count=2)
        self.lists = [{'followeers': [_band(1), _band(2)], 'more_available': False}]
        self.search = {}     # searched name -> results, or an error to raise
        self.asked = []

    async def fetch(self, url, payload=None):
        self.asked.append(payload or url)
        if payload is None:
            answer = self.page
        elif 'search_text' in payload:
            answer = self.search[payload['search_text']]
            if isinstance(answer, list):
                answer = json.dumps({'auto': {'results': answer}})
        else:
            answer = json.dumps(self.lists.pop(0))
        if isinstance(answer, Exception):
            raise answer
        return answer


@pytest.fixture
def site(monkeypatch):
    init_db()
    db = get_db()
    db.execute("DELETE FROM metadata_cache WHERE url LIKE 'bandcamp-%'")
    db.commit()
    db.close()
    bandcamp = Bandcamp()
    monkeypatch.setattr(fan, '_fetch', bandcamp.fetch)
    monkeypatch.setattr(fan, '_PAUSE_BETWEEN', 0)
    monkeypatch.setattr(fan, '_paused_until', 0.0)
    app_module._rl_store.clear()
    return bandcamp


@pytest.fixture
def client():
    return TestClient(app_module.app)


def _follow(client, user='someone', **extra):
    return client.post('/api/bandcamp/following', json={'user': user, **extra})


def _genres(client, *ids, user='someone'):
    return client.post('/api/bandcamp/genres', json={'user': user, 'ids': list(ids)})


# ── The name ──────────────────────────────────────────────────────────────────

@pytest.mark.parametrize('text', [
    'some-one_1', ' @some-one_1 ', 'bandcamp.com/some-one_1', 'https://www.bandcamp.com/some-one_1/',
    'https://bandcamp.com/some-one_1/following/artists?x=y',
])
def test_every_way_to_write_a_name(text):
    assert fan.parse_fan(text) == 'some-one_1'


@pytest.mark.parametrize('text', [
    '', '@', '..', '.', 'a b', 'a?b', 'a%2fb', 'a\nb', 'نص', 'x' * 101, '../api', 'https://[',
    'bandcamp.com', 'bandcamp.com/', 'bandcamp.com/..', 'bandcamp.com/a b', 'example.com/someone',
    'https://bandcamp.com@example.com/someone', 'bandcamp.com.example.com/someone',
])
def test_anything_else_is_refused(text):
    with pytest.raises(fan.FanError) as e:
        fan.parse_fan(text)
    assert e.value.status == 400


def test_an_artist_link_says_what_to_do_with_it(client, site):
    r = _follow(client, 'https://band.bandcamp.com/music')
    assert r.status_code == 400 and "artist's link" in r.json()['detail']
    assert site.asked == []


# ── The list ──────────────────────────────────────────────────────────────────

def test_the_list(client, site):
    assert _follow(client).json() == {
        'user': 'someone', 'total': 2, 'truncated': False,
        'artists': [{'id': n, 'name': f'Band {n}', 'url': f'https://band{n}.bandcamp.com/music',
                     'location': 'Portland, Oregon', 'genre': None,
                     'image': 'https://f4.bcbits.com/img/0018288182_7.jpg'} for n in (1, 2)]}


def test_a_long_list_is_read_to_its_end(client, site):
    site.lists = [{'followeers': [_band(1)], 'more_available': True, 'last_token': '5:1'},
                  {'followeers': [_band(2)], 'more_available': False, 'last_token': '4:1'}]
    r = _follow(client).json()
    assert [a['id'] for a in r['artists']] == [1, 2] and not r['truncated']
    assert site.asked[2]['older_than_token'] == '5:1'


def test_a_list_that_never_ends_is_cut(client, site, monkeypatch):
    monkeypatch.setattr(fan, '_MAX_PAGES', 3)
    site.lists = [{'followeers': [_band(n)], 'more_available': True, 'last_token': f'{n}:1'}
                  for n in range(1, 9)]
    r = _follow(client).json()
    assert len(r['artists']) == 3 and r['truncated']


def test_a_token_that_does_not_move_stops_it(client, site):
    site.lists = [{'followeers': [_band(n)], 'more_available': True, 'last_token': '5:1'}
                  for n in range(1, 9)]
    r = _follow(client).json()
    assert len(r['artists']) == 2 and r['truncated']


def test_missing_and_strange_values(client, site):
    site.lists = [{'followeers': [
        _band(1, image_id=None, location=None),
        _band(2, url_hints=None), _band(3, url_hints={'subdomain': None}),
        _band(4, url_hints={'subdomain': 'evil.net/x?'}), _band(5, url_hints={'subdomain': 'a\n'}),
    ], 'more_available': False}]
    [only] = _follow(client).json()['artists']
    assert (only['id'], only['image'], only['location']) == (1, '', '')


@pytest.mark.parametrize('page,status', [
    (_page(), 404), ('<html>something else</html>', 502),
    ('<div id="pagedata" data-blob="{broken"></div>', 502),
    (fan.FanError(404, 'no account'), 404), (fan.FanError(429, 'wait'), 429),
])
def test_failures_are_told_apart_and_not_remembered(client, site, page, status):
    good, site.page = site.page, page
    r = _follow(client)
    assert r.status_code == status and isinstance(r.json()['detail'], str)
    site.page = good
    assert _follow(client).status_code == 200


def test_a_changed_list_is_a_502(client, site):
    site.lists = [{'error': True}]
    assert _follow(client).status_code == 502


def test_bandcamps_own_pages_are_no_accounts(client, site):
    assert _follow(client, 'bandcamp.com/discover').status_code == 404 and site.asked == []


def test_the_list_is_kept_until_refreshed(client, site):
    site.lists *= 2
    _follow(client)
    assert _follow(client, '@SomeOne').json()['total'] == 2
    assert len(site.asked) == 2
    _follow(client, refresh=True)
    assert len(site.asked) == 4


@pytest.mark.parametrize('code,payload,status', [
    (404, None, 404), (404, {}, 502), (429, None, 429), (429, {}, 429), (503, None, 502), (0, None, 502)])
def test_what_bandcamp_answers(monkeypatch, code, payload, status):
    def urlopen(req, timeout):
        raise urllib.error.HTTPError(req.full_url, code, '', {}, io.BytesIO()) if code else OSError()
    monkeypatch.setattr(fan.urllib.request, 'urlopen', urlopen)
    monkeypatch.setattr(fan, '_paused_until', 0.0)
    with pytest.raises(fan.FanError) as e:
        asyncio.run(fan._fetch('https://bandcamp.com/x', payload))
    assert e.value.status == status
    assert bool(fan._paused_until) == (status == 429)


# ── Genres ────────────────────────────────────────────────────────────────────

def test_genre_goes_by_id_and_is_asked_for_once(client, site):
    site.search['Band 1'] = [_found(9, genre_name='Metal'), {'type': 'a', 'id': 1, 'genre_name': 'Rock'},
                             _found(1, genre_name='Pop')]
    _follow(client)
    assert _genres(client, 1).json() == {'genres': {'1': 'Pop'}, 'paused': False}
    asked = len(site.asked)
    assert _genres(client, 1).json() == {'genres': {'1': 'Pop'}, 'paused': False}
    assert [a['genre'] for a in _follow(client).json()['artists']] == ['Pop', None]
    assert len(site.asked) == asked


@pytest.mark.parametrize('results,genre', [
    ([_found(1, tag_names=['indie', 'twee'])], 'indie'), ([_found(1, tag_names=[])], ''),
    ([_found(1, genre_name=None, tag_names=None)], ''), ([_found(9, genre_name='Metal')], ''), ([], ''),
])
def test_without_a_genre_name(client, site, results, genre):
    site.search['Band 1'] = results
    _follow(client)
    assert _genres(client, 1).json()['genres'] == {'1': genre}
    # Known to have none is not the same as never looked up.
    assert _follow(client).json()['artists'][0]['genre'] == genre
    db = get_db()
    ttl = db.execute("SELECT ttl FROM metadata_cache WHERE url = 'bandcamp-genre::1'").fetchone()[0]
    db.close()
    assert ttl == (90 if genre else 14) * 86400


def test_genres_outlive_the_daily_cleanup(client, site):
    site.search['Band 1'] = [_found(1, genre_name='Pop')]
    _follow(client)
    _genres(client, 1)

    def aged(days):
        db = get_db()
        db.execute("UPDATE metadata_cache SET cached_at = datetime('now', ?) "
                   "WHERE url = 'bandcamp-genre::1'", (f'-{days} days',))
        db.commit()
        db.close()
        fan.metadata_cache.cleanup_expired()
        return fan._known_genres()
    assert aged(89) == {1: 'Pop'}
    assert aged(91) == {}


def test_429_stops_every_lookup_for_a_while(client, site, monkeypatch):
    site.search = {'Band 1': [_found(1, genre_name='Pop')], 'Band 2': [_found(2, genre_name='Rock')]}
    _follow(client)
    _genres(client, 1)

    async def refused(url, payload=None):
        site.asked.append(payload)
        fan._paused_until = fan.time.monotonic() + fan._PAUSE_AFTER_429
        raise fan.FanError(429, 'wait')
    monkeypatch.setattr(fan, '_fetch', refused)
    assert _genres(client, 2, 1).json() == {'genres': {'1': 'Pop'}, 'paused': True}
    monkeypatch.setattr(fan, '_fetch', site.fetch)
    asked = len(site.asked)
    assert _genres(client, 1, 2).json() == {'genres': {'1': 'Pop'}, 'paused': True}
    assert len(site.asked) == asked
    monkeypatch.setattr(fan, '_paused_until', fan.time.monotonic() - 1)
    assert _genres(client, 2).json() == {'genres': {'2': 'Rock'}, 'paused': False}


def test_other_failures_are_left_out_and_tried_again(client, site):
    site.search = {'Band 1': fan.FanError(502, 'x'), 'Band 2': [_found(2, genre_name='Rock')]}
    _follow(client)
    assert _genres(client, 1, 2).json() == {'genres': {'2': 'Rock'}, 'paused': False}
    site.search['Band 1'] = [_found(1, genre_name='Pop')]
    assert _genres(client, 1).json()['genres'] == {'1': 'Pop'}


def test_genres_need_the_list_and_ignore_strangers(client, site):
    assert _genres(client, 1).status_code == 409
    _follow(client)
    asked = len(site.asked)
    assert _genres(client, 99).json() == {'genres': {}, 'paused': False}
    assert _genres(client, *range(13)).status_code == 400
    assert len(site.asked) == asked


def test_lookups_are_one_at_a_time_with_a_pause(client, site, monkeypatch):
    monkeypatch.setattr(fan, '_PAUSE_BETWEEN', 0.1)
    monkeypatch.setattr(fan, '_asking', asyncio.Lock())
    site.search = {'Band 1': [], 'Band 2': []}
    _follow(client)
    now, times = [0], []

    async def fetch(url, payload=None):
        now[0] += 1
        times.append((now[0], fan.time.monotonic()))
        await asyncio.sleep(0.02)
        now[0] -= 1
        return await site.fetch(url, payload)
    monkeypatch.setattr(fan, '_fetch', fetch)

    async def both():
        return await asyncio.gather(fan.genres('someone', [1, 2], lambda: False),
                                    fan.genres('someone', [2, 1], lambda: False))
    first, second = asyncio.run(both())
    assert first == second == {'genres': {'1': '', '2': ''}, 'paused': False}
    # Two requests for the four answers, never together.
    assert [n for n, _ in times] == [1, 1]
    assert times[1][1] - times[0][1] >= 0.1


def test_nothing_more_is_looked_up_for_someone_who_left(client, site):
    site.search = {'Band 1': [_found(1, genre_name='Pop')], 'Band 2': []}
    _follow(client)
    answers = iter([False, True])
    assert asyncio.run(fan.genres('someone', [1, 2], lambda: next(answers)))['genres'] == {'1': 'Pop'}


def test_the_endpoint_notices_that_the_client_left(client, site, monkeypatch):
    """request.is_disconnected() did not, behind the app's middleware."""
    site.search = {'Band 1': [], 'Band 2': []}
    _follow(client)
    leave = asyncio.Event()

    async def fetch(url, payload=None):
        leave.set()
        await asyncio.sleep(0.05)
        return await site.fetch(url, payload)
    monkeypatch.setattr(fan, '_fetch', fetch)
    body = [{'type': 'http.request', 'more_body': False,
             'body': json.dumps({'user': 'someone', 'ids': [1, 2]}).encode()}]

    async def receive():
        if body:
            return body.pop()
        await leave.wait()
        return {'type': 'http.disconnect'}

    async def send(message):
        pass
    asked = len(site.asked)
    asyncio.run(app_module.app({
        'type': 'http', 'method': 'POST', 'path': '/api/bandcamp/genres', 'query_string': b'',
        'headers': [(b'content-type', b'application/json')], 'client': ('10.0.0.9', 1),
    }, receive, send))
    assert len(site.asked) == asked + 1


# ── Opening an artist with a domain of their own ──────────────────────────────

def test_a_lone_song_on_the_bands_own_domain_can_be_opened():
    page = ('<meta property="og:type" content="song">'
            '<meta property="og:url" content="https://band.example/track/one">')
    [song] = discography._bandcamp_singles('https://band.bandcamp.com/music', page, [])
    assert song['url'] == 'https://band.bandcamp.com/track/one'
    assert validate_url(song['url'])[0]


def test_only_who_an_account_follows_is_ever_asked_for():
    """Not what it bought or wished for, nor anything of other accounts."""
    import pathlib
    import re
    source = '\n'.join(f.read_text(encoding='utf-8')
                       for f in pathlib.Path(__file__).parents[1].glob('**/*.py') if 'tests' not in f.parts)
    assert set(re.findall(r'fancollection/1/(\w+)', source)) == {'following_bands'}
