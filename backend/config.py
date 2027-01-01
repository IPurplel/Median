from typing import Literal
from pydantic_settings import BaseSettings
from pathlib import Path


class Settings(BaseSettings):
    UPLOAD_FOLDER: str = "/app/downloads"
    BACKUP_FOLDER: str = "/app/backups"
    LOG_FOLDER: str = "/app/logs"
    DATABASE_PATH: str = "/app/database/median.db"
    CUSTOM_COVER_DIR: str = "/tmp/median_covers"
    # Uploaded covers are reusable across downloads, so they are not deleted
    # when one finishes — instead anything older than this is swept. Long
    # enough to outlive any realistic queue wait for the download using it.
    COVER_UPLOAD_TTL_HOURS: int = 24

    MAX_UPLOAD_SIZE_MB: int = 20
    MAX_URL_LENGTH: int = 2048
    MAX_PLAYLIST_TRACKS: int = 500
    # Ceiling on "download the artist's whole discography" — one queued
    # download per album, so this caps how much a single click can enqueue.
    MAX_DISCOGRAPHY_ALBUMS: int = 100

    # Spotify links carry no audio (it's DRM'd), so each track is looked up on
    # YouTube instead. That's one search per track: concurrency keeps an album
    # resolving in seconds without starving the executor the downloads share.
    SPOTIFY_MATCH_CONCURRENCY: int = 4
    # Search results to score per track. More candidates find the right version
    # of a song more often, at a linear cost in search time.
    YT_MATCH_RESULTS: int = 5
    # How many of the top-scoring candidates to confirm are actually
    # downloadable before giving up. Search lists region-locked and removed
    # videos, so the best-scoring one is not always fetchable.
    YT_MATCH_VERIFY: int = 3
    # Runner-up URLs carried alongside the chosen one. YouTube hands out
    # sporadic 403s on healthy videos; a fresh extraction usually clears it,
    # but if a video stays stubborn these give the downloader somewhere else
    # to go rather than leaving a hole in the album.
    YT_MATCH_FALLBACKS: int = 2
    # Attempts per source URL before moving to the next. yt-dlp's own `retries`
    # cannot help here — it re-requests the *same* expired URL, whereas each
    # attempt here re-extracts and gets a freshly signed one.
    TRACK_DOWNLOAD_ATTEMPTS: int = 2
    # Spotify's embed player renders long playlists in full, but a 2000-track
    # playlist is not a reasonable single download.
    MAX_SPOTIFY_PLAYLIST_TRACKS: int = 200
    # Discography albums are exempt from auto-cleanup until the combined zip is
    # collected, otherwise the earliest ones expire while the last are still
    # downloading. This releases an uncollected batch anyway, counted from when
    # its LAST album finished — never from when it was queued, which would drop
    # the hold mid-run and reintroduce the very problem it prevents.
    BATCH_HOLD_HOURS: int = 3
    # Once the combined zip has been collected the server's copies are
    # redundant, so they go on a short timer instead of the normal retention
    # window — a discography is several gigabytes worth reclaiming promptly.
    BATCH_DELETE_MINUTES: int = 3
    CORS_ORIGINS: str = "*"

    # cookies.txt (Netscape format) exported from a browser logged in to
    # YouTube. YouTube asks servers it distrusts — VPS and datacenter IPs
    # especially — to "sign in to confirm you're not a bot"; cookies are the
    # only reliable way past that. Read-only: yt-dlp never writes it back.
    YTDLP_COOKIES_FILE: str = ""

    # Does double duty: how often the cleanup job runs AND how old a completed
    # download must be to be swept. Real retention therefore lands between one
    # and two times this value. Long enough that a multi-album batch finishes
    # before its first album expires.
    CLEANUP_INTERVAL: int = 90
    # MB. 0 = let yt-dlp use each site's own chunk size (fastest).
    DOWNLOAD_CHUNK_SIZE: int = 0
    LOG_BACKUP_COUNT: int = 7
    LOG_FORMAT: Literal["text", "json"] = "text"
    COVER_CACHE_MAX_MB: int = 500

    BLURRY_PADDING_BLUR_RADIUS: int = 40
    BLURRY_PADDING_ENABLED: bool = True

    CONCATENATION_VALIDATE_BEFORE: bool = True
    CONCATENATION_CREATE_CHAPTERS: bool = True

    BACKUP_COMPRESSION_LEVEL: int = 6

    MEDIAN_API_TOKEN: str = ""
    MAX_CONCURRENT_DOWNLOADS: int = 3
    # Single SoundCloud and Bandcamp songs have places of their own: each is
    # one small file, where an album is up to ALBUM_PARALLEL_TRACKS at once.
    MAX_CONCURRENT_SONGS: int = 6
    HISTORY_RETENTION_DAYS: int = 90

    VIDEO_CODEC_H264: str = "libx264"
    VIDEO_PRESET: str = "fast"
    VIDEO_TUNE_STILL: str = "stillimage"
    VIDEO_CRF: int = 18
    AUDIO_CODEC_AAC: str = "aac"
    AUDIO_BITRATE_DEFAULT: str = "192k"

    CONCAT_AUDIO_TIMEOUT: int = 300
    CONCAT_VIDEO_TIMEOUT: int = 600
    COVER_MERGE_TIMEOUT: int = 1800

    # Cover+Audio renders a video from a single static image. A high frame rate
    # just multiplies identical frames — at 25fps a 60-min album is ~90k frames,
    # which overruns the merge timeout. 1fps is plenty for a still cover (album
    # art shows via the covr atom / sidecar cover.jpg, not the video stream).
    COVER_VIDEO_FPS: float = 1.0
    # A full picture comes this often in a cover video, and nearly nothing in
    # between. Players jump to the nearest one, so fewer make a smaller file
    # and a coarser jump.
    COVER_KEYFRAME_SECONDS: int = 30
    # Put a site's MP3 into an MP4 cover video as it is. Converting it takes
    # most of the time and makes the sound up to 2.5 times bigger, no better.
    # Turn off for a player that stays silent with MP3 inside MP4.
    COVER_KEEP_MP3: bool = True

    # Crossfade ("Merge into single file" blend between adjacent tracks).
    # Crossfade forces a re-encode (incompatible with the -c copy fast path),
    # so the concat timeouts above apply to it too.
    # Songs downloaded at the same time for one SoundCloud or Bandcamp album.
    ALBUM_PARALLEL_TRACKS: int = 8
    # The same for YouTube, also when it supplies a Spotify album.
    YOUTUBE_PARALLEL_TRACKS: int = 5

    # How often followed artists are checked for new albums.
    FOLLOW_CHECK_HOURS: int = 6

    # Ask PyPI once a day whether a newer yt-dlp is out.
    YTDLP_UPDATE_CHECK: bool = True

    # Where the site and the updater beside it leave each other word
    # (updater/install.sh). No updater, no update button.
    UPDATER_FOLDER: str = "/app/updater"

    # Subtitles to put inside YouTube videos, when the uploader added them.
    # Comma-separated language codes; empty turns it off.
    SUBTITLE_LANGUAGES: str = "ar,en"

    # Look up timed lyrics on lrclib.net for videos made from cover art. Sends
    # the artist, title, album and length of each song.
    LYRICS_LOOKUP: bool = True

    CROSSFADE_DURATION: float = 2.0          # default overlap seconds
    CROSSFADE_MIN_DURATION: float = 0.5      # UI/clamp floor
    CROSSFADE_MAX_DURATION: float = 12.0     # UI/clamp ceiling
    CROSSFADE_CURVE: str = "qsin"            # constant-power crossfade curve
    CROSSFADE_VIDEO_TRANSITION: str = "fade"  # xfade transition (smooth dissolve)
    CROSSFADE_VIDEO_FPS: int = 30            # common fps for xfade inputs
    CROSSFADE_NORMALIZE_SAMPLE_RATE: int = 44100
    CROSSFADE_MAX_TRACKS: int = 50           # above this, fall back to hard-cut concat

    ALLOWED_THUMBNAIL_HOSTS: set = {
        "i.ytimg.com", "i9.ytimg.com",
        "i1.sndcdn.com", "i2.sndcdn.com",
        "f4.bcbits.com",
        # Spotify serves art from a rotating set of CDN hostnames
        # (image-cdn-fa, image-cdn-ak, …) that all mirror i.scdn.co. Album art
        # is rewritten onto i.scdn.co by upgrade_thumbnail_url; the two others
        # cover playlist mosaics, whose ids aren't rewritable.
        "i.scdn.co", "mosaic.scdn.co", "image-cdn-ak.spotifycdn.com",
        "image-cdn-fa.spotifycdn.com",
    }

    @property
    def cors_origins_list(self) -> list:
        if self.CORS_ORIGINS.strip() == "*":
            return ["*"]
        return [o.strip() for o in self.CORS_ORIGINS.split(',') if o.strip()]

    @property
    def custom_cover_path(self) -> Path:
        return Path(self.CUSTOM_COVER_DIR)

    @property
    def max_upload_size_bytes(self) -> int:
        return self.MAX_UPLOAD_SIZE_MB * 1024 * 1024

    class Config:
        env_file = ".env"
        case_sensitive = True
        extra = "ignore"   # .env also holds Docker's own settings, like PORT


settings = Settings()


def validate_settings():
    errors = []
    if settings.CLEANUP_INTERVAL <= 0:
        errors.append("CLEANUP_INTERVAL must be positive")
    if settings.MAX_CONCURRENT_DOWNLOADS <= 0:
        errors.append("MAX_CONCURRENT_DOWNLOADS must be positive")
    if settings.MAX_CONCURRENT_SONGS <= 0:
        errors.append("MAX_CONCURRENT_SONGS must be positive")
    if settings.COVER_KEYFRAME_SECONDS <= 0:
        errors.append("COVER_KEYFRAME_SECONDS must be positive")
    if settings.MAX_UPLOAD_SIZE_MB <= 0:
        errors.append("MAX_UPLOAD_SIZE_MB must be positive")
    if settings.MAX_URL_LENGTH < 64:
        errors.append("MAX_URL_LENGTH must be at least 64")
    if settings.MAX_PLAYLIST_TRACKS <= 0:
        errors.append("MAX_PLAYLIST_TRACKS must be positive")
    if settings.MAX_DISCOGRAPHY_ALBUMS <= 0:
        errors.append("MAX_DISCOGRAPHY_ALBUMS must be positive")
    if settings.BATCH_HOLD_HOURS <= 0:
        errors.append("BATCH_HOLD_HOURS must be positive")
    if settings.BATCH_DELETE_MINUTES <= 0:
        errors.append("BATCH_DELETE_MINUTES must be positive")
    if errors:
        raise ValueError("Invalid configuration:\n" + "\n".join(f"  - {e}" for e in errors))


def ensure_directories():
    for folder in [settings.UPLOAD_FOLDER, settings.BACKUP_FOLDER, settings.LOG_FOLDER]:
        try:
            Path(folder).mkdir(parents=True, exist_ok=True)
        except PermissionError:
            pass

    try:
        Path(settings.DATABASE_PATH).parent.mkdir(parents=True, exist_ok=True)
    except PermissionError:
        pass


try:
    ensure_directories()
except Exception:
    pass
