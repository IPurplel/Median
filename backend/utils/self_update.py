"""The update button.

Median can't replace its own container, and is given no way to: it leaves an
empty file for the updater that runs beside the containers (updater/update.sh)
and reads back how that is going. Without the updater there is no button.
"""
import time
from pathlib import Path

from backend.config import settings

_UPDATE_REQUESTS = ('update', 'update-fresh')
# Longer than any build. A reboot in the middle leaves "working" behind.
_STUCK_AFTER = 50 * 60


def _folder(name: str) -> Path:
    return Path(settings.UPDATER_FOLDER) / name


def read_status() -> dict:
    """What the updater last wrote. {'installed': False} when there is none."""
    path = _folder('status') / 'status'
    try:
        lines = path.read_text(encoding='utf-8', errors='replace').splitlines()
        age = time.time() - path.stat().st_mtime
    except OSError:
        return {'installed': False}

    found, changes = {}, []
    for line in lines:
        name, _, value = line.partition('=')
        if name == 'change':
            changes.append(value)
        else:
            found[name] = value

    def number(name: str) -> int:
        return int(found.get(name)) if (found.get(name) or '').isdigit() else 0

    state, error = found.get('state') or 'idle', found.get('error') or ''
    if any((_folder('request') / name).exists() for name in _UPDATE_REQUESTS):
        state, error = 'working', ''
    elif state == 'working' and age > _STUCK_AFTER:
        state, error = 'failed', 'The update was cut off before it finished. Try again.'
    return {
        'installed': True,
        'state': state,
        'step': (found.get('step') or '') if state == 'working' else '',
        'error': error,
        'current': found.get('current') or '',
        'latest': found.get('latest') or '',
        'behind': number('behind'),
        'changes': changes,
        'checked_at': number('checked_at'),
    }


def ask(request: str):
    """Leave a request for the updater. Raises OSError when it can't be left."""
    (_folder('request') / request).touch()
