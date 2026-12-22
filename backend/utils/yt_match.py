"""Find the YouTube upload that corresponds to a known recording.

Spotify tells Median what a song *is* (title, artist, exact duration) but not
where to get it. This module bridges that gap: it searches YouTube and scores
the candidates, because "first search result" is wrong often enough to matter.

Duration is the strongest signal available and is weighted accordingly. A
worked example from the real search results for Daft Punk's "Get Lucky": the
top hit is the official audio at 4:09, the *album* version Spotify lists is
6:09, and a live Grammy medley also charts. Only the length tells them apart —
ranking by apparent officialness would quietly hand back the radio edit.

Without an ISRC (Spotify's embed player doesn't expose one) every match is a
best guess. Each result therefore carries a confidence, and anything below
CONFIDENT is reported to the user rather than silently accepted.
"""
import asyncio
import re
import unicodedata
from enum import Enum
from typing import Optional

from backend.config import settings
from backend.logger import app_logger
from backend.utils.ydl_opts_builder import new_ydl, is_bot_check

# Below this, the caller warns the user that the match may be the wrong version.
CONFIDENT = 0.55

# Past this many seconds apart, two recordings are not the same take — a radio
# edit, an extended mix or a live rendition, but not what was asked for.
MAX_DURATION_DELTA = 20

# Words that mark a *different* rendition. Only penalised when the wanted title
# doesn't contain them too: someone asking for "Live at Wembley" or a song
# genuinely called "Remix" should not be fighting their own search terms.
_VARIANT_WORDS = (
    'live', 'cover', 'remix', 'karaoke', 'instrumental', 'acoustic',
    'nightcore', 'sped up', 'slowed', 'reverb', '8d', 'bass boosted',
    'reaction', 'tutorial', 'mashup', 'medley', 'concert', 'session',
)

# Noise in YouTube titles that carries no identifying information.
_NOISE_WORDS = {
    'official', 'video', 'audio', 'lyrics', 'lyric', 'music', 'hd', 'hq',
    'k', '4k', '1080p', 'mv', 'full', 'the', 'a', 'an', 'ft', 'feat',
    'featuring', 'with', 'and', 'explicit', 'remastered', 'visualizer',
}

_WORD_RE = re.compile(r"[^\W_]+")

# Labels Spotify adds to a title that an upload of the same song rarely has.
_GUEST_RE = re.compile(
    r"\s*[(\[](?:feat\.?|ft\.?|featuring|with)\s([^)\]]*)[)\]]", re.IGNORECASE)
_LABEL_RE = re.compile(
    r"\s+-\s+(?:\d{4}\s+)?(?:digital\s+)?remaster(?:ed)?(?:\s+version)?(?:\s+\d{4})?\s*$"
    r"|\s*[(\[](?:\d{4}\s+)?(?:digital\s+)?remaster(?:ed)?(?:\s+\d{4})?[)\]]",
    re.IGNORECASE)

# Arabic letters that are typed interchangeably. Hamzas and vowel marks are
# already gone by then, with the accents of other languages.
_SAME_LETTER = str.maketrans({'ى': 'ي', 'ة': 'ه', 'ـ': None})


def _plain(text: str) -> str:
    """Lowercase, without accents: "Beyoncé" and "beyonce" are one word."""
    decomposed = unicodedata.normalize('NFKD', (text or '').casefold())
    kept = ''.join(c for c in decomposed if not unicodedata.combining(c))
    # Recomposed, or a Korean syllable would stay in pieces.
    return unicodedata.normalize('NFC', kept).replace("'", '').replace('’', '').translate(_SAME_LETTER)


def _tokens(text: str) -> set:
    """Comparable word set: punctuation-free, accent-free, noise removed."""
    return {w for w in _WORD_RE.findall(_plain(text)) if w not in _NOISE_WORDS}


def _core_title(title: str) -> str:
    """The song's own name, without guests or remaster labels."""
    bare = _LABEL_RE.sub('', _GUEST_RE.sub('', title or ''))
    return bare.strip() or (title or '')


def _guests(title: str) -> set:
    return _tokens(' '.join(_GUEST_RE.findall(title or '')))


def _coverage(wanted: set, found: set, text: str = '') -> float:
    """How much of the wanted title the candidate accounts for (0..1).

    Japanese and Chinese put no spaces between words, so their words are looked
    for inside `text`, the candidate's plain title.
    """
    if not wanted:
        return 0.0
    hits = sum(1 for w in wanted if w in found or (_unspaced(w) and w in text))
    return hits / len(wanted)


def _unspaced(word: str) -> bool:
    return any('\u3040' <= c <= '\u30ff' or '\u4e00' <= c <= '\u9fff' for c in word)


def _variants(text: str) -> set:
    """The rendition words in a title. Whole words: "Alive" is not live, but
    "Remixes" and "covered by" do count."""
    plain = _plain(text)
    return {w for w in _VARIANT_WORDS if re.search(rf'\b{w}(?:s|es|ed)?\b', plain)}


def _is_topic_channel(channel: str) -> bool:
    """YouTube's auto-generated 'Artist - Topic' channels.

    These are uploaded by the label's distributor, not a fan: they carry the
    clean master with no intro, outro or video soundtrack over the top. When
    one exists it is nearly always the right answer.
    """
    return (channel or '').strip().lower().endswith('- topic')


def score_candidate(candidate: dict, title: str, artist: str,
                    duration: int = 0) -> float:
    """0..1 confidence that `candidate` is the recording described.

    Returns 0 for candidates that are disqualified outright.
    """
    cand_title = candidate.get('title') or ''
    channel = candidate.get('channel') or candidate.get('uploader') or ''
    cand_duration = int(candidate.get('duration') or 0)

    if not cand_title or not (candidate.get('url') or candidate.get('id')):
        return 0.0

    # A stream that never ends is never a song.
    if (candidate.get('live_status') or '') in ('is_live', 'is_upcoming'):
        return 0.0

    wanted_title = _tokens(_core_title(title)) or set(_WORD_RE.findall(_plain(title)))
    wanted_artist = _tokens(artist)
    plain_title = _plain(cand_title)
    # Every word, or a song called "The Video" could never be found.
    found = set(_WORD_RE.findall(plain_title))
    found_channel = _tokens(channel)

    # ── duration ──
    if duration and cand_duration:
        delta = abs(cand_duration - duration)
        if delta > MAX_DURATION_DELTA:
            return 0.0
        duration_score = 1.0 - (delta / MAX_DURATION_DELTA)
        duration_weight = 0.45
    else:
        # Unknown either side: don't reward or punish, just redistribute the
        # weight onto the signals that do exist.
        duration_score = 0.0
        duration_weight = 0.0

    title_score = _coverage(wanted_title, found, plain_title)
    # The artist may be in the title, the channel, or both.
    artist_score = max(
        _coverage(wanted_artist, found, plain_title),
        _coverage(wanted_artist, found_channel, _plain(channel)),
    )

    title_weight, artist_weight = 0.35, 0.20
    total_weight = duration_weight + title_weight + artist_weight
    score = (
        duration_score * duration_weight
        + title_score * title_weight
        + artist_score * artist_weight
    ) / total_weight

    # ── adjustments ──
    if _is_topic_channel(channel):
        score += 0.15

    # Each additional marker is more evidence this is a different rendition:
    # "Live Grammy Performance (Medley)" is further from the studio track than
    # something merely tagged "Live". Capped so two flags is as bad as five.
    flags = len(_variants(cand_title) - _variants(f"{title} {artist}"))
    score -= 0.30 * min(flags, 2)
    # And the other way round: the live take was asked for, this isn't one.
    if _variants(title) - _variants(cand_title):
        score -= 0.20

    # A version without the guest is another recording, often of the same
    # length. Taken off last, so it decides between two otherwise perfect ones.
    guests = _guests(title)
    missing = 1 - _coverage(guests, found, plain_title) if guests else 0
    return max(0.0, min(1.0, score) - 0.08 * missing)


def _search_query(title: str, artist: str) -> str:
    return ' - '.join(p for p in ((artist or '').strip(), (title or '').strip()) if p)


def _search(query: str, limit: int) -> list:
    """Flat YouTube search — metadata only, nothing downloaded."""
    import yt_dlp

    opts = {
        'quiet': True,
        'no_warnings': True,
        'extract_flat': True,
        'skip_download': True,
        'socket_timeout': 30,
    }
    try:
        with new_ydl(opts) as ydl:
            info = ydl.extract_info(f'ytsearch{limit}:{query}', download=False)
    except Exception as e:
        # A failed search proves nothing about whether the song exists, so it
        # must not come back as an empty result list (BE-001).
        app_logger.warning(f"YouTube search failed for {query!r}: {e}")
        verdict = _classify_probe_error(e)
        if verdict is Availability.CONTENT_UNAVAILABLE:
            verdict = Availability.EXTRACTOR_FAILURE
        raise CandidateProbeError(f'ytsearch:{query}', verdict, str(e)) from e
    return [e for e in (info or {}).get('entries') or [] if e]


class Match:
    """A chosen YouTube upload, with why it should or shouldn't be trusted.

    `alternatives` are the runner-up URLs from the same search, best first.
    They cost nothing extra to collect and give the downloader somewhere to go
    when the chosen upload turns out to be undownloadable in practice.
    `options` describes everything the search found, for choosing by hand.
    """

    __slots__ = ('url', 'confidence', 'title', 'channel', 'duration',
                 'alternatives', 'options')

    def __init__(self, url: str, confidence: float, title: str = '',
                 channel: str = '', duration: int = 0, alternatives=None, options=None):
        self.url = url
        self.confidence = confidence
        self.title = title
        self.channel = channel
        self.duration = duration
        self.alternatives = list(alternatives or [])
        self.options = list(options or [])

    @property
    def is_confident(self) -> bool:
        return self.confidence >= CONFIDENT

    def __repr__(self):
        return f'<Match {self.confidence:.2f} {self.title!r}>'


def _candidate_url(candidate: dict) -> str:
    return candidate.get('url') or f"https://www.youtube.com/watch?v={candidate.get('id')}"


# The verification verdict for one candidate: the download check no longer
# answers yes/no. YouTube fails in distinguishable ways — the video is really
# gone (removed/private/region-locked), yt-dlp's extractor broke on a page
# change, or the network dropped mid-probe — and the caller reports each
# differently instead of lumping every failure under "song not found".
class Availability(Enum):
    AVAILABLE = 'available'
    CONTENT_UNAVAILABLE = 'content_unavailable'
    EXTRACTOR_FAILURE = 'extractor_failure'
    NETWORK_FAILURE = 'network_failure'

    def __bool__(self) -> bool:
        return self is Availability.AVAILABLE


class CandidateProbeError(Exception):
    """Verifying a candidate failed for an infrastructure reason (BE-001).

    The video's real availability is unknown — the extractor broke or the
    network dropped — so callers must surface this instead of reporting the
    track as "not found on YouTube".
    """

    def __init__(self, url: str, verdict: Availability, cause: str = ''):
        self.url = url
        self.verdict = verdict
        self.cause = cause or verdict.value
        super().__init__(
            f"YouTube verification failed ({verdict.value}) for {url}: {self.cause}"
        )


def _is_downloadable(url: str) -> bool:
    """Back-compat wrapper: True only when the video can actually be fetched.

    Infrastructure failures count as False here; callers that need to tell
    them apart must use :func:`_check_availability`.
    """
    try:
        return bool(_check_availability(url))
    except CandidateProbeError:
        return False


def _check_availability(url: str) -> Availability:
    """Can this actually be fetched, or does it only *appear* in search?

    Returns ``AVAILABLE`` or ``CONTENT_UNAVAILABLE`` — the only two verdicts
    that describe the *video*. Anything else (extractor breakage, network
    failure) raises :class:`CandidateProbeError` carrying the classified
    cause, because a probing failure says nothing about whether the song
    exists (BE-001).
    """
    import yt_dlp

    opts = {
        'quiet': True, 'no_warnings': True, 'skip_download': True,
        'socket_timeout': 20, 'noplaylist': True,
    }
    try:
        with new_ydl(opts) as ydl:
            info = ydl.extract_info(url, download=False)
        return Availability.AVAILABLE if info else Availability.CONTENT_UNAVAILABLE
    except Exception as e:
        verdict = _classify_probe_error(e)
        if verdict is Availability.CONTENT_UNAVAILABLE:
            app_logger.debug(f"Candidate gone {url}: {e}")
            return Availability.CONTENT_UNAVAILABLE
        app_logger.warning(f"YouTube probe failed for {url}: {e}")
        raise CandidateProbeError(url, verdict, str(e)) from e


_CONTENT_GONE_MARKERS = (
    'video unavailable', 'is not available', 'is unavailable',
    'private video', 'members-only', 'removed by the uploader',
    'has been terminated', 'sign in to confirm your age',
    'requested format is not available', 'no video formats found',
    'video has been removed', 'not made this video available',
    'unsupported url',
)

_NETWORK_MARKERS = (
    'timeout', 'timed out', 'connection reset', 'connection aborted',
    'network is unreachable', 'name resolution', 'temporary failure',
    'http error 5', 'http error 429', 'too many requests',
    'socket', 'ssl', 'urlopen error',
)


def _classify_probe_error(err: Exception) -> Availability:
    """Map a probe exception onto an Availability verdict."""
    message = str(err).lower()
    if any(marker in message for marker in _CONTENT_GONE_MARKERS):
        return Availability.CONTENT_UNAVAILABLE
    if any(marker in message for marker in _NETWORK_MARKERS):
        return Availability.NETWORK_FAILURE
    return Availability.EXTRACTOR_FAILURE


def match_track_sync(title: str, artist: str, duration: int = 0) -> Optional[Match]:
    """Best *downloadable* YouTube upload for one recording, else None.

    Blocking; call through match_track() from async code.
    """
    query = _search_query(_LABEL_RE.sub('', title or '').strip() or title, artist)
    if not query:
        return None

    candidates = _search(query, settings.YT_MATCH_RESULTS)
    if max((score_candidate(c, title, artist, duration) for c in candidates),
           default=0) < CONFIDENT:
        # Nothing convincing. "Topic" brings up the label's own upload, which a
        # plain search can bury under videos and covers.
        try:
            more = _search(f'{query} topic', settings.YT_MATCH_RESULTS)
        except CandidateProbeError as e:
            if is_bot_check(e.cause):
                raise
            more = []
        known = {_candidate_url(c) for c in candidates}
        candidates += [c for c in more if _candidate_url(c) not in known]

    def ranked(want_duration: int, penalty: float) -> list:
        scored = [
            (score_candidate(c, title, artist, want_duration) * penalty, c)
            for c in candidates
        ]
        scored = [pair for pair in scored if pair[0] > 0]
        scored.sort(key=lambda pair: pair[0], reverse=True)
        return scored

    # Preferred pool: the right length. Fallback pool: ignore length entirely,
    # at half confidence. The fallback is needed both when nothing matches the
    # duration *and* when the only thing that did turns out to be
    # undownloadable — otherwise one dead video loses the track outright.
    pools = [ranked(duration, 1.0)]
    if duration:
        pools.append(ranked(0, 0.5))

    # Everything plausible, best first, deduplicated across both pools. The
    # chosen one is verified; the rest ride along as fallbacks in case it turns
    # out to be undownloadable when the time comes.
    ordered, seen = [], set()
    for pool in pools:
        for score, candidate in pool:
            url = _candidate_url(candidate)
            if url in seen:
                continue
            seen.add(url)
            ordered.append((score, candidate, url))

    # A probe that fails for an infrastructure reason (extractor/network)
    # still lets the next candidate be tried — one flaky request shouldn't
    # cost the track. But if nothing verifies and any probe failed that way,
    # the result is "unknown", not "not found", and is raised as such (BE-001).
    probe_error = None
    for i, (score, candidate, url) in enumerate(ordered[:settings.YT_MATCH_VERIFY]):
        try:
            verdict = _check_availability(url)
        except CandidateProbeError as e:
            if is_bot_check(e.cause):
                raise  # IP-wide: the next candidate is refused too (BE-038)
            probe_error = probe_error or e
            continue
        if verdict is not Availability.AVAILABLE:
            continue
        return Match(
            url=url,
            confidence=score,
            title=candidate.get('title') or '',
            channel=candidate.get('channel') or candidate.get('uploader') or '',
            duration=int(candidate.get('duration') or 0),
            alternatives=[u for _, _, u in ordered[i + 1:]][:settings.YT_MATCH_FALLBACKS],
            options=[{
                'url': u, 'title': c.get('title') or '',
                'channel': c.get('channel') or c.get('uploader') or '',
                'duration': int(c.get('duration') or 0),
            } for _, c, u in ordered[:8]],
        )
    if probe_error is not None:
        raise probe_error
    return None


async def match_track(title: str, artist: str, duration: int = 0) -> Optional[Match]:
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        None, match_track_sync, title, artist, duration
    )


async def match_all(tracks: list, on_progress=None,
                    failures: Optional[list] = None) -> list:
    """Match every track, a few at a time. Results align 1:1 with `tracks`.

    Bounded concurrency: searches are quick but each spawns a thread, and an
    unbounded gather over a 100-track playlist would swamp the executor the
    downloads themselves need.

    ``failures`` is an optional collector: when provided, tracks whose
    *verification* failed for infrastructure reasons (extractor/network) are
    appended as ``(track, CandidateProbeError)`` so the caller can report
    them separately from tracks that simply could not be found (BE-001).
    """
    semaphore = asyncio.Semaphore(max(1, settings.SPOTIFY_MATCH_CONCURRENCY))
    done = [0]
    total = len(tracks)
    # Set by the first bot-check refusal. It covers this IP, so the remaining
    # tracks reuse that failure instead of each asking YouTube again (BE-038).
    blocked: list = []

    async def _one(track):
        async with semaphore:
            try:
                if blocked:
                    raise blocked[0]
                match = await match_track(
                    track.get('title', ''), track.get('artist', ''),
                    int(track.get('duration') or 0),
                )
            except CandidateProbeError as e:
                if is_bot_check(e.cause) and not blocked:
                    blocked.append(e)
                app_logger.warning(
                    f"Match verification failed for {track.get('title')!r}: {e}"
                )
                if failures is not None:
                    failures.append((track, e))
                match = None
            except Exception as e:
                app_logger.warning(
                    f"Match failed for {track.get('title')!r}: {e}"
                )
                match = None
            done[0] += 1
            if on_progress:
                await on_progress(done[0], total, track, match)
            return match

    return await asyncio.gather(*(_one(t) for t in tracks))
