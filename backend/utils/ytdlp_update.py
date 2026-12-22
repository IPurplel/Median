"""Is a newer yt-dlp out? Sites change often, and an old yt-dlp is the usual
reason downloads stop working.

Only tells: the version is part of the image, so updating is a rebuild.
"""
import json
import re
import urllib.request

from backend.logger import app_logger

_URL = 'https://pypi.org/pypi/yt-dlp/json'
_latest = ''


def _parts(version: str) -> tuple:
    # PyPI writes 2026.3.17 for what yt-dlp itself calls 2026.03.17.
    return tuple(int(n) for n in re.findall(r'\d+', version or ''))


def installed_version() -> str:
    try:
        from yt_dlp.version import __version__
        return __version__
    except Exception:
        return ''


def check_latest() -> str:
    """Ask PyPI. Blocking. Keeps the last answer when it can't be reached."""
    global _latest
    try:
        with urllib.request.urlopen(_URL, timeout=15) as resp:
            _latest = str(json.load(resp)['info']['version'])
    except Exception as e:
        app_logger.debug(f"yt-dlp version check failed: {e}")
    return _latest


def available_update() -> str:
    """The newer version's number, or '' when up to date or not known yet."""
    current = installed_version()
    return _latest if _latest and current and _parts(_latest) > _parts(current) else ''
