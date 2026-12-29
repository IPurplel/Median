"""description.md: who made it first, nothing said twice, and the band's own
YouTube link under the Bandcamp one."""
import json

import pytest

from backend.app import _build_description_md, _safe_description_md
from backend.utils import lyrics_fetcher
from backend.utils.lyrics_fetcher import _find_youtube_link


def _row(**kw):
    row = {
        'artist': 'Pale Lantern', 'album': 'Winter Rooms', 'title': 'Glass Hour',
        'is_playlist': 0, 'platform': 'bandcamp', 'artist_url': '',
        'url': 'https://palelantern.bandcamp.com/track/glass-hour',
        'tags': json.dumps(['Black Metal', 'Post-Rock']), 'release_date': '20240112',
        'lyrics': '[]', 'youtube_url': 'https://www.youtube.com/@palelantern',
    }
    row.update(kw)
    return row


ALBUM = dict(is_playlist=1, title='Winter Rooms',
             url='https://palelantern.bandcamp.com/album/winter-rooms')
LYRICS = json.dumps([
    {'title': 'Glass Hour', 'lyrics': 'one\ntwo', 'number': 1},
    {'title': 'Snowblind', 'lyrics': 'three', 'number': 4},
])


def _lines(text):
    return [line.rstrip() for line in text.splitlines()]


def test_single_song_names_the_band_then_album_and_song():
    lines = _lines(_build_description_md(_row(), []))
    assert lines[:2] == ['Pale Lantern', 'Winter Rooms / Glass Hour']


@pytest.mark.parametrize('album', ['', None, 'glass hour'])
def test_song_without_its_own_album_is_not_named_twice(album):
    assert _lines(_build_description_md(_row(album=album), []))[1] == 'Glass Hour'


def test_separate_songs_name_the_album_and_footer_once():
    text = _build_description_md(_row(**ALBUM, lyrics=LYRICS), [])
    lines = _lines(text)
    assert lines[:2] == ['Pale Lantern', 'Winter Rooms']
    assert text.count('Winter Rooms') == 1
    assert text.count('Bandcamp :') == 1
    assert text.count('No copyright infringement') == 1
    # The album's own numbering, also when the songs between have no lyrics
    at = lines.index('1. Glass Hour')
    assert lines[at:at + 7] == ['1. Glass Hour', 'lyric:', 'one', 'two', '', '4. Snowblind', 'lyric:']


def test_merged_album_keeps_the_timestamps():
    chapters = [{'time': '0:00', 'title': 'Glass Hour'}, {'time': '4:10', 'title': 'Snowblind'}]
    lines = _lines(_build_description_md(_row(**ALBUM, lyrics=LYRICS), chapters))
    assert lines[:2] == ['Pale Lantern', 'Winter Rooms']
    assert '4:10 - Snowblind' in lines
    assert '====== 4:10 - Snowblind ======' in lines


@pytest.mark.parametrize('build', [_build_description_md, _safe_description_md])
def test_youtube_sits_right_under_bandcamp(build):
    lines = _lines(build(_row(), []))
    at = lines.index('Bandcamp : https://palelantern.bandcamp.com/track/glass-hour')
    assert lines[at + 1] == 'YouTube : https://www.youtube.com/@palelantern'


def test_no_youtube_line_without_a_link():
    assert 'YouTube' not in _build_description_md(_row(youtube_url=None), [])


def test_short_form_has_the_same_heading(monkeypatch):
    monkeypatch.setattr('backend.app._build_description_md', lambda *a: '')
    lines = _lines(_safe_description_md(_row(), []))
    assert lines[:2] == ['Pale Lantern', 'Winter Rooms / Glass Hour']
    assert 'YouTube : https://www.youtube.com/@palelantern' in lines


# ── finding the link on the page ──────────────────────────────────────────────

SIDEBAR = ('<ol id="band-links"><li><a href="https://instagram.com/x">Instagram</a></li>'
           '<li><a href="{}">YouTube</a></li></ol>')


def test_link_from_the_sidebar():
    assert _find_youtube_link(SIDEBAR.format('https://www.youtube.com/channel/UCabc')) \
        == 'https://www.youtube.com/channel/UCabc'


def test_link_from_the_album_text():
    page = ('<div class="tralbumData tralbum-about">Watch us: '
            'youtube.com/<wbr>@band.<br>Thanks</div>')
    assert _find_youtube_link(page) == 'https://youtube.com/@band'


def test_channel_wins_over_a_single_video():
    page = SIDEBAR.format('https://youtu.be/abc123') + '<p id="bio-text">youtube.com/@band</p>'
    assert _find_youtube_link(page) == 'https://youtube.com/@band'


def test_links_outside_the_bands_own_areas_are_ignored():
    assert _find_youtube_link('<footer><a href="https://youtube.com/@bandcamp">x</a></footer>') == ''


def test_lookup_failure_is_not_fatal(monkeypatch):
    def boom(*a, **k):
        raise OSError('offline')
    monkeypatch.setattr(lyrics_fetcher, '_fetch_page', boom)
    assert lyrics_fetcher.fetch_bandcamp_youtube({'url': 'https://a.bandcamp.com/album/x'}) == ''
