"""Names corrected by hand, followed artists, storage and the yt-dlp notice."""
import asyncio
import json
import subprocess

import pytest

from backend import follows
from backend.app import DownloadRequest, MetadataEdits, _disk_low, _format_release_date
from backend.db_models import get_db, init_db
from backend.utils import ytdlp_update
from backend.utils.edits import apply_edits, apply_edits_to_files
from backend.utils.ffmpeg_handler import get_media_info


def _album():
    return {'is_playlist': True, 'artist': 'Bnad', 'title': 'Albm', 'album': 'Albm',
            'year': '2020', 'release_date': '20200314',
            'tracks': [{'index': 2, 'title': 'Two', 'artist': 'Bnad'},
                       {'index': 5, 'title': 'Fvie', 'artist': 'Bnad'}]}


def test_edits_replace_only_what_was_changed():
    site = _album()
    meta = apply_edits(site, {'artist': 'Band', 'album': 'Album', 'year': '2019',
                              'tracks': {'5': 'Five'}})
    assert (meta['artist'], meta['title'], meta['album']) == ('Band', 'Album', 'Album')
    # Numbers are places on the album, also when only some songs were picked.
    assert [t['title'] for t in meta['tracks']] == ['Two', 'Five']
    assert {t['artist'] for t in meta['tracks']} == {'Band'}
    assert _format_release_date(meta['release_date']) == '2019'
    assert site == _album()


def test_same_year_keeps_the_full_date():
    assert apply_edits(_album(), {'year': '2020'})['release_date'] == '20200314'


def test_no_edits_changes_nothing():
    site = _album()
    assert apply_edits(site, None) is site


def test_edit_input_is_checked():
    edits = MetadataEdits(artist=' A\nB ', tracks={1: ' x ', 2: ' '})
    assert (edits.artist, edits.tracks) == ('A B', {1: 'x'})
    with pytest.raises(ValueError):
        MetadataEdits(year='20x4')


def _media(path, *args):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', '-f', 'lavfi', '-i',
                    'sine=duration=1', *args, str(path)], check=True)


def _tag(path, name):
    out = subprocess.run(['ffprobe', '-v', 'error', '-show_format', '-of', 'json', str(path)],
                         capture_output=True, text=True).stdout
    tags = {k.lower(): v for k, v in json.loads(out)['format'].get('tags', {}).items()}
    return tags.get(name)


def test_album_files_get_the_new_names_and_tags(tmp_path):
    _media(tmp_path / '002 - Two.mp3', '-metadata', 'title=Two', '-metadata', 'artist=Bnad')
    _media(tmp_path / '005 - Fvie.mp3', '-metadata', 'title=Fvie', '-metadata', 'artist=Bnad')
    edits = {'artist': 'Band', 'tracks': {'5': 'Five: A/B'}}
    apply_edits_to_files({'file_path': str(tmp_path)}, apply_edits(_album(), edits), edits, 'audio')
    assert sorted(f.name for f in tmp_path.iterdir()) == ['002 - Two.mp3', '005 - Five AB.mp3']
    assert _tag(tmp_path / '005 - Five AB.mp3', 'title') == 'Five: A/B'
    assert _tag(tmp_path / '002 - Two.mp3', 'title') == 'Two'
    assert _tag(tmp_path / '002 - Two.mp3', 'artist') == 'Band'


@pytest.mark.parametrize('ext', ['mp3', 'm4a', 'flac', 'opus'])
def test_the_album_artist_is_corrected_too(tmp_path, ext):
    f = tmp_path / f'001 - One.{ext}'
    _media(f, '-metadata', 'album_artist=Bnad', *(['-c:a', 'libopus'] if ext == 'opus' else []))
    edits = {'artist': 'Band'}
    apply_edits_to_files({'file_path': str(tmp_path)}, apply_edits(_album(), edits), edits, 'audio')
    from mutagen import File
    tags = File(f).tags
    found = {'mp3': 'TPE2', 'm4a': 'aART'}.get(ext, 'albumartist')
    assert str(tags[found] if ext == 'mp3' else tags[found][0]) == 'Band'
    assert 'Bnad' not in str(tags)


@pytest.mark.parametrize('ext', ['mkv', 'webm'])
def test_mkv_and_webm_videos_get_the_new_tags(tmp_path, ext):
    f = tmp_path / f'v.{ext}'
    _media(f, '-f', 'lavfi', '-i', 'color=s=64x64:d=1:r=5', '-metadata', 'title=Old')
    before = get_media_info(str(f))
    edits = {'title': 'New'}
    meta = apply_edits({'title': 'Old', 'artist': 'A'}, edits)
    apply_edits_to_files({'file_path': str(f)}, meta, edits, 'video')
    assert _tag(f, 'title') == 'New'
    assert get_media_info(str(f))['vcodec'] == before['vcodec']


# ── Followed artists ──────────────────────────────────────────────────────────

@pytest.fixture
def page(monkeypatch):
    init_db()
    db = get_db()
    db.execute("DELETE FROM follows")
    db.commit()
    db.close()
    state = {'albums': [], 'up': True}

    async def resolve(url, meta=None, force_refresh=False):
        assert force_refresh
        return {'artist': meta.get('artist'), 'albums': list(state['albums']), **state.get('more', {})}

    async def fetch(url):
        return '<html>' if state['up'] else ''
    monkeypatch.setattr(follows, 'resolve_discography', resolve)
    monkeypatch.setattr(follows, '_fetch_page', fetch)
    return state


def _a(n):
    return {'url': f'https://x.bandcamp.com/album/{n}', 'title': n}


def test_only_later_albums_are_new(page):
    page['albums'] = [_a('one'), _a('two')]
    f = asyncio.run(follows.follow('https://x.bandcamp.com/album/one', 'bandcamp', 'X'))
    assert f['new'] == []
    assert asyncio.run(follows.check(f['id']))['new'] == []
    page['albums'].insert(0, _a('three'))
    assert [a['title'] for a in asyncio.run(follows.check(f['id']))['new']] == ['three']
    # Not found again, and gone once dismissed.
    assert len(asyncio.run(follows.check(f['id']))['new']) == 1
    assert follows.dismiss(f['id'], _a('three')['url'])['new'] == []
    assert asyncio.run(follows.check(f['id']))['new'] == []


def test_a_single_is_not_announced_as_an_album(page):
    page['albums'] = [_a('one')]
    f = asyncio.run(follows.follow('https://x.bandcamp.com/album/one', 'bandcamp', 'X'))
    page['albums'].append({**_a('alone'), 'single': True})
    assert asyncio.run(follows.check(f['id']))['new'] == []


def test_band_with_one_release_announces_its_second(page):
    f = asyncio.run(follows.follow('https://x.bandcamp.com/album/one?from=hp', 'bandcamp', 'X'))
    page['albums'] = [_a('one'), _a('two')]
    assert [a['title'] for a in asyncio.run(follows.check(f['id']))['new']] == ['two']


def test_unreachable_page_is_not_taken_for_an_empty_one(page):
    page['up'] = False
    with pytest.raises(follows.PageUnreachable):
        asyncio.run(follows.follow('https://x.bandcamp.com/album/one', 'bandcamp', 'X'))
    assert follows.list_follows() == []


def test_following_a_label_is_not_following_its_artists(page):
    page['albums'] = [_a('one')]
    f = asyncio.run(follows.follow(_a('one')['url'], 'bandcamp', 'X'))
    page['albums'] += [{**_a('two'), 'by': 'Someone else'}, {**_a('three'), 'by': 'X & Someone'}]
    assert [a['title'] for a in asyncio.run(follows.check(f['id']))['new']] == ['three']


def test_a_page_that_does_not_say_who_made_what_announces_nothing(page):
    page['albums'] = [_a('one')]
    f = asyncio.run(follows.follow(_a('one')['url'], 'bandcamp', 'X'))
    page['albums'].append(_a('two'))
    page['more'] = {'unsure': True}
    checked = asyncio.run(follows.check(f['id']))
    assert checked['new'] == [] and checked['error']


def test_following_twice_keeps_one(page):
    page['albums'] = [_a('one')]
    ids = {asyncio.run(follows.follow(f'https://x.bandcamp.com/album/{n}', 'bandcamp', 'X'))['id']
           for n in ('one', 'two')}
    assert len(ids) == 1


def test_automatic_download_is_per_artist(page, monkeypatch):
    queued = []

    async def enqueue(params):
        queued.append(params)
        return 'id1'
    monkeypatch.setattr('backend.queue_manager.enqueue_download', enqueue)
    page['albums'] = [_a('one')]
    f = asyncio.run(follows.follow(_a('one')['url'], 'bandcamp', 'X'))
    page['albums'].append(_a('two'))
    asyncio.run(follows.check(f['id']))
    assert not queued
    follows.set_auto(f['id'], True, {'download_type': 'audio', 'format': 'mp3'})
    page['albums'].append(_a('three'))
    asyncio.run(follows.check(f['id']))
    assert [q['url'] for q in queued] == [_a('three')['url']]
    assert queued[0]['format'] == 'mp3' and queued[0]['keep_file']


def test_only_artists_that_are_due_are_checked(page, monkeypatch):
    page['albums'] = [_a('one')]
    f = asyncio.run(follows.follow(_a('one')['url'], 'bandcamp', 'X'))
    seen = []

    async def check(i):
        seen.append(i)
    monkeypatch.setattr(follows, 'check', check)
    asyncio.run(follows.check_due())
    assert not seen
    follows._save(f['id'], checked_at='2020-01-01 00:00:00')
    asyncio.run(follows.check_due())
    assert seen == [f['id']]


# ── Storage and yt-dlp ────────────────────────────────────────────────────────

def test_low_disk():
    gb = 1024 ** 3
    assert _disk_low(1 * gb, 20 * gb) and not _disk_low(3 * gb, 20 * gb)
    assert not _disk_low(30 * gb, 1000 * gb)


def test_update_notice_reads_versions_not_text(monkeypatch):
    monkeypatch.setattr(ytdlp_update, 'installed_version', lambda: '2026.03.07')
    for latest, wanted in (('2026.3.7', ''), ('2026.3.17', '2026.3.17'), ('2025.12.8', ''), ('', '')):
        monkeypatch.setattr(ytdlp_update, '_latest', latest)
        assert ytdlp_update.available_update() == wanted


def test_download_request_takes_edits():
    r = DownloadRequest(url='https://x.bandcamp.com/album/one', download_type='audio',
                        format='mp3', edits={'artist': 'B', 'tracks': {'3': 'c'}})
    assert r.edits.tracks == {3: 'c'}
