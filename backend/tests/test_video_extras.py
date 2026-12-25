"""Chapters, subtitles and cutting ads out, through yt-dlp itself.

A small web server stands in for YouTube, so the real post-processing runs.
"""
import functools
import http.server
import json
import subprocess
import threading

import pytest

from backend.utils import ydl_opts_builder as y
from backend.utils.cut import cut_out


def _ffmpeg(*args):
    subprocess.run(['ffmpeg', '-v', 'error', '-y', *args], check=True)


@pytest.fixture(scope='module')
def site(tmp_path_factory):
    root = tmp_path_factory.mktemp('site')
    _ffmpeg('-f', 'lavfi', '-i', 'testsrc=s=160x90:r=10:d=20', '-c:v', 'libx264', '-g', '250',   # one keyframe, like a long YouTube shot
            str(root / 'v.mp4'))
    _ffmpeg('-f', 'lavfi', '-i', 'sine=d=20', '-c:a', 'aac', str(root / 'a.m4a'))
    _ffmpeg('-f', 'lavfi', '-i', 'color=s=64x64:d=1', '-frames:v', '1', str(root / 't.jpg'))
    for lang, text in (('en', 'Hello'), ('ar', 'مرحبا')):
        (root / f'{lang}.vtt').write_text(
            f'WEBVTT\n\n00:00:01.000 --> 00:00:03.000\n{text}\n', encoding='utf-8')

    class Quiet(http.server.SimpleHTTPRequestHandler):
        def log_message(self, *a):
            pass
    server = http.server.ThreadingHTTPServer(
        ('127.0.0.1', 0), functools.partial(Quiet, directory=str(root)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{server.server_port}'
    server.shutdown()


def _video(site, subs=('en', 'ar')):
    return {
        '_type': 'video', 'id': 'abcdefghijk', 'title': 'Clip', 'duration': 20,
        'extractor': 'youtube', 'extractor_key': 'Youtube', 'webpage_url': f'{site}/x',
        'thumbnails': [{'url': f'{site}/t.jpg', 'id': '0'}],
        'formats': [
            {'format_id': 'v', 'url': f'{site}/v.mp4', 'ext': 'mp4', 'vcodec': 'avc1.64',
             'acodec': 'none', 'height': 90, 'width': 160, 'tbr': 100},
            {'format_id': 'a', 'url': f'{site}/a.m4a', 'ext': 'm4a', 'vcodec': 'none',
             'acodec': 'mp4a.40.2', 'abr': 69, 'tbr': 69}],
        'subtitles': {lang: [{'url': f'{site}/{lang}.vtt', 'ext': 'vtt'}] for lang in subs},
        'chapters': [{'start_time': 0, 'end_time': 10, 'title': 'Intro'},
                     {'start_time': 10, 'end_time': 20, 'title': 'Song'}],
    }


def _run(info, tmp_path, kind, fmt, **kw):
    opts = y.get_ydl_opts(kind, fmt, '', str(tmp_path / 'out.%(ext)s'), **kw)
    with y.new_ydl(opts) as ydl:
        ydl.process_ie_result(info, download=True)
    files = [f for f in tmp_path.iterdir() if f.suffix not in ('.jpg', '.vtt')]
    assert len(files) == 1, files
    probe = json.loads(subprocess.run(
        ['ffprobe', '-v', 'error', '-show_streams', '-show_chapters', '-show_format',
         '-of', 'json', str(files[0])], capture_output=True, text=True, check=True).stdout)
    langs = [s.get('tags', {}).get('language') for s in probe['streams']
             if s['codec_type'] == 'subtitle']
    chapters = [(c['tags']['title'], round(float(c['start_time'])),
                 round(float(c['end_time']))) for c in probe['chapters']]
    return langs, chapters, float(probe['format']['duration'])


@pytest.fixture
def segments(monkeypatch):
    from yt_dlp.postprocessor.sponsorblock import SponsorBlockPP

    def use(result):
        def lookup(self, video_id, service):
            if isinstance(result, Exception):
                raise result
            return result
        monkeypatch.setattr(SponsorBlockPP, '_get_sponsor_segments', lookup)
    return use


AD = [{'segment': [4, 8], 'category': 'sponsor', 'actionType': 'skip',
       'videoDuration': 20, 'description': ''}]


@pytest.mark.parametrize('fmt', ['mp4', 'mkv'])
def test_a_video_keeps_its_chapters_and_written_subtitles(site, tmp_path, fmt):
    langs, chapters, length = _run(_video(site), tmp_path, 'video', fmt)
    assert sorted(langs) == ['ara', 'eng']
    assert chapters == [('Intro', 0, 10), ('Song', 10, 20)]
    assert abs(length - 20) < 0.5


def test_a_video_says_what_it_is(site, tmp_path):
    _run(_video(site), tmp_path, 'video', 'mkv')
    tags = json.loads(subprocess.run(
        ['ffprobe', '-v', 'error', '-show_entries', 'format_tags', '-of', 'json',
         str(tmp_path / 'out.mkv')], capture_output=True, text=True).stdout)['format']['tags']
    assert tags['title'] == 'Clip'


def test_a_refused_subtitle_does_not_cost_the_video(site, tmp_path):
    info = _video(site)
    info['subtitles']['ar'][0]['url'] = f'{site}/gone.vtt'
    langs, chapters, length = _run(info, tmp_path, 'video', 'mp4')
    assert set(langs) <= {'eng'} and len(chapters) == 2 and abs(length - 20) < 0.5


def test_other_languages_and_merges_ask_for_no_subtitles(site, tmp_path):
    assert _run(_video(site, subs=('fi',)), tmp_path, 'video', 'mp4')[0] == []
    assert 'writesubtitles' not in y.get_ydl_opts('video', 'mp4', '', 'x', extras=False)


@pytest.mark.parametrize('kind,fmt,bitrate', [
    ('video', 'mp4', ''), ('video', 'mkv', ''), ('audio', 'mp3', '192'), ('audio', 'flac', '')])
def test_ads_are_cut_out_and_chapters_move_with_them(site, tmp_path, segments, kind, fmt, bitrate):
    segments(AD)
    _, chapters, length = _run(_video(site), tmp_path, kind, fmt, skip_segments=True)
    assert abs(length - 16) < 0.15
    if fmt != 'flac':
        assert chapters[-1][0] == 'Song' and chapters[-1][1] == 6


def test_the_cut_starts_and_ends_where_it_was_marked(tmp_path):
    """What is marked is silent, and every bit of it has to go, up to the very end."""
    source, target = tmp_path / 'a.webm', tmp_path / 'b.webm'
    _ffmpeg('-f', 'lavfi', '-i', "aevalsrc='sin(440*2*PI*t)*(gte(t,2)-between(t,9.3,14.7)-gte(t,19))':d=19.7",
            '-c:a', 'libopus', str(source))
    cut_out(str(source), str(target), [(0, 2), (9.3, 14.7), (19, 19.2)])
    heard = subprocess.run(['ffmpeg', '-i', str(target), '-af', 'silencedetect=n=-30dB:d=0.05',
                            '-f', 'null', '-'], capture_output=True, text=True, check=True).stderr
    assert 'silence_start' not in heard
    length = float(subprocess.run(['ffprobe', '-v', 'error', '-show_entries', 'format=duration',
                                   '-of', 'csv=p=0', str(target)], capture_output=True, text=True).stdout)
    assert abs(length - 11.6) < 0.1


def test_nothing_is_cut_unless_asked_or_when_the_service_is_down(site, tmp_path, segments):
    segments(AD)
    assert abs(_run(_video(site), tmp_path, 'audio', 'mp3')[2] - 20) < 0.5
    segments(OSError('down'))
    (tmp_path / 'b').mkdir()
    assert abs(_run(_video(site), tmp_path / 'b', 'audio', 'mp3', skip_segments=True)[2] - 20) < 0.5


@pytest.mark.parametrize('codec,source,fmt,asked,expected', [
    ('libmp3lame', 320, 'mp3', '128', 128), ('libmp3lame', 320, 'mp3', '192', 192),
    ('libmp3lame', 320, 'mp3', '320', 320),
    ('libmp3lame', 128, 'mp3', '320', 128),      # copied, never blown up
    ('libmp3lame', 320, 'mp3', 'original', 320),
    ('aac', 256, 'aac', '128', 128), ('aac', 128, 'aac', '320', 128),
    ('libopus', 128, 'mp3', '320', 320), ('libopus', 128, 'mp3', '256', 256)])
def test_each_bitrate_gives_what_it_says(tmp_path, codec, source, fmt, asked, expected):
    from backend.utils.ffmpeg_handler import get_media_info
    from backend.utils.tag_writer import read_title, write_tags
    from yt_dlp.postprocessor.ffmpeg import FFmpegExtractAudioPP
    ext = {'libmp3lame': 'mp3', 'aac': 'm4a', 'libopus': 'webm'}[codec]
    src = tmp_path / f'x.{ext}'
    _ffmpeg('-f', 'lavfi', '-i', 'anoisesrc=d=12:r=48000', '-ac', '2', '-c:a', codec,
            '-b:a', f'{source}k', str(src))
    opts = y.get_ydl_opts('audio', fmt, asked, str(tmp_path / 'x.%(ext)s'))
    with y.new_ydl(opts) as ydl:
        step = next(p for p in ydl._pps['post_process'] if isinstance(p, FFmpegExtractAudioPP))
        info = step.run({'filepath': str(src), 'ext': ext})[1]
    got = get_media_info(info['filepath'])
    assert abs(got['abr'] - expected) <= expected * 0.1, got
    write_tags(info['filepath'], title='Tagged', artist='', album='', year='', genre='')
    assert read_title(info['filepath']) == 'Tagged'
