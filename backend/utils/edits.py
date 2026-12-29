"""Corrections made by hand before a download: band, album, year, song names.

They replace what the site says everywhere the result shows it: the tags, the
file names and description.md. What was not touched keeps the site's wording.
"""
import os
from pathlib import Path

from backend.logger import app_logger
from backend.utils.tag_writer import retag_container, write_tags
from backend.utils.validators import sanitize_filename


def apply_edits(metadata: dict, edits: dict | None) -> dict:
    """The metadata with the corrections in place. The original is left alone."""
    if not edits:
        return metadata
    meta = dict(metadata)
    names = {int(n): t for n, t in (edits.get('tracks') or {}).items()}
    if meta.get('tracks'):
        meta['tracks'] = [dict(t) for t in meta['tracks']]
        for position, track in enumerate(meta['tracks'], 1):
            number = int(track.get('index') or position)
            if names.get(number):
                track['title'] = names[number]
            if edits.get('artist'):
                track['artist'] = edits['artist']
    if edits.get('artist'):
        meta['artist'] = edits['artist']
    if edits.get('album'):
        meta['album'] = edits['album']
        if meta.get('is_playlist'):
            meta['title'] = edits['album']
    if edits.get('title') and not meta.get('is_playlist'):
        meta['title'] = edits['title']
    if edits.get('year'):
        meta['year'] = edits['year']
        # The day and month belong to the year that was wrong.
        if not str(meta.get('release_date') or '').startswith(edits['year']):
            meta['release_date'] = edits['year']
    return meta


def apply_edits_to_files(result: dict, metadata: dict, edits: dict | None,
                         download_type: str) -> None:
    """Finish what the downloader leaves in the site's wording. Blocking.

    It names and tags single and merged files from the metadata itself. Songs in
    a folder keep yt-dlp's names and tags, and MKV and WebM videos its tags.
    """
    path = Path(result.get('file_path') or '')
    if not edits or not path.exists():
        return
    common = {
        'artist': metadata.get('artist') or '', 'album': metadata.get('album') or '',
        'year': str(metadata.get('year') or ''),
        'album_artist': (metadata.get('artist') or '') if metadata.get('album') else '',
    }

    if path.is_dir() and not edits.get('artist'):
        common['artist'] = ''   # each song keeps its own; on a split they differ

    def tag(file: Path, title: str):
        if download_type == 'cover_audio':
            return   # rendered with the corrected tags
        if file.suffix.lower() in ('.mkv', '.webm'):
            retag_container(str(file), title=title, **common)
        elif path.is_dir():
            write_tags(str(file), title=title, **common)

    if path.is_file():
        tag(path, metadata.get('title') or '')
        return

    titles = {int(t.get('index') or n): t.get('title') or ''
              for n, t in enumerate(metadata.get('tracks') or [], 1)}
    renamed = {int(n) for n in (edits.get('tracks') or {})}
    for file in sorted(path.iterdir()):
        prefix = file.stem.partition(' - ')[0]
        if not file.is_file() or not prefix.isdigit():
            continue
        number = int(prefix)
        tag(file, titles.get(number, '') if number in renamed else '')
        if number in renamed and titles.get(number):
            target = file.with_name(
                f"{prefix} - {sanitize_filename(titles[number])}{file.suffix}")
            if target != file and not target.exists():
                try:
                    os.rename(file, target)
                except OSError as e:
                    app_logger.warning(f"Could not rename {file.name}: {e}")
