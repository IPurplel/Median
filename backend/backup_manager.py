import asyncio
import os
import shutil
import sqlite3
import tempfile
import uuid
import zipfile
from datetime import datetime
from pathlib import Path
from typing import Optional, List
from backend.config import settings
from backend.db_models import get_db, row_to_dict
from backend.logger import app_logger
from backend.utils.validators import detect_platform

# Where a backup holds the database. Files of downloads never start with "_".
DATABASE_IN_ZIP = '_median/database.db'
_SPACE_TO_LEAVE = 512 * 1024 ** 2


class BackupError(Exception):
    """Said to the user as it is."""


async def create_backup(
    date_from: Optional[str] = None,
    date_to: Optional[str] = None
) -> dict:
    backup_id = str(uuid.uuid4())
    backup_dir = Path(settings.BACKUP_FOLDER)
    backup_dir.mkdir(parents=True, exist_ok=True)

    timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
    # A second-resolution stamp alone lets two backups started in the same
    # second target one path — the second overwrites the first while both DB
    # rows point at it, and deleting either removes the shared file (BE-009).
    archive_name = f"median_backup_{timestamp}_{backup_id[:8]}.zip"
    archive_path = backup_dir / archive_name

    download_dir = Path(settings.UPLOAD_FOLDER)
    files_to_backup = []

    if date_from or date_to:
        # Only back up files belonging to downloads within the given date range
        db = get_db()
        try:
            where_parts = ["status = 'completed'", "file_path IS NOT NULL"]
            params: list = []
            if date_from:
                where_parts.append("DATE(completed_at) >= ?")
                params.append(date_from)
            if date_to:
                where_parts.append("DATE(completed_at) <= ?")
                params.append(date_to)

            rows = db.execute(
                f"SELECT file_path FROM downloads WHERE {' AND '.join(where_parts)}",
                params
            ).fetchall()
        finally:
            db.close()

        seen: set = set()
        for row in rows:
            fp = row['file_path']
            if not fp:
                continue
            path = Path(fp)
            if path.is_file() and fp not in seen:
                seen.add(fp)
                files_to_backup.append(path)
            elif path.is_dir():
                for f in path.rglob('*'):
                    key = str(f)
                    if f.is_file() and not f.name.startswith('.') and key not in seen:
                        seen.add(key)
                        files_to_backup.append(f)
    elif download_dir.exists():
        for f in download_dir.rglob('*'):
            # Checked on every path part, not just the name: `.cover_cache/`
            # (up to COVER_CACHE_MAX_MB of rendered covers) and an in-flight
            # merge's `_concat_*/track_000.mp3` slipped through before (BE-027).
            rel_parts = f.relative_to(download_dir).parts
            if f.is_file() and not any(p.startswith(('.', '_')) for p in rel_parts):
                files_to_backup.append(f)

    loop = asyncio.get_running_loop()

    def _create_zip():
        with tempfile.TemporaryDirectory(dir=backup_dir) as tmp:
            _write_zip(Path(tmp) / 'database.db')
        return len(files_to_backup), archive_path.stat().st_size

    def _write_zip(snapshot: Path):
        source, copy = get_db(), sqlite3.connect(snapshot)
        try:
            source.backup(copy)   # consistent, even during a download
        finally:
            copy.close()
            source.close()
        with zipfile.ZipFile(
            str(archive_path), 'w',
            compression=zipfile.ZIP_DEFLATED,
            compresslevel=settings.BACKUP_COMPRESSION_LEVEL
        ) as zf:
            zf.comment = os.fsencode(download_dir)   # what the paths in it start with
            zf.write(snapshot, DATABASE_IN_ZIP)
            for f in files_to_backup:
                try:
                    arc_name = f.relative_to(download_dir)
                except ValueError:
                    arc_name = f.name
                zf.write(str(f), str(arc_name))

    file_count, archive_size = await loop.run_in_executor(None, _create_zip)

    db = get_db()
    try:
        db.execute("""
            INSERT INTO backups (id, filename, path, size, file_count, date_range)
            VALUES (?, ?, ?, ?, ?, ?)
        """, (
            backup_id, archive_name, str(archive_path),
            archive_size, file_count,
            f"{date_from or 'all'} to {date_to or 'now'}"
        ))
        db.commit()
    finally:
        db.close()

    app_logger.info(f"Backup created: {archive_name} ({file_count} files, {archive_size} bytes)")

    return {
        'id': backup_id,
        'filename': archive_name,
        'path': str(archive_path),
        'size': archive_size,
        'file_count': file_count,
    }


def get_backup_list() -> List[dict]:
    db = get_db()
    try:
        rows = db.execute(
            "SELECT * FROM backups ORDER BY created_at DESC"
        ).fetchall()
        backups = [row_to_dict(r) for r in rows]

        for b in backups:
            b['exists'] = os.path.exists(b.get('path', ''))

        return backups
    finally:
        db.close()


def delete_backup(backup_id: str) -> bool:
    db = get_db()
    try:
        row = db.execute("SELECT path FROM backups WHERE id = ?", (backup_id,)).fetchone()
        if row:
            path = row['path']
            if os.path.exists(path):
                os.remove(path)
            db.execute("DELETE FROM backups WHERE id = ?", (backup_id,))
            db.commit()
            return True
        return False
    finally:
        db.close()


# ── Restore ──────────────────────────────────────────────────────────────────
# Only adds what is missing: nothing on the site is replaced or deleted, so
# restoring twice, or restoring an old backup, can do no harm.

def _backup_path(backup_id: str) -> Path:
    db = get_db()
    try:
        row = db.execute("SELECT path FROM backups WHERE id = ?", (backup_id,)).fetchone()
    finally:
        db.close()
    if not row or not Path(row['path']).exists():
        raise BackupError("This backup's file is gone.")
    return Path(row['path'])


def _add_rows(db, table: str, rows: List[dict]) -> int:
    if not rows:
        return 0
    have = {c['name'] for c in db.execute(f"PRAGMA table_info({table})")}
    added = 0
    for row in rows:
        names = [n for n in row if n in have]
        added += db.execute(
            f"INSERT OR IGNORE INTO {table} ({', '.join(names)}) "
            f"VALUES ({', '.join('?' * len(names))})", [row[n] for n in names]).rowcount
    return added


def _read_snapshot(path: Path) -> dict:
    """The rows worth keeping. The file may come from anywhere, so nothing in
    it is trusted: paths are checked again below, links here."""
    db = sqlite3.connect(f'file:{path}?mode=ro&immutable=1', uri=True)
    db.row_factory = sqlite3.Row
    try:
        db.execute("PRAGMA trusted_schema=OFF")
        downloads = [dict(r) for r in db.execute(
            "SELECT * FROM downloads WHERE status IN ('completed', 'cleaned')")]
        history = [dict(r) for r in db.execute("SELECT * FROM history")]
        follows = []
        if db.execute("SELECT 1 FROM sqlite_master WHERE name = 'follows'").fetchone():
            follows = [dict(r) for r in db.execute("SELECT * FROM follows")
                       if detect_platform(r['page_url'] or '') == 'bandcamp']
        return {'downloads': downloads, 'history': history, 'follows': follows}
    except sqlite3.Error as e:
        raise BackupError("The database in this backup can't be read.") from e
    finally:
        db.close()


def _restore(archive: Path) -> dict:
    root = Path(settings.UPLOAD_FOLDER).resolve()
    root.mkdir(parents=True, exist_ok=True)
    try:
        zf = zipfile.ZipFile(archive)
    except zipfile.BadZipFile as e:
        raise BackupError("This isn't a Median backup.") from e
    with zf, tempfile.TemporaryDirectory(dir=settings.BACKUP_FOLDER) as tmp:
        try:
            inside = zf.getinfo(DATABASE_IN_ZIP)
        except KeyError as e:
            raise BackupError("This backup holds only files, no database. Download it "
                              "to get the files.") from e

        members = {}
        for info in zf.infolist():
            target = (root / info.filename).resolve()
            if not info.is_dir() and info is not inside and target.is_relative_to(root) \
                    and not info.filename.startswith(('.', '_')):
                members[target] = info

        def room_for(size: int, folder):
            if shutil.disk_usage(folder).free < size + _SPACE_TO_LEAVE:
                raise BackupError("There isn't enough free space to restore this backup.")

        room_for(inside.file_size, tmp)
        snapshot = Path(tmp) / 'database.db'
        with zf.open(inside) as src, open(snapshot, 'wb') as dst:
            shutil.copyfileobj(src, dst)
        found = _read_snapshot(snapshot)

        db = get_db()
        try:
            finished = {r['id']: Path(r['file_path']).resolve() for r in db.execute(
                "SELECT id, file_path FROM downloads WHERE status = 'completed'")
                if r['file_path'] and os.path.exists(r['file_path'])}
            busy = {r['id'] for r in db.execute(
                "SELECT id FROM downloads WHERE status IN ('queued', 'downloading')")}

            def here(path: str) -> Path:
                """Where it goes on this server, which may keep downloads elsewhere."""
                if zf.comment and Path(path).is_relative_to(os.fsdecode(zf.comment)):
                    path = root / Path(path).relative_to(os.fsdecode(zf.comment))
                return Path(path).resolve()

            # Which files belong to which download, and are not here any more.
            wanted, back = {}, []
            for row in found['downloads']:
                row['request'] = None
                row['batch_id'] = row['collected_at'] = None
                path = here(row['file_path']) if row.get('file_path') else None
                mine = {}
                if row['status'] == 'completed' and path and path != root \
                        and path.is_relative_to(root):
                    mine = {t: i for t, i in members.items()
                            if t == path or path in t.parents}
                missing = {t: i for t, i in mine.items() if not t.exists()}
                # An album that is still here can have lost some of its songs.
                if mine and row['id'] not in busy and (
                        row['id'] not in finished
                        or missing and finished[row['id']] == path):
                    wanted.update(missing)
                    back.append(row)
                    # Old files would be cleaned up again within the hour.
                    row['file_path'], row['keep_file'] = str(path), 1
                else:
                    row['status'], row['file_path'], row['keep_file'] = 'cleaned', None, 0

            room_for(sum(i.file_size for i in wanted.values()), root)
            for target, info in wanted.items():
                target.parent.mkdir(parents=True, exist_ok=True)
                part = Path(tmp) / 'part'
                with zf.open(info) as src, open(part, 'wb') as dst:
                    shutil.copyfileobj(src, dst, 1024 * 1024)
                shutil.move(part, target)

            known = {(r['download_id'], r['url'], r['completed_at']) for r in db.execute(
                "SELECT download_id, url, completed_at FROM history")}
            history = [{k: v for k, v in r.items() if k != 'id'} for r in found['history']
                       if (r['download_id'], r['url'], r['completed_at']) not in known]
            _add_rows(db, 'downloads', found['downloads'])
            for row in back:
                db.execute("UPDATE downloads SET status = 'completed', file_path = ?, "
                           "keep_file = 1, batch_id = NULL WHERE id = ?",
                           (row['file_path'], row['id']))
            result = {
                'history': _add_rows(db, 'history', history),
                'follows': _add_rows(db, 'follows', found['follows']),
                'downloads': len(back),
            }
            db.commit()
        finally:
            db.close()
    app_logger.info(f"Backup restored: {result}")
    return result


async def restore_backup(backup_id: str) -> dict:
    path = _backup_path(backup_id)
    try:
        return await asyncio.get_running_loop().run_in_executor(None, _restore, path)
    except (zipfile.BadZipFile, sqlite3.Error, KeyError) as e:
        app_logger.error(f"Backup {backup_id} not restored: {e!r}")
        raise BackupError("This backup is damaged and can't be restored.") from e


async def add_backup(chunks) -> dict:
    """Put a backup saved elsewhere on the list. It is written as it arrives."""
    folder = Path(settings.BACKUP_FOLDER)
    folder.mkdir(parents=True, exist_ok=True)
    backup_id = str(uuid.uuid4())
    name = f"median_backup_{datetime.now().strftime('%Y%m%d_%H%M%S')}_{backup_id[:8]}.zip"
    path, part = folder / name, folder / f'.{name}.part'
    loop = asyncio.get_running_loop()
    try:
        size = 0
        with open(part, 'wb') as f:
            async for chunk in chunks:
                if shutil.disk_usage(folder).free < len(chunk) + _SPACE_TO_LEAVE:
                    raise BackupError("There isn't enough free space for this backup.")
                await loop.run_in_executor(None, f.write, chunk)
                size += len(chunk)
        try:
            with zipfile.ZipFile(part) as zf:
                zf.getinfo(DATABASE_IN_ZIP)
                count = sum(not i.is_dir() for i in zf.infolist()) - 1
        except (zipfile.BadZipFile, KeyError) as e:
            raise BackupError("This isn't a backup that can be restored.") from e
        os.replace(part, path)
    finally:
        part.unlink(missing_ok=True)

    db = get_db()
    try:
        db.execute("INSERT INTO backups (id, filename, path, size, file_count, date_range) "
                   "VALUES (?, ?, ?, ?, ?, 'uploaded')", (backup_id, name, str(path), size, count))
        db.commit()
    finally:
        db.close()
    return {'id': backup_id, 'filename': name, 'size': size, 'file_count': count}
