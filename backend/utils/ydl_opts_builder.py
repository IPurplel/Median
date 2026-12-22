import os
from typing import Optional, Callable, Union
from backend.config import settings
from backend.utils.validators import ORIGINAL_BITRATE


def cookies_file() -> str:
    """The configured cookies.txt, or '' when unset or unreadable."""
    path = (settings.YTDLP_COOKIES_FILE or '').strip()
    return path if path and os.access(path, os.R_OK) else ''


def new_ydl(opts: dict):
    """A YoutubeDL with Median's cookies applied. Every yt-dlp use goes here.

    yt-dlp rewrites its cookie file whenever an instance closes. Several run
    at once (downloads, searches, metadata), so they would race over the
    file, and a read-only mount would fail outright — the file is only read.
    """
    import yt_dlp
    cookies = cookies_file()
    if cookies and 'cookiefile' not in opts:
        opts = {**opts, 'cookiefile': cookies}
    ydl = yt_dlp.YoutubeDL(opts)
    if cookies:
        ydl.save_cookies = lambda: None
    return ydl


def is_bot_check(err) -> bool:
    """YouTube's "Sign in to confirm you're not a bot" refusal.

    It is aimed at the server's IP, not at one video: until cookies are
    supplied every request fails the same way, so callers stop on the first
    one instead of retrying, trying other candidates, or moving to the next
    track — each of which is another request from a flagged address.
    """
    return 'not a bot' in str(err or '').lower()


def explain_ydl_error(message: str) -> str:
    """Swap YouTube's bot-check error for advice that applies to Median.

    yt-dlp's text tells the user to pass --cookies, which they can't do here.
    """
    if not is_bot_check(message):
        return message
    if cookies_file():
        return ("YouTube asked this server to sign in to prove it isn't a bot, "
                "even with the cookies in YTDLP_COOKIES_FILE. They have probably "
                "expired — export a fresh cookies.txt and restart Median.")
    return ("YouTube asked this server to sign in to prove it isn't a bot. This "
            "happens on IP addresses YouTube distrusts (VPS, datacenter, VPN). "
            "Set YTDLP_COOKIES_FILE to a cookies.txt exported from a browser "
            "logged in to YouTube — see \"YouTube asks to sign in\" in the README.")


FORMAT_EXT_MAP = {
    'mp3': 'mp3', 'flac': 'flac', 'aac': 'm4a',
    'mp4': 'mp4', 'mkv': 'mkv', 'webm': 'webm',
    'opus': 'webm',
}

DEFAULT_VIDEO_HEIGHT = 1080
VIDEO_HEIGHTS = (4320, 2160, 1440, 1080, 720, 480, 360)


def video_height(quality) -> int:
    """The chosen resolution as a number; 1080 when none was chosen."""
    digits = ''.join(c for c in str(quality or '') if c.isdigit())
    return int(digits) if digits else DEFAULT_VIDEO_HEIGHT


def cover_container(fmt: str, cover_settings: Optional[dict] = None) -> str:
    """The video container a Cover+Audio job produces.

    `format` names it directly. Older clients send 'mp3' there and put the
    container in cover_settings, so that is still honoured.
    """
    if fmt in VIDEO_FORMATS:
        return fmt
    return (cover_settings or {}).get('output_format') or 'mp4'


AUDIO_FORMATS = {'mp3', 'flac', 'aac'}
VIDEO_FORMATS = {'mp4', 'mkv', 'webm'}
AUDIO_FORMATS_OPUS = {'mp3', 'flac', 'aac', 'opus'}


def get_ydl_opts(
    download_type: str,
    fmt: str,
    bitrate: str,
    output_template: str,
    progress_hook: Optional[Callable] = None,
    quality: Union[str, int] = '',
) -> dict:
    opts = {
        'quiet': True,
        'no_warnings': True,
        'outtmpl': output_template,
        'socket_timeout': 60,
        'retries': 3,
        'fragment_retries': 3,
        'concurrent_fragment_downloads': 4,
    }
    # Unset by default: yt-dlp knows the right chunk size per site (10 MB on
    # YouTube, none elsewhere) and any value here overrides all of them.
    if settings.DOWNLOAD_CHUNK_SIZE > 0:
        opts['http_chunk_size'] = settings.DOWNLOAD_CHUNK_SIZE * 1024 * 1024

    if progress_hook:
        opts['progress_hooks'] = [progress_hook]

    bitrate_val = (bitrate or '').replace('kbps', '').strip() if bitrate else ''
    keep_original = bitrate_val.lower() == ORIGINAL_BITRATE
    if keep_original:
        bitrate_val = ''

    if download_type == 'audio':
        opts['format'] = 'bestaudio/best'
        opts['writethumbnail'] = True
        if keep_original:
            # 'best' means "don't convert unless you have to": the audio stream
            # is copied, never re-encoded, so a lossy source never goes through
            # a second lossy generation. It still leaves the container, which
            # matters — YouTube serves Opus inside WebM, and WebM can hold
            # neither cover art nor tags. Extracting gives a plain .opus that
            # can, without touching the audio itself.
            # Uncompressed originals become FLAC: just as lossless, half the
            # size, and able to hold tags and a cover.
            postprocessors = [{
                'key': 'FFmpegExtractAudio',
                'preferredcodec': 'wav>flac/aiff>flac/aif>flac/best',
            }]
        elif fmt == 'flac':
            postprocessors = [{'key': 'FFmpegExtractAudio', 'preferredcodec': 'flac'}]
        elif fmt == 'mp3':
            pp = {'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3'}
            if bitrate_val:
                pp['preferredquality'] = bitrate_val
            postprocessors = [pp]
        elif fmt in ('aac', 'm4a'):
            pp = {'key': 'FFmpegExtractAudio', 'preferredcodec': 'aac'}
            if bitrate_val:
                pp['preferredquality'] = bitrate_val
            postprocessors = [pp]
        elif fmt == 'opus':
            pp = {'key': 'FFmpegExtractAudio', 'preferredcodec': 'opus', 'preferredquality': '0'}
            postprocessors = [pp]
        else:
            pp = {'key': 'FFmpegExtractAudio', 'preferredcodec': 'mp3'}
            if bitrate_val:
                pp['preferredquality'] = bitrate_val
            postprocessors = [pp]
        postprocessors += [
            {'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg'},
            {'key': 'FFmpegMetadata', 'add_metadata': True},
            {'key': 'EmbedThumbnail'},
        ]
        opts['postprocessors'] = postprocessors
        # Note: title/artist/album/year/genre are authoritatively rewritten by
        # backend.utils.tag_writer after yt-dlp finishes, using Median's curated
        # metadata dict. This PP chain just provides a sane baseline + cover art.

    elif download_type == 'video':
        if fmt == 'webm':
            if bitrate_val:
                opts['format'] = f'bestvideo[ext=webm]+bestaudio[ext=webm][abr<={bitrate_val}]/bestvideo[ext=webm]+bestaudio[ext=webm]/best[ext=webm]/best'
            else:
                opts['format'] = 'bestvideo[ext=webm]+bestaudio[ext=webm]/best[ext=webm]/best'
        elif fmt == 'mkv':
            if bitrate_val:
                opts['format'] = f'bestvideo+bestaudio[abr<={bitrate_val}]/bestvideo+bestaudio/best'
            else:
                opts['format'] = 'bestvideo+bestaudio/best'
            opts['merge_output_format'] = 'mkv'
        else:
            # The audio side of an MP4 is M4A, not MP4: YouTube serves
            # audio-only streams as m4a, so `bestaudio[ext=mp4]` matches no
            # audio-only candidate and silently drops the whole selection to a
            # combined progressive MP4 of usually worse quality (BE-005).
            # H.264 first: `bestvideo[ext=mp4]` alone now picks YouTube's AV1
            # stream, which many TVs, older phones and QuickTime can't play —
            # people choose MP4 for "plays everywhere". Any MP4 video is the
            # fallback when no H.264 stream exists; MKV keeps the best codec.
            avc = 'bestvideo[ext=mp4][vcodec^=avc1]'
            if bitrate_val:
                opts['format'] = f'{avc}+bestaudio[ext=m4a][abr<={bitrate_val}]/{avc}+bestaudio[ext=m4a]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo[ext=mp4]+bestaudio/best[ext=mp4]/best'
            else:
                opts['format'] = f'{avc}+bestaudio[ext=m4a]/bestvideo[ext=mp4]+bestaudio[ext=m4a]/bestvideo[ext=mp4]+bestaudio/best[ext=mp4]/best'
            opts['merge_output_format'] = 'mp4'

        # The resolution is a ceiling: the nearest one below it is taken when
        # the video doesn't have it. `res` is the short side, so a vertical
        # video is measured the same way.
        height = video_height(quality)
        opts['format_sort'] = [f'res:{height}', 'fps', 'hdr:sdr']
        if fmt == 'mp4':
            opts['format_sort'] += ['vext:mp4', 'vcodec:h264']
            if height > 1080:
                # YouTube has no H.264 above 1080p, so insisting on it would
                # quietly hand back 1080p.
                limit = f'[abr<={bitrate_val}]' if bitrate_val else ''
                opts['format'] = (
                    f'bestvideo+bestaudio[ext=m4a]{limit}/bestvideo+bestaudio[ext=m4a]'
                    '/bestvideo+bestaudio/best'
                )

        # Embed the thumbnail as cover art: mp4 carries it in the covr atom,
        # mkv as a 'cover.jpg' attachment. WebM cannot hold embedded images at
        # all (the spec forbids Matroska attachments), so it is left out —
        # the downloader surfaces that limitation as a user-facing note.
        if fmt in ('mp4', 'mkv'):
            opts['writethumbnail'] = True
            opts['postprocessors'] = [
                # The last-resort `/best` can arrive in another container.
                {'key': 'FFmpegVideoRemuxer', 'preferedformat': fmt},
                {'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg'},
                {'key': 'EmbedThumbnail'},
            ]

    elif download_type == 'cover_audio':
        # The source audio is left exactly as served. It used to become an MP3
        # here and then AAC in the final video: two lossy conversions, and an
        # MP3 on disk that was delivered when the video step failed.
        if cover_container(fmt) == 'mp4':
            # AAC can be copied into an MP4 untouched. An uploader's original
            # file (SoundCloud's "download" format) still beats any stream.
            opts['format'] = ('bestaudio[format_id=download]/'
                              'bestaudio[acodec^=mp4a]/bestaudio/best')
        else:
            opts['format'] = 'bestaudio/best'
        opts['writethumbnail'] = True
        opts['postprocessors'] = [{'key': 'FFmpegThumbnailsConvertor', 'format': 'jpg'}]

    return opts
