import sqlite3
from backend.config import settings


def get_db():
    # Waits its turn: a busy disk can hold a write up for more than the usual 5 s.
    db = sqlite3.connect(settings.DATABASE_PATH, check_same_thread=False, timeout=30)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA page_size=4096")
    db.execute("PRAGMA cache_size=-64000")
    db.execute("PRAGMA synchronous=NORMAL")
    return db


def init_db():
    db = get_db()
    cursor = db.cursor()

    cursor.executescript("""
        CREATE TABLE IF NOT EXISTS downloads (
            id TEXT PRIMARY KEY,
            url TEXT NOT NULL,
            platform TEXT,
            title TEXT,
            artist TEXT,
            album TEXT,
            duration INTEGER,
            thumbnail_url TEXT,
            download_type TEXT,
            format TEXT,
            bitrate TEXT,
            status TEXT DEFAULT 'pending',
            progress REAL DEFAULT 0,
            speed TEXT,
            eta TEXT,
            file_path TEXT,
            file_size INTEGER,
            error_message TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            completed_at TIMESTAMP,
            is_playlist INTEGER DEFAULT 0,
            playlist_count INTEGER,
            is_concatenated INTEGER DEFAULT 0,
            cover_settings TEXT,
            keep_file INTEGER DEFAULT 0,
            queue_position INTEGER,
            source TEXT DEFAULT 'manual',
            warnings TEXT,
            tags TEXT,
            release_date TEXT,
            artist_url TEXT,
            include_description INTEGER DEFAULT 0,
            lyrics TEXT,
            batch_id TEXT,
            collected_at TIMESTAMP,
            media_info TEXT,
            youtube_url TEXT,
            request TEXT
        );

        CREATE TABLE IF NOT EXISTS queue (
            id TEXT PRIMARY KEY,
            download_id TEXT,
            position INTEGER,
            status TEXT DEFAULT 'waiting',
            added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            FOREIGN KEY (download_id) REFERENCES downloads(id)
        );

        CREATE TABLE IF NOT EXISTS history (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            download_id TEXT,
            url TEXT,
            title TEXT,
            artist TEXT,
            platform TEXT,
            format TEXT,
            file_size INTEGER,
            completed_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            redownload_count INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS metadata_cache (
            url TEXT PRIMARY KEY,
            data TEXT,
            cached_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            ttl INTEGER DEFAULT 86400
        );

        CREATE TABLE IF NOT EXISTS statistics (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            date TEXT,
            platform TEXT,
            artist TEXT,
            download_count INTEGER DEFAULT 1,
            total_size INTEGER DEFAULT 0,
            avg_speed REAL
        );

        CREATE TABLE IF NOT EXISTS backups (
            id TEXT PRIMARY KEY,
            filename TEXT,
            path TEXT,
            size INTEGER,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            file_count INTEGER,
            date_range TEXT
        );

        -- known: album links already seen; fresh: new ones not dismissed yet;
        -- options: what automatic downloads are made with (all JSON)
        CREATE TABLE IF NOT EXISTS follows (
            id TEXT PRIMARY KEY,
            platform TEXT,
            artist TEXT,
            page_url TEXT UNIQUE,
            auto_download INTEGER DEFAULT 0,
            options TEXT,
            known TEXT,
            fresh TEXT,
            created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            checked_at TIMESTAMP,
            error TEXT
        );

        -- Artists chosen together, waiting for their turn (see artist_groups.py)
        CREATE TABLE IF NOT EXISTS artist_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            url TEXT NOT NULL,
            name TEXT,
            options TEXT,
            state TEXT NOT NULL,
            batch_id TEXT,
            releases INTEGER DEFAULT 0,
            refusals INTEGER DEFAULT 0,
            note TEXT,
            updated_at TIMESTAMP,
            found TEXT
        );

        CREATE INDEX IF NOT EXISTS idx_downloads_status ON downloads(status);
        CREATE INDEX IF NOT EXISTS idx_downloads_created ON downloads(created_at);
        CREATE INDEX IF NOT EXISTS idx_history_completed ON history(completed_at);
        CREATE INDEX IF NOT EXISTS idx_statistics_date ON statistics(date);

        CREATE INDEX IF NOT EXISTS idx_downloads_cleanup ON downloads(status, completed_at, keep_file);
        CREATE INDEX IF NOT EXISTS idx_statistics_composite ON statistics(date, platform, artist);
    """)

    # Migration: add `source` column to downloads if missing (for upgrades)
    cols = {r['name'] for r in db.execute("PRAGMA table_info(downloads)").fetchall()}
    if 'source' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN source TEXT DEFAULT 'manual'")

    # Migration: add `warnings` column (JSON array of non-fatal fallback notes,
    # e.g. crossfade → hard cut) so they survive restarts and page reloads
    if 'warnings' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN warnings TEXT")

    # Migration: platform tags (JSON array) + raw YYYYMMDD release date,
    # used by the markdown tracklist (hashtags + "Released" line)
    if 'tags' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN tags TEXT")
    if 'release_date' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN release_date TEXT")

    # Migration: artist page URL (for the description's support link) and the
    # per-download "bundle description.md" opt-in
    if 'artist_url' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN artist_url TEXT")
    if 'include_description' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN include_description INTEGER DEFAULT 0")

    # Migration: per-track lyrics (JSON [{title, lyrics}], Bandcamp only),
    # rendered into description.md after the tracklist
    if 'lyrics' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN lyrics TEXT")

    # Migration: groups the albums queued by one "download every album by this
    # artist" click, so they can be tracked and zipped together afterwards
    if 'batch_id' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN batch_id TEXT")
    # Outside the migration branch: a fresh install already has the column
    # from CREATE TABLE, so the index used to be created only on upgrades.
    db.execute(
        "CREATE INDEX IF NOT EXISTS idx_downloads_batch ON downloads(batch_id)"
    )

    # Migration: when a batch's combined zip was collected. Once the user has
    # the archive the server copies are redundant, so these are swept on a
    # short timer of their own rather than the normal retention window.
    if 'collected_at' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN collected_at TIMESTAMP")

    # Migration: what the finished file really holds (JSON: container, size of
    # the picture, codecs), shown on the finished card
    if 'media_info' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN media_info TEXT")

    # Migration: the YouTube link a band puts on its Bandcamp page, for
    # description.md
    if 'youtube_url' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN youtube_url TEXT")

    # Migration: the releases on an artist's page (JSON), shown before they are
    # downloaded
    if 'found' not in {r['name'] for r in db.execute("PRAGMA table_info(artist_queue)").fetchall()}:
        db.execute("ALTER TABLE artist_queue ADD COLUMN found TEXT")

    # Migration: everything a job was started with (JSON), so a failed one can
    # be retried as it was. Cleared once the job succeeds.
    if 'request' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN request TEXT")

    # Migration: which YouTube upload each Spotify song came from, and what else
    # the search found (JSON), so another version can be picked
    if 'matches' not in cols:
        db.execute("ALTER TABLE downloads ADD COLUMN matches TEXT")

    # Migration: drop legacy watched_urls table
    db.execute("DROP TABLE IF EXISTS watched_urls")

    # Migration: drop unused chapter_data column (chapters are embedded in the
    # media file itself, never stored in the DB)
    if 'chapter_data' in cols:
        db.execute("ALTER TABLE downloads DROP COLUMN chapter_data")

    interrupted = [r['id'] for r in db.execute(
        "SELECT id FROM downloads WHERE status IN ('downloading', 'queued') "
        "ORDER BY created_at")]

    # Mark any downloads stuck in 'downloading' or 'queued' from a previous run as errored
    db.execute("""
        UPDATE downloads SET status = 'error', error_message = 'Interrupted by server restart'
        WHERE status IN ('downloading', 'queued')
    """)

    db.commit()
    db.close()
    return interrupted


def row_to_dict(row):
    if row is None:
        return None
    return dict(row)
