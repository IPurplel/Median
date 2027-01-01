# 🎵 Median

[![Tests](https://github.com/IPurplel/Median/actions/workflows/tests.yml/badge.svg)](https://github.com/IPurplel/Median/actions/workflows/tests.yml)

> Self-hosted audio and video downloader. Paste a link, pick a format, get your file.

Works with **YouTube**, **SoundCloud**, **Bandcamp** and **Spotify**\*, and runs entirely on your own machine with Docker.

<sub>\* Spotify's audio is DRM-protected and can't be downloaded. Median reads the tracklist from a Spotify link and gets the matching recordings from YouTube. See [Spotify](#-spotify).</sub>

<p>
  <img src="docs/images/desktop.png" alt="An album in Median on a computer: cover, names, the exact files it will make and the songs to pick" width="66%">
  <img src="docs/images/phone.png" alt="The same album on a phone" width="20.5%">
</p>

[Features](#-features) · [Quick start](#-quick-start) · [Update button](#-the-update-button) · [Configuration](#️-configuration) · [Spotify](#-spotify) · [YouTube sign-in](#-youtube-asks-to-sign-in) · [API](#-api)

---

## ✨ Features

### What you can download

| | |
|---|---|
| 🎵 **Audio** | MP3, FLAC or AAC at 128 to 320 kbps, or **Original**, which keeps the site's own sound without converting it. When the site has less than you chose, Median says so |
| 🎬 **Video** | MP4, MKV or WebM. 1080p unless you choose another size, up to 4K when the video has it. YouTube videos keep their chapters, and their Arabic and English subtitles when the uploader added them |
| 🖼️ **Cover + Audio** | A video made from the cover art, for one song or a whole album. The cover is never enlarged. MP4 from a SoundCloud or Bandcamp link makes this video |
| 📀 **Albums and playlists** | As separate songs, or merged into one file with chapters. Up to 8 songs at a time from SoundCloud and Bandcamp, 5 from YouTube and Spotify |
| 🗂️ **Whole discography** | Every album and single by an artist from the link of any album or song. Pick the ones you want and get them in one ZIP, a folder for each |
| 👥 **Artists you follow on Bandcamp** | Type your Bandcamp username and pick from the artists you follow there, each with its picture and genre, or tick as many as you like. Median first reads their pages and shows how many releases each has, and downloads nothing until you confirm it. A label's page only counts for what the label itself released: releases by other artists are listed but left out, unless you ask for them, and so is what Median downloaded before. Then it takes the artists one after another, also with the page closed, and puts them in one zip with a folder per artist. When the disk is almost full it pauses until you save what is ready. No password needed. Genres are looked up slowly, about one a second, and remembered |
| 🟢 **Spotify links** | Songs, albums, playlists and artists, with Spotify's names, cover and track numbers. No account needed |
| 🔗 **Several links** | A row for each link, with its own format and download button |

### Before you download

| | |
|---|---|
| 👁️ **Preview** | The exact file name, picture size, sound and approximate size, and a note when you already have it |
| ☑️ **Pick your songs** | Untick what you don't want. The rest keep their numbers on the album |
| ✏️ **Edit names** | Correct the band, album, year and song names. Used in the tags, the file names and `description.md` |
| 🎨 **Your own cover** | For cover videos: upload a picture, choose its shape and size, and fill the empty space with the blurred cover or a color from it |
| 🎚️ **Crossfade** | Blend the songs of a merged file into each other, 0.5 to 12 seconds |
| ✂️ **Cut out ads** | For YouTube and Spotify links, off by default. Removes sponsor messages, "subscribe" reminders and the parts of a music video that aren't the song. It uses [SponsorBlock](https://sponsor.ajay.app), where viewers mark these parts, so a video nobody has marked stays whole. A real video is encoded again to cut it exactly, which takes longer |

### What you get

| | |
|---|---|
| 🏷️ **Tags and cover** | Title, artist, album, year, genre, track number and cover inside the file. On Bandcamp the genre is the one the band chose, not its first tag. WebM can't hold a cover, so WebM albums get it as a picture beside the songs |
| 📝 **Lyrics** | Bandcamp lyrics go into the tags. Cover videos also get lyrics you can switch on in your player, when [LRCLIB](https://lrclib.net) has them with timing |
| 📑 **Description** | An optional `description.md` with the tracklist, lyrics, links, release date and credits. Merged albums have their chapters ready to copy for YouTube |
| 📥 **Simple files** | One file comes as it is, and more than one as a ZIP. An interrupted download can go on where it stopped, except the ZIP of a whole discography |
| ▶️ **Player** | Listen to or watch the result on the page |

### Looking after itself

| | |
|---|---|
| 🔁 **Second chances** | A failed download is tried again, has a **Retry** button, and carries on after a server restart. **Get the missing songs** fetches only what an album lacks, and **Wrong version?** swaps a Spotify match |
| ⚠️ **Nothing in silence** | Skipped songs, fallbacks and limits are written under the download |
| ⭐ **Follow artists** | Tells you about new albums of the Bandcamp artists you follow, and downloads them if you switch that on |
| 🔄 **Update button** | Says when a new version of Median is out and installs it with one press. [It needs one command first](#-the-update-button) |
| 🧹 **Cleanup** | Files are deleted after 90 to 180 minutes unless you press **Keep**. **Clean now**, beside the free space, deletes everything downloads left behind at once, and Median warns before the disk is full |
| 💾 **Backup and restore** | Your files, history and followed artists in one ZIP. Restoring only adds what is missing, on this server or another one |
| 📊 **History and statistics** | Everything you downloaded, by site and by artist |
| 🔔 **Notifications** | When a download finishes. Browsers only allow this on `localhost` or HTTPS, so not on an address like `http://192.168.1.10:8080` |
| 🌈 **Themes** | Dark, light and six color themes, on computers, tablets and phones |
| 🔒 **Password** | Optional. Protects everything that changes something with a token |

---

## 🚀 Quick start

You only need Docker with Docker Compose, and 10 GB of disk. If Median gets a virtual machine or container of its own, make its disk 10 GB, and larger if you download long albums or videos: files stay until they are cleaned up.

```bash
git clone https://github.com/IPurplel/Median.git
cd Median
bash startup.sh
```

Then open **http://localhost:8080** 🎉

The script makes the `.env` file for you, and the defaults work as they are. To do it by hand: `cp .env.example .env`, then `docker compose up -d`.

To run it beside another copy of Median, set these two in `.env` first. Each copy keeps its own downloads and database.

```bash
PORT=8081
MEDIAN_NAME=median2
```

---

## 🔄 The update button

Run this once in Median's folder:

```bash
sudo bash updater/install.sh
docker compose up -d
```

It needs Linux with systemd, and a folder that was cloned with git. A small
service beside the containers does the work: the site itself gets no access to
Docker and can't choose what is installed. The database is copied first, the
site stays up while the new version is built, and the version before it comes
back by itself if the new one doesn't start. `sudo bash updater/install.sh --remove`
takes the button away.

Without the button, update by hand:

```bash
git pull
bash startup.sh
```

If downloads start failing, a newer yt-dlp often helps. Median says when one is
out, and this installs it: `docker compose build --no-cache median && docker compose up -d`

---

## ⚙️ Configuration

All options live in `.env`, and none are required. After a change, run `docker compose up -d`.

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
| `MAX_CONCURRENT_SONGS` | `6` | The same for single SoundCloud and Bandcamp songs, which have places of their own |
| `COVER_KEYFRAME_SECONDS` | `30` | How often a cover video holds a full picture. More often makes a bigger file, less often a coarser jump in some players |
| `COVER_KEEP_MP3` | `true` | Put the site's MP3 into an MP4 cover video as it is: smaller and much faster. Set `false` if a player shows the picture but stays silent |
| `MAX_DISCOGRAPHY_ALBUMS` | `100` | Maximum albums a single discography download may queue |
| `MAX_SPOTIFY_PLAYLIST_TRACKS` | `200` | Maximum tracks taken from one Spotify album or playlist |
| `SPOTIFY_MATCH_CONCURRENCY` | `4` | Parallel YouTube searches when resolving a Spotify tracklist |
| `YT_MATCH_RESULTS` | `5` | Search results scored per track when matching |
| `YT_MATCH_VERIFY` | `3` | Top candidates checked for availability before giving up on a track |
| `BATCH_HOLD_HOURS` | `3` | Hours a finished discography batch is kept from auto-cleanup while waiting to be collected |
| `BATCH_DELETE_MINUTES` | `3` | Minutes after the combined zip is downloaded before the server's album copies are deleted |
| `YTDLP_COOKIES_FILE` | _(unset)_ | Cookies for [YouTube's sign-in check](#-youtube-asks-to-sign-in) |
| `MEDIAN_API_TOKEN` | _(unset)_ | Token that protects the site. Empty means anyone who can open it can use it |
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

Any site supported by [yt-dlp](https://github.com/yt-dlp/yt-dlp) may work, but only the four above are tested.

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
| `/artist/…` | Feeds the discography picker — the list of albums and singles comes from [MusicBrainz](https://musicbrainz.org), since Spotify won't serve a back catalogue without a paid key |

`spotify:album:…` URIs (what the desktop app copies) and `/intl-xx/` locale links both work.

**How matching works.** Candidates are scored on duration, title overlap and channel, and the top pick is confirmed to be downloadable before it's used — YouTube's search index lists plenty of region-locked and removed videos. Duration is weighted highest: asking for the 6:09 album version of a song won't get you the 4:09 radio edit even though the radio edit is the more "official"-looking result. `Artist - Topic` channels (the label's own uploads) are preferred, and live/cover/remix/nightcore uploads are penalised unless you asked for one.

**What to expect.** Audio quality is whatever YouTube serves — generally fine, but not Spotify's stream. Matching is a best guess: when Median isn't confident, or a song isn't on YouTube at all, it says so in a note under the download instead of quietly handing you the wrong take. Spotify-exclusive content can't be found at all.

**Fixing a wrong match.** *Wrong version?* on the finished download lists the YouTube video used for each song and the others the search found. Pick another or paste a link, and only that song is downloaded again.

---

## 📁 File Naming

Files follow the `Artist Name - Title.ext` convention. In the ZIP you download, an album's songs have their names alone, in album order:

```
Artist Name - Album Name.zip
  Track One.mp3
  Track Two.mp3
  Track Three.mp3
```

Most programs sort files by name, so sort by date to see them in album order. The track number is in each song's tags, so music players keep the order.

On the server, albums and playlists have numbered songs:

```
Artist Name - Album Name/
  001 - Track One.mp3
  002 - Track Two.mp3
  003 - Track Three.mp3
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
  001 - Track One.mp3
  ...
Artist Name - Second Album/
  001 - Track One.mp3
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
| `median_backups` | `/app/backups` | Backups, and copies of the database from before each update |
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
| `POST` | `/api/discography` | List every album and single by the artist behind a URL |
| `POST` | `/api/bandcamp/following` | The artists a Bandcamp account follows: `{"user": "name"}`, with `"refresh": true` to ask again instead of using the saved list |
| `POST` | `/api/bandcamp/artists` | Read the pages of several Bandcamp artists: `{"artists": [{"url": "...", "name": "..."}]}` plus the options of `/api/download`. `GET` shows how far it is |
| `GET` | `/api/bandcamp/artists/review` | What was found for each artist, when they are all read |
| `POST` | `/api/bandcamp/artists/confirm` | Download it: `{"leave_out": [ids], "with_others": [ids], "again": false}`, all optional |
| `GET` | `/api/bandcamp/artists/file` | Every artist that is ready as one zip, a folder per artist |
| `POST` | `/api/bandcamp/artists/stop` · `/continue` | Stop all of it, keeping what is finished, or go on after a pause |
| `POST` | `/api/bandcamp/genres` | Genres of up to 12 artists on that list: `{"user": "name", "ids": [582520458]}` |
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
| `POST` | `/api/cleanup/now` | Delete every finished download and the saved cover pictures immediately (skips anything still downloading) · `?include_orphans=true` also removes files Median has no record of |
| `DELETE` | `/api/download/{id}` | Cancel a running download |
| `GET` | `/api/download/{id}/file` | Download the finished result: one file as it is, or a ZIP when there's more than one. Supports ranges |
| `GET` | `/api/download/{id}/chapters` | Chapter list of a merged file with YouTube-ready timestamps |
| `GET` | `/api/download/{id}/description.md` | Markdown description (tracklist, source, tags, credits) |
| `GET` | `/api/queue` | Active and queued downloads |
| `GET` | `/api/history` | Completed download history |
| `GET` | `/api/statistics` | Download statistics |
| `GET` · `POST` | `/api/backup` | List the backups · make one of the files, history and followed artists |
| `GET` | `/api/backup/{id}/download` | Download a backup |
| `POST` | `/api/backup/upload` | Add a saved backup to the list, with the ZIP as the request body |
| `POST` | `/api/backup/{id}/restore` | Bring back what is missing from a backup |
| `DELETE` | `/api/backup/{id}` | Delete a backup |
| `GET` · `POST` | `/api/update` | Whether a new version is out · install it (with the update button set up) |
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
which only exists inside the container. The tests need ffmpeg but no network. GitHub Actions runs them on every push and pull request.

Bugs that were found and fixed are described in [docs/BUG_REGISTRY.md](docs/BUG_REGISTRY.md).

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

[MIT](LICENSE)
