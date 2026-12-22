# 🎵 Median

[![Tests](https://github.com/IPurplel/Median/actions/workflows/tests.yml/badge.svg)](https://github.com/IPurplel/Median/actions/workflows/tests.yml)

> Self-hosted audio and video downloader. Paste a URL, pick a format, get your file.

Supports **YouTube**, **SoundCloud**, **Bandcamp**, and **Spotify**\* — runs entirely on your own machine with Docker.

<sub>\* Spotify's audio is DRM-protected and cannot be downloaded. Median reads the tracklist from a Spotify link and fetches the matching recordings from YouTube — see [Spotify](#-spotify).</sub>

---

## ✨ Features

| | |
|---|---|
| 🎵 **Audio** | MP3, FLAC, AAC · 128 / 192 / 256 / 320 kbps · or **Original**, which copies the source stream without re-encoding it (smaller files, no generation loss) |
| 🟢 **Spotify Links** | Paste a track, album, playlist or artist URL · the tracklist, cover art and exact durations come from Spotify, the audio from YouTube · files land properly tagged with real titles, artists, album and track numbers instead of `Song (Official Video)` · matches are picked by duration so an album version isn't swapped for the radio edit, and a shaky match is flagged rather than passed off · no account, API key or subscription needed |
| 🎬 **Video** | MP4, MKV, WebM · 1080p by default, up to 4K when the video has it · a chosen video format is always delivered as video, never quietly as MP3 · chapters and the uploader's Arabic and English subtitles are kept inside the file |
| 🖼️ **Cover + Audio** | A video made from the album art, for single tracks or full albums · MP4 / MKV / WebM · the art is never enlarged, and AAC audio goes into MP4 untouched · choosing MP4 for a SoundCloud or Bandcamp link makes this video |
| 🏷️ **Tags & Cover Art** | Title, artist, album, year, genre, and cover embedded in every format that supports it (ID3 / Vorbis / MP4 atom / MKV attachment) · WebM can't embed art, so a sidecar cover + note is provided instead |
| 🔗 **Several Links** | One row per link, each with its own format and download button |
| 👁️ **Preview** | The exact file name, picture size, sound and approximate size before you download · a note when you already downloaded the link |
| 📀 **Playlists** | Full album downloads · optional single-file merge with chapter markers · track order and chapters always match the album · SoundCloud and Bandcamp albums download three songs at a time |
| ☑️ **Pick Your Tracks** | Every track on an album is listed with a tick box — untick the songs you don't want and only the rest are downloaded · works for separate tracks and merged files alike · picked songs keep their original album track numbers |
| 🗂️ **Whole Discography** | Paste one album URL (or a Spotify artist link) and queue every album by that artist · pick which ones from a checklist · each album lands in its own folder with its own cover, tags and `description.md` · grab the lot afterwards as one zip named after the band, a folder per album · albums that failed are listed inside the archive rather than quietly missing · a batch is remembered by the server, so refreshing the page or coming back hours later still gets you the zip |
| 📥 **Sensible Delivery** | A single track, or an album merged into one file, downloads as plain playable audio — you only get a ZIP when there's genuinely more than one file to carry · large downloads stream to disk instead of being buffered in the browser, so they show real progress and can resume |
| 🔁 **Resilient Downloads** | Transient failures (expired URLs, dropped connections, `HTTP 416` from a stale resume) are retried once automatically on a clean slate · failures that a retry can't fix are recognised and not re-attempted · a **Retry** button repeats a failed download with the same options · a download cut off by a server restart carries on by itself, keeping the songs it had · **Get the missing songs** fetches only what an album lacks · half-written `.part` files are deleted when a download fails or is cancelled, and a scheduled sweep clears any stragglers |
| 🎚️ **Crossfade** | Blend merged tracks into each other (0.5–12s, audio & video) · chapter times auto-corrected for the overlap · falls back to hard cuts with a visible note when not feasible |
| 📑 **Chapters & Description** | Chapter table on finished merges with one-click *Copy for YouTube description* · optional `description.md` bundled in the zip: tracklist, lyrics, source link, release date, hashtag tags, and artist credits · in a discography zip every album gets its own, inside its folder — written a second time if the first attempt fell over, since a generated file has no copy on disk to fall back on |
| 📝 **Lyrics** | Bandcamp lyrics fetched automatically and embedded in the media tags (ID3 USLT / ©lyr / Vorbis) per track — combined into one tag for merged albums — plus included in `description.md` · cover videos also get a lyrics track you can switch on in the player, when [LRCLIB](https://lrclib.net) has timed lyrics for the song |
| 🎨 **Custom Covers** | Upload your own image · 1:1, 4:3, 16:9, 9:16, Original ratio · 480p / 720p / 1080p / Original resolution · empty space filled with the blurred cover (adjustable) or a color taken from it |
| ⏱️ **Time Remaining** | Live countdown and transfer rate while a download runs · album estimates are weighted by track length, so a 30-second interlude doesn't skew them · shown only once there's enough evidence to be worth trusting, and never for a phase whose duration isn't knowable |
| ▶️ **Player** | Listen to or watch a finished download on the page · albums play song after song |
| ✂️ **Cut Out Ads** | Optional, for YouTube and Spotify links · removes sponsor messages and the parts of a music video that aren't the song, using [SponsorBlock](https://sponsor.ajay.app) |
| 📋 **History** | Every download logged with size and format · re-download button while the file is still on the server |
| 🌈 **Themes** | Dark / light toggle plus six extra color themes cycled with one button |
| ⚠️ **Transparent Fallbacks** | Skipped tracks, crossfade fallbacks, and format limits surface as notes under the download — never silent |
| 📊 **Statistics** | Per-platform and per-artist download totals |
| 💾 **Backups** | One-click backup and restore |
| 🧹 **Auto-cleanup** | Files deleted after a configurable interval · mark files as "Keep" to exempt · discography batches are held until you collect the zip, then removed minutes later · a **Clean now** button frees everything immediately when the disk fills up, optionally including files Median has no record of, and always leaving in-progress downloads alone |
| 🔔 **Notifications** | Optional browser notification when a download finishes (needs `localhost` or HTTPS) |
| ✏️ **Edit Names** | Correct the band, album, year and song names before downloading · used in the tags, file names and `description.md` |
| ⭐ **Follow Artists** | Median checks followed Bandcamp artists for new albums and tells you · automatic download can be switched on per artist |
| 💽 **Storage** | Free space on the server, with a warning before it runs out |
| 🔄 **Reproducible updates** | yt-dlp is part of the image · Median says when a newer one is out, and `docker compose build --no-cache median && docker compose up -d` installs it |
| 🔒 **Optional Auth** | Protect your instance with a bearer token |

---

## 🚀 Quick Start

### Requirements

- Docker and Docker Compose — that's it.

### 1. Clone

```bash
git clone https://github.com/IPurplel/Median.git
cd Median
```

### 2. Configure

```bash
cp .env.example .env
```

The defaults work out of the box. See [Configuration](#️-configuration) for all options.

To run it beside another copy of Median, set these two in `.env` first. Each copy keeps its own downloads and database.

```bash
PORT=8081
MEDIAN_NAME=median2
```

### 3. Start

```bash
bash startup.sh
```

Or manually:

```bash
docker compose up -d
```

Open **http://localhost:8080** 🎉

---

### 4. The update button (optional)

```bash
sudo bash updater/install.sh
docker compose up -d
```

Median then says when a newer version is out and installs it with one press.
It needs Linux with systemd, and a folder that was cloned with git. A small
service beside the containers does the work: the site itself gets no access to
Docker and can't choose what is installed. The database is copied first, the
site stays up while the new version is built, and the version before it comes
back by itself if the new one doesn't start. `sudo bash updater/install.sh --remove`
takes the button away.

---

## ⚙️ Configuration

All options live in `.env`. None are required — the defaults are production-ready.

| Variable | Default | Description |
|---|---|---|
| `PORT` | `8080` | External port served by nginx |
| `MEDIAN_NAME` | `median` | Container name; change it to run two copies side by side |
| `ALBUM_PARALLEL_TRACKS` | `8` | Songs downloaded at once for one SoundCloud or Bandcamp album |
| `YOUTUBE_PARALLEL_TRACKS` | `5` | The same for YouTube and Spotify albums. Lower it if YouTube asks to sign in |
| `FOLLOW_CHECK_HOURS` | `6` | How often followed artists are checked for new albums |
| `YTDLP_UPDATE_CHECK` | `true` | Ask PyPI once a day whether a newer yt-dlp is out |
| `SUBTITLE_LANGUAGES` | `ar,en` | Subtitles put inside YouTube videos, when the uploader added them. Empty turns it off |
| `LYRICS_LOOKUP` | `true` | Look up timed lyrics on lrclib.net for cover videos. Sends each song's artist, title, album and length |
| `UPLOAD_FOLDER` | `/app/downloads` | Where downloaded files are stored |
| `BACKUP_FOLDER` | `/app/backups` | Where backup ZIPs are stored |
| `DATABASE_PATH` | `/app/database/median.db` | SQLite database path |
| `CLEANUP_INTERVAL` | `90` | Minutes until completed downloads are auto-deleted. Doubles as the sweep interval, so real retention is 90–180 min |
| `MAX_CONCURRENT_DOWNLOADS` | `3` | Maximum parallel downloads |
| `MAX_DISCOGRAPHY_ALBUMS` | `100` | Maximum albums a single discography download may queue |
| `MAX_SPOTIFY_PLAYLIST_TRACKS` | `200` | Maximum tracks taken from one Spotify album or playlist |
| `SPOTIFY_MATCH_CONCURRENCY` | `4` | Parallel YouTube searches when resolving a Spotify tracklist |
| `YT_MATCH_RESULTS` | `5` | Search results scored per track when matching |
| `YT_MATCH_VERIFY` | `3` | Top candidates checked for availability before giving up on a track |
| `BATCH_HOLD_HOURS` | `3` | Hours a finished discography batch is kept from auto-cleanup while waiting to be collected |
| `BATCH_DELETE_MINUTES` | `3` | Minutes after the combined zip is downloaded before the server's album copies are deleted |
| `MEDIAN_API_TOKEN` | _(unset)_ | Bearer token for the API — empty means no auth required |
| `HISTORY_RETENTION_DAYS` | `90` | Days to keep history entries (0 = keep forever) |
| `LOG_FORMAT` | `text` | `text` or `json` |

---

## 🔒 Authentication

Set `MEDIAN_API_TOKEN` in `.env` to require a bearer token on all mutating endpoints:

```bash
MEDIAN_API_TOKEN=your-secret-token
```

Every `POST`, `DELETE`, `PUT` or `PATCH` request under `/api/` must include:

```
Authorization: Bearer your-secret-token
```

Read-only `GET` endpoints (status, history, file downloads) stay open.

The token is never baked into the UI. The first time the UI hits a protected
action it asks for the token and remembers it in that browser
(`localStorage`); a wrong or rotated token is forgotten on the next `401` and
asked for again.

---

## 🌐 Supported Platforms

| Platform | Audio | Video | Playlists |
|---|:---:|:---:|:---:|
| YouTube | ✅ | ✅ | ✅ |
| SoundCloud | ✅ | ➖ | ✅ |
| Bandcamp | ✅ | ➖ | ✅ |
| Spotify | ✅\* | ➖ | ✅ |

Any site supported by [yt-dlp](https://github.com/yt-dlp/yt-dlp) may work, but only the four above are tested and officially supported.

---

## 🔑 YouTube asks to sign in

If downloads fail with **"Sign in to confirm you're not a bot"**, YouTube has
flagged the server's IP address. This is common on VPS, datacenter and VPN
addresses, and it isn't a bug in Median. The fix is to give Median cookies
from a browser that is logged in to YouTube:

1. In a private/incognito window, log in to YouTube.
2. Export the cookies for youtube.com in Netscape `cookies.txt` format, using
   an extension such as "Get cookies.txt LOCALLY". Then close that window
   without logging out, so the session stays valid.
3. Save the file as `cookies/cookies.txt` next to `docker-compose.yml`, and
   make sure the container can read it: `chmod 644 cookies/cookies.txt`.
   Median runs as an unprivileged user, so a `600` file is skipped.
4. In `.env`, set `YTDLP_COOKIES_FILE=/app/cookies/cookies.txt`, then run
   `docker compose up -d --build`. The rebuild is needed the first time after
   updating Median; afterwards, swapping in a fresh `cookies.txt` only needs
   `docker compose restart median`.

`/api/health` shows `"youtube_cookies": true` once they are loaded (the Help
window shows it too).

**Still seeing yt-dlp's raw "Use --cookies-from-browser" text in the page?**
Then the container isn't running the current code: Median replaces that text
with its own advice. Compare the running build with your checkout:

```bash
git log -1 --format=%h                        # the commit you pulled
curl -s localhost:8080/api/health | grep -o '"build":"[^"]*"'
```

If they differ (or `build` is missing), rebuild from that same folder:
`GIT_COMMIT=$(git rev-parse --short HEAD) docker compose up -d --build`
(`./startup.sh` sets `GIT_COMMIT` for you). Median
only reads the file and never writes to it. Cookies expire eventually; when
the error comes back, export a fresh file. The cookies give access to that
YouTube account, so a spare account is a good idea. `cookies/` is gitignored.

---

## 🟢 Spotify

**Spotify's audio cannot be downloaded.** It is Widevine-DRM encrypted, and no tool — Median included — can extract it.

What Median does instead is what tools like spotDL do: it reads the **metadata** from your Spotify link (song titles, artists, album, cover art, exact durations), searches YouTube for each of those recordings, and downloads them from there. **Spotify says what the music is; YouTube supplies the audio.**

**No account, API key or Premium subscription is required.** Median reads Spotify's public embed player, not the Web API — since February 2026 the official API's Development Mode requires a paid Premium subscription, so it is deliberately not used.

| Link | What happens |
|---|---|
| `/track/…` | One song, matched and downloaded |
| `/album/…` | Full tracklist, one folder, correct track numbers |
| `/playlist/…` | Same, tagged `Various Artists` when the artists differ |
| `/artist/…` | Feeds the discography picker — the album list comes from [MusicBrainz](https://musicbrainz.org), since Spotify won't serve a back catalogue without a paid key |

`spotify:album:…` URIs (what the desktop app copies) and `/intl-xx/` locale links both work.

**How matching works.** Candidates are scored on duration, title overlap and channel, and the top pick is confirmed to be downloadable before it's used — YouTube's search index lists plenty of region-locked and removed videos. Duration is weighted highest: asking for the 6:09 album version of a song won't get you the 4:09 radio edit even though the radio edit is the more "official"-looking result. `Artist - Topic` channels (the label's own uploads) are preferred, and live/cover/remix/nightcore uploads are penalised unless you asked for one.

**What to expect.** Audio quality is whatever YouTube serves — generally fine, but not Spotify's stream. Matching is a best guess: when Median isn't confident, or a song isn't on YouTube at all, it says so in a note under the download instead of quietly handing you the wrong take. Spotify-exclusive content can't be found at all.

**Fixing a wrong match.** *Wrong version?* on the finished download lists the YouTube video used for each song and the others the search found. Pick another or paste a link, and only that song is downloaded again.

---

## 📁 File Naming

Files follow the `Artist Name - Title.ext` convention. Playlists create a folder with numbered tracks:

```
Artist Name - Album Name/
  01 - Track One.mp3
  02 - Track Two.mp3
  03 - Track Three.mp3
```

Merged playlists produce a single file: `Artist Name - Album Name.mp3`

Picking only some tracks keeps their original album positions, so they still sort correctly against the full album — selecting tracks 2, 5 and 6 gives:

```
Artist Name - Album Name/
  002 - Track Two.mp3
  005 - Track Five.mp3
  006 - Track Six.mp3
```

A whole-discography download queues each album separately, so they stay organized side by side:

```
Artist Name - First Album/
  01 - Track One.mp3
  ...
Artist Name - Second Album/
  01 - Track One.mp3
  ...
```

---

## 🐳 Docker Details

The stack is two containers:

| Container | Role |
|---|---|
| `median` | FastAPI app on port 5000 (internal) |
| `median_nginx` | nginx reverse proxy, exposed on `$PORT` |

Data is stored in named Docker volumes that survive container restarts:

| Volume | Path | Contents |
|---|---|---|
| `median_downloads` | `/app/downloads` | Downloaded files |
| `median_backups` | `/app/backups` | Database backups |
| `median_database` | `/app/database` | SQLite database |
| `median_logs` | `/app/logs` | Application logs |


---

## 🔌 API

The full API is served at `/api/`. Key endpoints:

| Method | Path | Description |
|---|---|---|
| `GET` | `/api/health` | Server status, disk space, yt-dlp version, YouTube challenge stack (EJS + deno) |
| `GET` | `/api/platforms` | Platform reachability check |
| `POST` | `/api/validate` | Validate a URL and fetch metadata |
| `POST` | `/api/download` | Queue a download |
| `POST` | `/api/discography` | List every album by the artist behind a URL |
| `POST` | `/api/discography/download` | Queue one download per album, each in its own folder |
| `GET` | `/api/discography/batches` | Batches still running or waiting to be collected |
| `GET` | `/api/discography/batch/{id}` | Progress of one discography batch |
| `GET` | `/api/discography/batch/{id}/file` | Every finished album of a batch as one streamed zip |
| `GET` | `/api/download/{id}/status` | Poll download status |
| `GET` | `/api/downloads/status?ids=` | Poll many downloads in one request (used by discography batches) |
| `GET` | `/api/download/{id}/events` | Server-sent events stream for live progress |
| `POST` | `/api/download/{id}/retry` | Queue a failed download again with the same options |
| `POST` | `/api/download/{id}/redo` | Fetch the songs a finished album lacks, or swap songs: `{"sources": {"3": "https://youtu.be/…"}}` |
| `GET` | `/api/download/{id}/matches` | The YouTube video used for each Spotify song, and the alternatives |
| `GET` | `/api/download/{id}/play` | The finished file for playing in the browser, with range requests · `?track=` for one song of an album |
| `GET` | `/api/follows` | Followed artists and their new albums |
| `POST` | `/api/follows` | Follow the artist behind a Bandcamp link |
| `POST` | `/api/follows/{id}/auto` · `/check` · `/dismiss` | Automatic download on or off · look now · take new albums off the list |
| `DELETE` | `/api/follows/{id}` | Stop following |
| `POST` | `/api/download/{id}/keep` | Mark a file to skip auto-cleanup |
| `GET` | `/api/cleanup/preview` | How many files and how much space a manual cleanup would free |
| `POST` | `/api/cleanup/now` | Delete every finished download immediately (skips anything still downloading) · `?include_orphans=true` also removes files Median has no record of |
| `DELETE` | `/api/download/{id}` | Cancel a download |
| `GET` | `/api/download/{id}/file` | Download the finished result — plain audio for a single file, ZIP when there's more than one |
| `GET` | `/api/download/{id}/chapters` | Chapter list of a merged file with YouTube-ready timestamps |
| `GET` | `/api/download/{id}/description.md` | Markdown description (tracklist, source, tags, credits) |
| `GET` | `/api/queue` | Active and queued downloads |
| `GET` | `/api/history` | Completed download history |
| `GET` | `/api/statistics` | Download statistics |
| `POST` | `/api/backup` | Create a database backup |
| `GET` | `/api/backup/{id}/download` | Download a backup |
| `POST` | `/api/cover/upload` | Upload a custom cover image |
| `POST` | `/api/cover/preview` | Preview a cover with settings applied |

### Example

```bash
curl -X POST http://localhost:8080/api/download \
  -H "Content-Type: application/json" \
  -d '{
    "url": "https://soundcloud.com/artist/track",
    "download_type": "audio",
    "format": "mp3",
    "bitrate": "320"
  }'
```

---

## 🛠️ Local Development

No Docker needed for local development. You'll need **Python 3.11+** and **FFmpeg** installed on your system.

```bash
# Install dependencies
pip install -r requirements.txt

# Configure paths
export UPLOAD_FOLDER=./downloads
export BACKUP_FOLDER=./backups
export DATABASE_PATH=./median.db
export LOG_FOLDER=./logs

# Start with auto-reload
uvicorn backend.app:app --reload --port 5000
```

The frontend is served directly by FastAPI — no build step needed.

### Running the tests

```bash
pip install -r requirements.txt -r requirements-dev.txt
python -m pytest backend/tests -q
```

Use the same path variables as above — the defaults point at `/app/...`,
which only exists inside the container. The tests stub yt-dlp and ffmpeg, so
no network is needed. GitHub Actions runs them on every push and pull request.

---

## 📦 Built With

- [yt-dlp](https://github.com/yt-dlp/yt-dlp) — media extraction
- [FFmpeg](https://ffmpeg.org/) — audio/video processing and cover art merging
- [FastAPI](https://fastapi.tiangolo.com/) — web framework
- [APScheduler](https://apscheduler.readthedocs.io/) — background jobs
- [Pillow](https://python-pillow.org/) — cover image processing
- [mutagen](https://mutagen.readthedocs.io/) — audio metadata tags

---

## 📄 License

MIT
