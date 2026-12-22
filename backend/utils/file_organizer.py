import os
from pathlib import Path
from typing import Optional
from backend.utils.validators import sanitize_filename
from backend.config import settings

_KB = 1024
_MB = _KB * _KB
_GB = _MB * _KB

_MAX_UNIQUE_ATTEMPTS = 9_999


def get_single_track_filename(artist: str, title: str, ext: str) -> str:
    artist = sanitize_filename(artist or "Unknown")
    title = sanitize_filename(title or "Unknown")
    return f"{artist} - {title}.{ext}"


def get_album_filename(artist: str, album: str, ext: str) -> str:
    artist = sanitize_filename(artist or "Unknown")
    album = sanitize_filename(album or "Album")
    return f"{artist} - {album}.{ext}"


def get_playlist_folder(artist: str, album: str) -> str:
    artist = sanitize_filename(artist or "Unknown")
    album = sanitize_filename(album or "Album")
    return f"{artist} - {album}"


def ensure_unique_path(base_path: Path) -> Path:
    if not base_path.exists():
        return base_path

    stem = base_path.stem
    suffix = base_path.suffix
    parent = base_path.parent
    counter = 1

    while counter <= _MAX_UNIQUE_ATTEMPTS:
        new_path = parent / f"{stem} ({counter}){suffix}"
        if not new_path.exists():
            return new_path
        counter += 1

    raise RuntimeError(
        f"Could not find a unique path for {base_path.name!r} "
        f"after {_MAX_UNIQUE_ATTEMPTS} attempts"
    )


def reserve_unique_file(base_path: Path) -> Path:
    """Atomically claim a free file name by creating it empty.

    `ensure_unique_path` only checks what exists right now; two downloads of
    the same song both got "Artist - Title.mp3", and the second one's move
    overwrote the first while both records pointed at one file (BE-028).
    O_CREAT|O_EXCL lets exactly one caller win each name. The caller then
    writes over the placeholder (shutil.move / ffmpeg -y both replace it).
    """
    base_path.parent.mkdir(parents=True, exist_ok=True)
    stem, suffix, parent = base_path.stem, base_path.suffix, base_path.parent
    candidate = base_path
    for counter in range(1, _MAX_UNIQUE_ATTEMPTS + 2):
        try:
            os.close(os.open(str(candidate), os.O_CREAT | os.O_EXCL | os.O_WRONLY))
            return candidate
        except FileExistsError:
            candidate = parent / f"{stem} ({counter}){suffix}"
    raise RuntimeError(
        f"Could not find a unique path for {base_path.name!r} "
        f"after {_MAX_UNIQUE_ATTEMPTS} attempts"
    )


def reserve_playlist_folder(parent: Path, artist: str, album: str) -> Path:
    """Atomically reserve a playlist folder under `parent` for this download.

    Two separate-track downloads of the same album both name themselves
    `Artist - Album`, so the deterministic name alone lets them share a
    directory (BE-003). `mkdir(exist_ok=False)` is atomic on every platform
    Python supports: exactly one caller can win a given path, and the loser
    retries with a ` (N)` suffix. Existing folders are never reused, even
    when they are empty — they may belong to a download that has not been
    cleaned up yet, and mixing records into one directory breaks per-record
    size accounting and cleanup.
    """
    base = get_playlist_folder(artist, album)
    parent.mkdir(parents=True, exist_ok=True)

    counter = 0
    candidate = parent / base
    while True:
        try:
            candidate.mkdir(parents=True, exist_ok=False)
            return candidate
        except FileExistsError:
            counter += 1
            if counter > _MAX_UNIQUE_ATTEMPTS:
                raise RuntimeError(
                    f"Could not reserve a unique folder for {base!r} "
                    f"after {_MAX_UNIQUE_ATTEMPTS} attempts"
                )
            candidate = parent / f"{base} ({counter})"


def format_file_size(size_bytes) -> str:
    if not size_bytes:
        return "0 B"
    size_bytes = int(size_bytes)
    if size_bytes < _KB:
        return f"{size_bytes} B"
    elif size_bytes < _MB:
        return f"{size_bytes / _KB:.1f} KB"
    elif size_bytes < _GB:
        return f"{size_bytes / _MB:.1f} MB"
    else:
        return f"{size_bytes / _GB:.2f} GB"


def format_duration(seconds) -> str:
    if not seconds:
        return "0:00"
    total = int(seconds)
    h = total // 3600
    m = (total % 3600) // 60
    s = total % 60
    if h > 0:
        return f"{h}:{m:02d}:{s:02d}"
    return f"{m}:{s:02d}"


MEDIA_EXTENSIONS = (
    'mp3', 'flac', 'm4a', 'aac', 'ogg', 'opus', 'wav', 'aiff', 'aif',
    'webm', 'mp4', 'mkv',
)


def find_any_media_file(template_base: str) -> Optional[str]:
    """The media file yt-dlp wrote for a temp stem, whatever its extension.

    Needed when the source stream is kept as-is: without a conversion step the
    output format isn't known until the download lands. Thumbnails and other
    side files are ignored by extension.
    """
    parent = Path(template_base).parent
    stem = Path(template_base).name
    if not parent.exists():
        return None

    for f in sorted(parent.iterdir()):
        if (f.is_file() and f.name.startswith(stem)
                and f.suffix.lower().lstrip('.') in MEDIA_EXTENSIONS):
            return str(f)
    return None


def find_downloaded_file(template_base: str, ext: str) -> Optional[str]:
    EXT_ALIASES = {
        'aac': ['aac', 'm4a'],
        'm4a': ['m4a', 'aac'],
        'mp3': ['mp3'],
        'flac': ['flac'],
        'mp4': ['mp4'],
        'mkv': ['mkv'],
        'webm': ['webm'],
        'opus': ['opus', 'webm'],
        'jpg': ['jpg', 'jpeg', 'webp'],
        'png': ['png', 'webp'],
    }
    extensions_to_try = EXT_ALIASES.get(ext, [ext])

    parent = Path(template_base).parent
    stem = Path(template_base).name

    for try_ext in extensions_to_try:
        direct = Path(f"{template_base}.{try_ext}")
        if direct.exists():
            return str(direct)

    if parent.exists():
        for f in sorted(parent.iterdir()):
            if f.name.startswith(stem) and f.suffix.lower().lstrip('.') in extensions_to_try:
                return str(f)

    return None
