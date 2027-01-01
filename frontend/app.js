/* ── MEDIAN — Main App Logic ────────────────────────────────────────────── */

const API = '';  // Same origin

// ── State ────────────────────────────────────────────────────────────────────
let currentMeta = null;
let currentDownloadType = 'audio';   // what the form shows for this link
let currentCoverSettings = {};   // filled from the remembered choices below
let currentCrossfade = { enabled: false, duration: 2.0 };
let customCoverId = null;
const submittedCoverIds = new Set();  // covers a queued download depends on
let discography = null;   // { artist, albums: [...] } once resolved for this URL
let discoLoading = false;
// download_id -> title for every single download still being tracked. They
// share one polling request: an EventSource each held a connection open, and
// over HTTP/1.1 the browser's 6-per-host limit then froze the page (FE-003).
const trackedDownloads = {};
let downloadPollTimer = null;

// ── DOM refs ──────────────────────────────────────────────────────────────────
const $ = (sel) => document.querySelector(sel);
const $$ = (sel) => document.querySelectorAll(sel);

const urlInput       = $('#url-input');
const btnValidate    = $('#btn-validate');
const urlError       = $('#url-error');
const detectedPform  = $('#detected-platform');
const metaSection    = $('#meta-section');
const activeSection  = $('#active-section');
const activeList     = $('#active-downloads-list');

// ── Toast ─────────────────────────────────────────────────────────────────────
function toast(msg, type = 'info', duration = 3500) {
  const container = $('#toasts');
  const el = document.createElement('div');
  el.className = `toast ${type}`;
  el.textContent = msg;
  container.appendChild(el);
  setTimeout(() => el.remove(), duration);
}

// ── API helpers ───────────────────────────────────────────────────────────────
// When the server sets MEDIAN_API_TOKEN, every mutating /api request needs
// `Authorization: Bearer <token>`. The token is never shipped in this file:
// the user is asked for it on the first 401 and it is kept in this browser
// only. A rejected token is forgotten so the next attempt asks again (FE-001).
const TOKEN_KEY = 'median_api_token';

function getApiToken() {
  try { return localStorage.getItem(TOKEN_KEY) || ''; } catch (_) { return ''; }
}

function setApiToken(token) {
  try {
    if (token) localStorage.setItem(TOKEN_KEY, token);
    else localStorage.removeItem(TOKEN_KEY);
  } catch (_) { /* storage blocked — token lasts for this request only */ }
}

let _sessionToken = '';

// localStorage throws outright when the browser blocks site data. Unguarded
// reads at load time stopped the whole script, leaving Download dead (FE-007).
function storageGet(key, fallback = null) {
  try { return localStorage.getItem(key) ?? fallback; } catch (_) { return fallback; }
}

function storageSet(key, value) {
  try { localStorage.setItem(key, value); } catch (_) { /* not persisted */ }
}

// ── Remembered choices ────────────────────────────────────────────────────────
// The last type, format, bitrate and picture settings, kept in this browser.
// Only a click changes them: a link that can't offer the chosen type shows the
// nearest one without overwriting what was picked.
const PREFS_KEY = 'median_choices';
// Raised when the starting choices below change, so a browser that remembers
// the earlier ones takes the new ones, once.
const PREFS_VERSION = '2';
const prefs = {
  type: 'audio', audio: 'mp3', video: 'mp4', bitrate: '320',
  ratio: '16:9', resolution: 'high', quality: '1080',
  background: 'blur', blur: 20, notify: false, skip: false,
};
(function loadPrefs() {
  let saved = {};
  try { saved = JSON.parse(storageGet(PREFS_KEY, '{}')) || {}; } catch (_) { /* start fresh */ }
  if (storageGet('median_choices_version') !== PREFS_VERSION) {
    for (const key of ['video', 'ratio', 'resolution', 'background', 'blur']) delete saved[key];
    storageSet(PREFS_KEY, JSON.stringify(saved));
    storageSet('median_include_description', '1');
    storageSet('median_choices_version', PREFS_VERSION);
  }
  const valid = {
    type: ['audio', 'video', 'cover_audio'], audio: AUDIO_FORMATS, video: VIDEO_FORMATS,
    bitrate: ['original', '320', '256', '192', '128'],
    ratio: ['1:1', '16:9', '9:16', '4:3', 'original'],
    resolution: ['low', 'medium', 'high', 'original'],
    quality: RESOLUTIONS, background: ['blur', 'color'], notify: [true, false],
    skip: [true, false],
    blur: Array.from({ length: 20 }, (_, i) => (i + 1) * 5),
  };
  for (const key of Object.keys(prefs)) {
    if (valid[key].includes(saved[key])) prefs[key] = saved[key];
  }
  currentCoverSettings = {
    ratio: prefs.ratio, resolution: prefs.resolution, output_format: prefs.video,
    background: prefs.background, blur: prefs.blur,
  };
})();

function remember(changes) {
  Object.assign(prefs, changes);
  storageSet(PREFS_KEY, JSON.stringify(prefs));
}

const formatFor = (type) => (type === 'audio' ? prefs.audio : prefs.video);
const formatLabel = (f) => (f === 'webm' ? 'WebM' : f.toUpperCase());

// "Original" means the file keeps the site's own format, which would silently
// turn a FLAC request into an .opus (FE-006).
const bitrateFor = (type, format) =>
  (type === 'audio' && format === 'flac' && prefs.bitrate === 'original' ? '320' : prefs.bitrate);

function choiceFor(platform) {
  const type = typeForPlatform(prefs.type, platform);
  return { type, format: formatFor(type) };
}

function authHeaders() {
  const token = getApiToken() || _sessionToken;
  return token ? { Authorization: `Bearer ${token}` } : {};
}

// fetch() that retries once with a user-supplied token after a 401.
async function authFetch(url, opts = {}) {
  const send = () => fetch(url, { ...opts, headers: { ...(opts.headers || {}), ...authHeaders() } });
  let res = await send();
  if (res.status !== 401) return res;

  setApiToken('');
  _sessionToken = '';
  const entered = (window.prompt('This Median instance requires an API token:') || '').trim();
  if (!entered) return res;
  _sessionToken = entered;
  setApiToken(entered);
  res = await send();
  if (res.status === 401) {
    setApiToken('');
    _sessionToken = '';
  }
  return res;
}

async function api(method, path, body) {
  const opts = { method, headers: { 'Content-Type': 'application/json' } };
  if (body) opts.body = JSON.stringify(body);
  const res = await authFetch(API + path, opts);
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(errorText(data.detail) || `HTTP ${res.status}`);
  return data;
}

// FastAPI's validation errors put a list of {msg, ...} under `detail`; shown
// as-is that read "[object Object]" (FE-005).
function errorText(detail) {
  if (Array.isArray(detail)) {
    return detail.map((d) => (d && d.msg ? d.msg.replace(/^Value error, /, '') : String(d))).join('; ');
  }
  return detail ? String(detail) : '';
}

// ── Collapsible panels ────────────────────────────────────────────────────────
document.querySelectorAll('.panel-header').forEach(header => {
  const panelId = header.dataset.panel;
  if (!panelId) return;

  header.addEventListener('click', () => {
    const body = header.nextElementSibling;
    if (!body) return;
    const isOpen = body.classList.contains('open');
    body.classList.toggle('open', !isOpen);
    header.classList.toggle('open', !isOpen);
    header.classList.toggle('collapsed', isOpen);

    // Lazy load panel content
    if (!isOpen) loadPanel(panelId);
  });
});

function loadPanel(id) {
  switch (id) {
    case 'queue':    renderQueue(); break;
    case 'history':  initHistory(); break;
    case 'stats':    loadStats(); break;
    case 'backup':   loadBackup(); break;
  }
}

// ── Platform detection (live) ─────────────────────────────────────────────────
const PATTERNS = {
  youtube:    /(?:youtube\.com\/(?:watch|playlist|@|channel|shorts|live|embed|browse)|youtu\.be\/)/i,
  soundcloud: /soundcloud\.com\//i,
  bandcamp:   /\.bandcamp\.com\//i,
  spotify:    /(?:open\.)?spotify\.com\/(?:intl-\w+\/)?(?:track|album|playlist|artist)\/|^spotify:(?:track|album|playlist|artist):/i,
};

// Spotify's audio is DRM-protected and can't be downloaded, so Median only
// reads the tracklist from it and fetches the recordings from YouTube. Say so
// the moment a link is pasted rather than letting it be a surprise.
const SPOTIFY_NOTE = ' — tracklist from Spotify, audio from YouTube';

urlInput.addEventListener('input', () => {
  const url = urlInput.value.trim();
  urlError.textContent = '';

  // Fix 4: Clear validated metadata when URL changes so the user can't click
  // Download with stale metadata from a previously validated URL.
  // This also hides the metadata panel to make clear re-validation is needed.
  if (currentMeta) {
    currentMeta = null;
    metaSection.classList.add('hidden');
    resetDiscographyUI();
  }

  let found = null;
  for (const [p, re] of Object.entries(PATTERNS)) {
    if (re.test(url)) { found = p; break; }
  }

  detectedPform.textContent = found
    ? `✦ ${found.charAt(0).toUpperCase() + found.slice(1)} detected`
      + (found === 'spotify' ? SPOTIFY_NOTE : '')
    : '';

  // Highlight matching platform pill in header
  $$('.platform-pill').forEach(pill => {
    pill.classList.toggle('active-platform', pill.dataset.platform === found);
  });

  if (found) applyPlatform(found);
});

// Offer only what the site can give: Cover + Audio needs real album art, and
// SoundCloud and Bandcamp have no video of their own.
function applyPlatform(platform) {
  const allowed = allowedTypes(platform);
  $$('#download-options .type-tab').forEach((tab) => {
    tab.classList.toggle('hidden', !allowed.includes(tab.dataset.type));
  });
  selectType(typeForPlatform(prefs.type, platform));
}

// ── VALIDATE ─────────────────────────────────────────────────────────────────
btnValidate.addEventListener('click', validateURL);
urlInput.addEventListener('keydown', e => { if (e.key === 'Enter') validateURL(); });

async function validateURL() {
  const url = urlInput.value.trim();
  if (!url) { urlError.textContent = 'Please enter a URL.'; return; }

  btnValidate.classList.add('loading');
  urlError.textContent = '';
  metaSection.classList.add('hidden');

  try {
    currentMeta = await api('POST', '/api/validate', { url });
    const artistPage = !!currentMeta.use_url;
    if (artistPage) urlInput.value = currentMeta.use_url;
    renderMeta(currentMeta);
    metaSection.classList.remove('hidden');
    if (artistPage && !$('#discography-option').classList.contains('hidden')) {
      $('#discography-toggle').checked = true;
      $('#discography-toggle').dispatchEvent(new Event('change'));
    }
    metaSection.scrollIntoView({ behavior: 'smooth', block: 'nearest' });
  } catch (err) {
    urlError.textContent = err.message;
  } finally {
    btnValidate.classList.remove('loading');
  }
}

// ── RENDER META ───────────────────────────────────────────────────────────────
function renderMeta(meta) {
  resetEdits();
  syncFollowButton();
  resetDiscographyUI();
  setFrame('', '');
  const thumbEl = $('#meta-thumbnail');
  const rawThumbUrl = meta.thumbnail || '';

  // Bug #14 fix: Remove any stale placeholder from a previous render
  const zone = thumbEl.closest('.meta-thumb-zone');
  const oldPlaceholder = zone?.querySelector('.thumb-placeholder');
  if (oldPlaceholder) oldPlaceholder.remove();
  thumbEl.style.display = '';

  if (rawThumbUrl) {
    // Show a loading state while the proxy fetches the image
    thumbEl.src = '';
    thumbEl.style.opacity = '0.4';

    const proxyUrl = `/api/thumbnail?url=${encodeURIComponent(rawThumbUrl)}`;
    // Preload image to detect errors before setting src
    const img = new Image();
    img.onload = () => {
      thumbEl.src = proxyUrl;
      thumbEl.style.opacity = '1';
      thumbEl.style.display = '';
    };
    img.onerror = () => {
      thumbEl.style.display = 'none';
      thumbEl.style.opacity = '1';
      const z = thumbEl.closest('.meta-thumb-zone');
      if (z && !z.querySelector('.thumb-placeholder')) {
        const ph = document.createElement('div');
        ph.className = 'thumb-placeholder';
        ph.innerHTML = `<svg viewBox="0 0 48 48" fill="none" xmlns="http://www.w3.org/2000/svg">
          <rect width="48" height="48" rx="8" fill="var(--bg-4)"/>
          <path d="M20 14v20l14-10L20 14z" fill="var(--accent)" opacity="0.7"/>
        </svg>`;
        thumbEl.before(ph);
      }
    };
    img.src = proxyUrl;
  } else {
    thumbEl.src = '';
    thumbEl.style.display = 'none';
  }

  showNames(meta);

  $('#meta-platform-badge').textContent = (meta.platform || '').charAt(0).toUpperCase() + (meta.platform || '').slice(1);

  let sub = '';
  $('#skip-option').classList.toggle('hidden', !canSkip(meta.platform));
  $('#skip-toggle').checked = !!prefs.skip;
  if (meta.is_playlist) {
    sub = `${meta.track_count || 0} tracks`;
    let totalDurStr = meta.total_duration_display;
    if (!totalDurStr && meta.tracks?.length) {
      const sumSec = meta.tracks.reduce((acc, t) => acc + (t.duration || 0), 0);
      if (sumSec > 0) totalDurStr = fmtDur(sumSec);
    }
    if (totalDurStr) sub += ` · ${totalDurStr}`;
    $('#concat-option').classList.remove('hidden');
    syncCrossfadeUI();
  } else {
    if (meta.duration_display) sub = meta.duration_display;
    $('#concat-option').classList.add('hidden');
    $('#crossfade-option').classList.add('hidden');
  }
  // For one song too: its artist has more.
  $('#discography-option').classList.remove('hidden');
  $('#meta-sub').textContent = sub;

  // Track list — every track is tickable, so songs you don't want can be
  // dropped before downloading. All tracks are rendered (not just a preview):
  // you can't untick what you can't see.
  const tracksList = $('#tracks-list');
  const tracksHead = $('#tracks-head');
  if (meta.is_playlist && meta.tracks?.length) {
    tracksList.classList.remove('hidden');
    tracksHead.classList.remove('hidden');
    tracksList.innerHTML = meta.tracks.map((t, i) => `
      <label class="track-item">
        <input type="checkbox" class="track-check" data-idx="${i + 1}" checked>
        <span class="track-num">${i + 1}</span>
        <span class="track-name">${escHtml(t.title)}</span>
        <span class="track-dur">${t.duration ? fmtDur(t.duration) : ''}</span>
      </label>
    `).join('');
    $$('#tracks-list .track-check').forEach(cb => {
      cb.addEventListener('change', updateTrackStatus);
    });
    updateTrackStatus();
  } else {
    tracksList.classList.add('hidden');
    tracksHead.classList.add('hidden');
  }

  // Fix 3: Reset concat toggle whenever it's hidden so it doesn't carry over
  // from a previous playlist validation to a new one
  const concatToggle = $('#concat-toggle');
  if (!meta.is_playlist && concatToggle) {
    concatToggle.checked = false;
    const xfToggle = $('#crossfade-toggle');
    if (xfToggle) xfToggle.checked = false;
    currentCrossfade.enabled = false;
    $('#crossfade-duration-row')?.classList.add('hidden');
  }

  applyPlatform(meta.platform);

  const before = meta.downloaded_before;
  $('#before-note').classList.toggle('hidden', !before);
  if (before) {
    $('#before-text').textContent = beforeText(before);
    $('#before-save').classList.toggle('hidden', !before.download_id);
    $('#before-save').onclick = () => downloadFile(before.download_id);
  }
}

// Band, title and album at the top of the preview.
function showNames(meta) {
  // Artist — show prominently, empty string hides the element
  const artist = (meta.artist || '').trim();
  const artistEl = $('#meta-artist');
  artistEl.textContent = artist && artist !== 'Unknown' ? artist : '';

  // Title — for playlists this is the album/playlist name
  $('#meta-title').textContent = meta.title || '';

  // Album — for playlists show "Album by Artist", for single tracks show album if available
  const albumEl = $('#meta-album');
  if (meta.is_playlist) {
    // Artist next to album name: "by Artist Name" shown under the album title
    albumEl.textContent = artist ? `by ${artist}` : '';
    albumEl.style.display = artist ? '' : 'none';
  } else {
    // Single track: show album name if it exists
    const album = (meta.album || '').trim();
    albumEl.textContent = album ? `from "${album}"` : '';
    albumEl.style.display = album ? '' : 'none';
  }
}

function beforeText(before) {
  // SQLite's timestamps are UTC and don't say so.
  const when = fmtDate(`${String(before.completed_at).replace(' ', 'T')}Z`);
  return `You already downloaded this on ${when}${before.format ? ` as ${formatLabel(before.format)}` : ''}.`;
}

// ── BEFORE YOU DOWNLOAD ───────────────────────────────────────────────────────
// The picture and the facts at the top follow every choice on the form, so the
// file is known before it is made.
let coverFrame = { src: '', dimensions: '' };   // the frame Cover + Audio will use
let frameRequest = 0;
const frameCache = new Map();                   // cover + ratio + resolution → frame

function setFrame(src, dimensions) {
  coverFrame = { src, dimensions };
  const img = $('#meta-frame');
  const on = !!src && currentDownloadType === 'cover_audio';
  img.classList.toggle('hidden', !on);
  if (on) img.src = src; else img.removeAttribute('src');
  $('.meta-thumb-zone').classList.toggle('has-frame', on);
}

function currentChoice() {
  const format = formatFor(currentDownloadType);
  return {
    type: currentDownloadType,
    format,
    bitrate: bitrateFor(currentDownloadType, format),
    quality: resolutionFor(currentMeta, prefs.quality),
  };
}

function updateOutput() {
  const box = $('#output-facts');
  if (!currentMeta) { box.classList.add('hidden'); return; }
  const meta = currentMeta;
  const merged = $('#concat-toggle').checked;
  const wantsDiscography = !!$('#discography-toggle')?.checked;

  let seconds;
  let count = 1;
  if (meta.is_playlist) {
    const picked = selectedTrackNumbers();
    const tracks = meta.tracks || [];
    count = tracks.length ? picked.length : (meta.track_count || 0);
    seconds = tracks.length
      ? picked.reduce((sum, n) => sum + (tracks[n - 1]?.duration || 0), 0)
      : meta.total_duration || 0;
  }
  const out = describeOutput(meta, currentChoice(), { seconds, frame: coverFrame.dimensions });

  const artist = cleanName(meta.artist) || 'Unknown';
  let file;
  if (wantsDiscography) file = 'One folder per release';
  else if (!meta.is_playlist || merged) {
    file = `${artist} - ${cleanName(meta.title)}${out.ext ? `.${out.ext}` : ''}`;
  } else {
    file = `${count} ${out.ext ? `${formatLabel(out.ext)} ` : ''}file${count === 1 ? '' : 's'}`;
  }
  const facts = [
    ['File', file],
    ['Picture', out.picture],
    ['Sound', out.sound],
    ['Size', out.size && !wantsDiscography ? `About ${fmtSize(out.size)}` : ''],
  ].filter(([, value]) => value);
  box.innerHTML = facts.map(([name, value]) =>
    `<div><dt>${name}</dt><dd title="${escHtml(value)}">${escHtml(value)}</dd></div>`).join('');
  box.classList.remove('hidden');

  // Making the file needs room for the source beside the result.
  const tight = !wantsDiscography && out.size && diskFree && out.size * 2 > diskFree;
  $('#space-note').classList.toggle('hidden', !tight);
  if (tight) {
    $('#space-note').textContent = `This may not fit: it needs about ${fmtSize(out.size * 2)} while it is made, and the server has ${fmtSize(diskFree)} free.`;
  }
}

// The exact frame the video will show, rendered by the server with the same
// code as the download.
async function loadCoverFrame() {
  const request = ++frameRequest;
  if (currentDownloadType !== 'cover_audio' || (!customCoverId && !currentMeta?.thumbnail)) {
    setFrame('', '');
    updateOutput();
    return;
  }
  const { ratio, resolution, background, blur } = currentCoverSettings;
  const source = customCoverId ? { cover_id: customCoverId } : { thumbnail_url: currentMeta.thumbnail };
  const settings = { ratio, resolution, background, blur };
  const key = JSON.stringify([source, settings]);
  const info = $('#cover-preview-info');
  let frame = frameCache.get(key);
  if (!frame) {
    info.textContent = 'Loading preview…';
    try {
      frame = await api('POST', '/api/cover/preview', { ...settings, ...source });
    } catch (err) {
      if (request === frameRequest) {
        info.textContent = 'Preview failed: ' + err.message;
        setFrame('', '');
        updateOutput();
      }
      return;
    }
    // Frames are whole images, so only the last few are kept.
    if (frameCache.size >= 12) frameCache.delete(frameCache.keys().next().value);
    frameCache.set(key, frame);
  }
  if (request !== frameRequest) return;   // another choice was made meanwhile
  setFrame(frame.preview, frame.dimensions);
  // Nothing to choose when the cover fills the frame.
  $('#background-field').classList.toggle('hidden', !frame.padded);
  info.textContent = `${frame.dimensions.replace('x', '×')} · ${frame.size}`;
  $('#cover-preview-thumb').src = frame.preview;
  updateOutput();
}
const refreshCoverFrame = debounce(loadCoverFrame, 250);

function openPreview() {
  const frame = $('#meta-frame');
  const src = frame.classList.contains('hidden') ? $('#meta-thumbnail').getAttribute('src') : frame.src;
  if (!src) return;
  $('#preview-full').src = src;
  $('#preview-modal').classList.remove('hidden');
  $('#preview-close').focus();
}
function closePreview() {
  $('#preview-modal').classList.add('hidden');
  $('#btn-open-preview').focus();
}
$('#btn-open-preview').addEventListener('click', openPreview);
$('#preview-modal').addEventListener('click', closePreview);
document.addEventListener('keydown', (e) => {
  if (e.key === 'Escape' && !$('#preview-modal').classList.contains('hidden')) closePreview();
});
$('#concat-toggle')?.addEventListener('change', updateOutput);
$('#discography-toggle')?.addEventListener('change', updateOutput);

// ── TRACK PICKER ──────────────────────────────────────────────────────────────
// Untick any song you don't want and only the ticked ones get downloaded.
// Ticking everything is identical to a plain album download.

function selectedTrackNumbers() {
  return [...$$('#tracks-list .track-check')]
    .filter(cb => cb.checked)
    .map(cb => Number(cb.dataset.idx));
}

function updateTrackStatus() {
  const total = $$('#tracks-list .track-check').length;
  const picked = selectedTrackNumbers().length;
  const status = $('#tracks-status');
  if (status) status.textContent = `${picked} of ${total} tracks selected`;
  const btn = $('#tracks-selectall');
  if (btn) btn.textContent = picked === total ? 'Deselect all' : 'Select all';
  updateOutput();
}

$('#tracks-selectall')?.addEventListener('click', () => {
  const boxes = [...$$('#tracks-list .track-check')];
  const turnOn = boxes.some(cb => !cb.checked);
  boxes.forEach(cb => { cb.checked = turnOn; });
  updateTrackStatus();
});

// Whole-discography mode downloads albums whose tracklists haven't been fetched
// yet, so a per-track choice can't apply to them — the picker is reset and
// locked while that mode is on.
function syncTrackPickerForDiscography() {
  const on = !!$('#discography-toggle')?.checked;
  const boxes = [...$$('#tracks-list .track-check')];
  if (!boxes.length) return;
  boxes.forEach(cb => {
    if (on) cb.checked = true;
    cb.disabled = on;
  });
  $('#tracks-selectall')?.classList.toggle('hidden', on);
  const status = $('#tracks-status');
  if (on && status) {
    status.textContent = 'All tracks — picking songs applies to single-album downloads';
  } else {
    updateTrackStatus();
  }
}

// ── CROSSFADE OPTION ──────────────────────────────────────────────────────────
// Crossfade is only meaningful when "Merge into single file" is on, so its toggle
// is revealed by the merge toggle, and the duration slider by the crossfade toggle.
function syncCrossfadeUI() {
  const concatOn = $('#concat-toggle')?.checked;
  const xfOpt = $('#crossfade-option');
  const xfToggle = $('#crossfade-toggle');
  const xfRow = $('#crossfade-duration-row');
  if (!xfOpt) return;
  if (concatOn) {
    xfOpt.classList.remove('hidden');
  } else {
    xfOpt.classList.add('hidden');
    if (xfToggle) xfToggle.checked = false;
    currentCrossfade.enabled = false;
  }
  if (xfRow) xfRow.classList.toggle('hidden', !(xfToggle && xfToggle.checked));
}

$('#concat-toggle')?.addEventListener('change', syncCrossfadeUI);
$('#crossfade-toggle')?.addEventListener('change', (e) => {
  currentCrossfade.enabled = e.target.checked;
  syncCrossfadeUI();
});
// ── FULL DISCOGRAPHY OPTION ───────────────────────────────────────────────────
// Turning the toggle on looks up every album by the same artist, and the songs
// released on their own, and lists them with a checkbox each, so the user can
// drop the ones they already have. Each checked one is queued as its own download → its own folder.

function resetDiscographyUI() {
  discography = null;
  discoLoading = false;
  const toggle = $('#discography-toggle');
  if (toggle) toggle.checked = false;
  $('#discography-panel')?.classList.add('hidden');
  $('#discography-list')?.classList.add('hidden');
  $('#discography-selectall')?.classList.add('hidden');
  const list = $('#discography-list');
  if (list) list.innerHTML = '';
  const status = $('#discography-status');
  if (status) status.textContent = '';
}

function selectedAlbums() {
  if (!discography?.albums?.length) return [];
  return [...$$('#discography-list .disco-check')]
    .filter(cb => cb.checked)
    .map(cb => discography.albums[Number(cb.dataset.idx)])
    .filter(Boolean);
}

function updateDiscoStatus() {
  const total = discography?.albums?.length || 0;
  const picked = selectedAlbums().length;
  const singles = (discography?.albums || []).filter((a) => a.single).length;
  const others = (discography?.albums || []).filter((a) => a.other).length;
  const status = $('#discography-status');
  if (status) {
    status.textContent = `${picked} of ${total} selected`
      + (singles ? ` · ${countOf(total - singles, 'album')}, ${countOf(singles, 'single')}` : '')
      + (discography?.truncated ? ` · only the first ${total} are listed` : '')
      + (others ? ` · ${others} by other artists, not ticked at first` : '');
  }
  const btn = $('#discography-selectall');
  if (btn) btn.textContent = picked === total ? 'Deselect all' : 'Select all';
}

function renderDiscography() {
  const list = $('#discography-list');
  const albums = discography?.albums || [];

  if (!albums.length) {
    list.classList.add('hidden');
    $('#discography-selectall').classList.add('hidden');
    $('#discography-status').textContent =
      discography?.note || 'Nothing else was found by this artist.';
    return;
  }

  list.innerHTML = albums.map((a, i) => `
    <label class="disco-item">
      <input type="checkbox" class="disco-check" data-idx="${i}" ${a.other ? '' : 'checked'}>
      <span class="disco-name" dir="auto">${escHtml(a.title)}</span>
      ${a.other ? `<span class="disco-count" dir="auto">${escHtml(a.by)}</span>` : ''}
      ${a.single ? '<span class="disco-count">Single</span>' : ''}
      ${a.track_count ? `<span class="disco-count">${a.track_count} tracks</span>` : ''}
    </label>
  `).join('');

  list.classList.remove('hidden');
  $('#discography-selectall').classList.remove('hidden');
  $$('#discography-list .disco-check').forEach(cb => {
    cb.addEventListener('change', updateDiscoStatus);
  });
  updateDiscoStatus();
}

async function loadDiscography() {
  if (discoLoading) return;
  // After an artist's link the field holds one release, which for a label can
  // belong to another artist.
  const url = currentMeta?.artist_page || urlInput.value.trim();
  if (!url) return;

  discoLoading = true;
  $('#discography-status').textContent = 'Looking up the artist’s albums and singles…';
  $('#discography-list').classList.add('hidden');
  $('#discography-selectall').classList.add('hidden');

  // An answer for a link that was replaced meanwhile is dropped.
  const link = urlInput.value;
  const replaced = () => urlInput.value !== link;
  try {
    const found = await api('POST', '/api/discography', { url });
    if (replaced()) return;
    discography = found;
    renderDiscography();
  } catch (err) {
    if (replaced()) return;
    discography = null;
    $('#discography-status').textContent = 'Lookup failed: ' + err.message;
  } finally {
    if (!replaced()) discoLoading = false;
  }
}

$('#discography-toggle')?.addEventListener('change', (e) => {
  const panel = $('#discography-panel');
  panel.classList.toggle('hidden', !e.target.checked);
  syncTrackPickerForDiscography();
  if (e.target.checked && !discography) loadDiscography();
});

$('#discography-selectall')?.addEventListener('click', () => {
  const boxes = [...$$('#discography-list .disco-check')];
  const turnOn = boxes.some(cb => !cb.checked);
  boxes.forEach(cb => { cb.checked = turnOn; });
  updateDiscoStatus();
});

// ── SKIPPING ADS (sound that comes from YouTube) ──────────────────────────────
const canSkip = (platform) => platform === 'youtube' || platform === 'spotify';
const skipFor = (meta) => !!prefs.skip && canSkip(meta?.platform);
$('#skip-toggle').addEventListener('change', (e) => remember({ skip: e.target.checked }));

// ── DESCRIPTION FILE OPTION ───────────────────────────────────────────────────
// Applies to every download type; the last choice is remembered.
const _descToggle = $('#description-toggle');
if (_descToggle) {
  _descToggle.checked = storageGet('median_include_description', '1') === '1';
  _descToggle.addEventListener('change', (e) => {
    storageSet('median_include_description', e.target.checked ? '1' : '0');
  });
}

$('#crossfade-duration')?.addEventListener('input', (e) => {
  const v = parseFloat(e.target.value);
  currentCrossfade.duration = v;
  const lbl = $('#crossfade-duration-value');
  if (lbl) lbl.textContent = v.toFixed(1) + 's';
});

// ── DOWNLOAD TYPE TABS ────────────────────────────────────────────────────────
$$('#download-options .type-tab').forEach(btn => {
  btn.addEventListener('click', () => {
    remember({ type: btn.dataset.type });
    selectType(btn.dataset.type);
  });
});

// Shows a type with its remembered settings. Doesn't change what is remembered.
function selectType(type) {
  currentDownloadType = type;
  $$('#download-options .type-tab').forEach(b => b.classList.toggle('active', b.dataset.type === type));

  $('#audio-formats').classList.toggle('hidden', type !== 'audio');
  $('#video-formats').classList.toggle('hidden', type !== 'video');
  $('#cover-settings-panel').classList.toggle('hidden', type !== 'cover_audio');
  $('#quality-group').classList.toggle('hidden', type !== 'video');
  fillResolutions();
  $('#bitrate-group .row-label').textContent = type === 'audio' ? 'Bitrate' : 'Audio Bitrate';

  currentCoverSettings.output_format = prefs.video;
  const active = (sel, key, value) => $$(sel).forEach((p) => {
    p.classList.toggle('active', p.dataset[key] === value);
  });
  active('#audio-formats .fmt-pill', 'fmt', prefs.audio);
  active('#video-formats .fmt-pill', 'fmt', prefs.video);
  active('.outfmt-pill', 'outfmt', prefs.video);
  active('.ratio-pill[data-ratio]', 'ratio', prefs.ratio);
  active('.bg-pill', 'bg', prefs.background);
  syncBackground();
  active('.res-pill', 'res', prefs.resolution);

  syncBitrate();
  loadCoverFrame();
}

function fillResolutions() {
  const select = $('#quality-select');
  const upTo = currentMeta?.is_playlist ? 'Up to ' : '';
  select.innerHTML = availableResolutions(currentMeta)
    .map((q) => `<option value="${q}">${upTo}${resolutionName(q)}</option>`).join('');
  select.value = resolutionFor(currentMeta, prefs.quality);
}
$('#quality-select').addEventListener('change', (e) => {
  remember({ quality: e.target.value });
  updateOutput();
});

// ── FORMAT PILLS ──────────────────────────────────────────────────────────────
$$('#audio-formats .fmt-pill').forEach((pill) => {
  pill.addEventListener('click', () => {
    remember({ audio: pill.dataset.fmt });
    selectType(currentDownloadType);
  });
});
$$('#video-formats .fmt-pill').forEach((pill) => {
  pill.addEventListener('click', () => {
    remember({ video: pill.dataset.fmt });
    selectType(currentDownloadType);
  });
});

$('#bitrate-select').addEventListener('change', e => {
  remember({ bitrate: e.target.value });
  syncBitrate();
  updateOutput();
});

// "Original" keeps the source sound instead of re-encoding it. For an audio
// file that also means the site's own format, so say so rather than letting
// the mismatch surprise anyone.
function syncBitrate() {
  const grp = $('#bitrate-group');
  const lossless = currentDownloadType === 'audio' && prefs.audio === 'flac';
  grp.classList.toggle('hidden', lossless);
  $('#bitrate-select').value = prefs.bitrate;

  let hint = $('#bitrate-hint');
  if (!hint) {
    hint = document.createElement('div');
    hint.id = 'bitrate-hint';
    hint.className = 'bitrate-hint';
    grp.appendChild(hint);
  }
  const on = prefs.bitrate === 'original';
  hint.classList.toggle('hidden', !on);
  if (!on) hint.textContent = '';
  else if (currentDownloadType === 'audio') {
    hint.textContent = 'Saved exactly as the site serves it — no quality loss, and the file keeps its own format (often .mp3, sometimes .opus or .m4a).';
  } else if (currentDownloadType === 'video') {
    hint.textContent = 'The best sound the site has for this video.';
  } else {
    hint.textContent = 'The site’s own sound is kept untouched when it fits the format, and converted once at the best quality when it doesn’t. MKV fits everything.';
  }
}

// ── COVER SETTINGS ────────────────────────────────────────────────────────────
function bindCoverPills(selector, onPick) {
  $$(selector).forEach((pill) => {
    pill.addEventListener('click', () => {
      $$(selector).forEach((p) => p.classList.toggle('active', p === pill));
      onPick(pill);
    });
  });
}

bindCoverPills('.ratio-pill[data-ratio]', (pill) => {
  currentCoverSettings.ratio = pill.dataset.ratio;
  remember({ ratio: pill.dataset.ratio });
  refreshCoverFrame();
});
bindCoverPills('.res-pill', (pill) => {
  currentCoverSettings.resolution = pill.dataset.res;
  remember({ resolution: pill.dataset.res });
  refreshCoverFrame();
});
bindCoverPills('.bg-pill', (pill) => {
  currentCoverSettings.background = pill.dataset.bg;
  remember({ background: pill.dataset.bg });
  syncBackground();
  refreshCoverFrame();
});
$('#blur-range').addEventListener('input', (e) => {
  currentCoverSettings.blur = Number(e.target.value);
  remember({ blur: currentCoverSettings.blur });
  syncBackground();
  refreshCoverFrame();
});

function syncBackground() {
  $('#blur-control').classList.toggle('hidden', prefs.background !== 'blur');
  $('#blur-range').value = prefs.blur;
  $('#blur-value').textContent = `${prefs.blur}%`;
}

bindCoverPills('.outfmt-pill', (pill) => {
  currentCoverSettings.output_format = pill.dataset.outfmt;
  remember({ video: pill.dataset.outfmt });
  updateOutput();
});

// ── CUSTOM COVER UPLOAD ───────────────────────────────────────────────────────
$('#btn-pick-cover').addEventListener('click', () => {
  $('#cover-file-input').click();
});

$('#cover-file-input').addEventListener('change', async (e) => {
  const file = e.target.files[0];
  if (!file) return;

  const form = new FormData();
  form.append('file', file);

  try {
    const res = await authFetch('/api/cover/upload', { method: 'POST', body: form });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(errorText(data.detail) || 'Upload failed');

    customCoverId = data.cover_id;
    $('#custom-cover-name').textContent = data.filename;
    $('#btn-clear-cover').classList.remove('hidden');

    loadCoverFrame();
  } catch (err) {
    toast('Cover upload failed: ' + err.message, 'error');
  }

  // Reset input so the same file can be re-selected
  e.target.value = '';
});

$('#btn-clear-cover').addEventListener('click', () => {
  // Free the upload on the server unless a queued download still needs it —
  // those are swept by the server's cover TTL instead (BE-011).
  if (customCoverId && !submittedCoverIds.has(customCoverId)) {
    api('DELETE', `/api/cover/upload/${customCoverId}`).catch(() => {});
  }
  customCoverId = null;
  $('#custom-cover-name').textContent = '';
  $('#btn-clear-cover').classList.add('hidden');
  $('#cover-preview-img').classList.add('hidden');
  $('#cover-preview-thumb').src = '';
  $('#cover-preview-info').textContent = '';
  loadCoverFrame();
});

$('#btn-cover-preview').addEventListener('click', async () => {
  if (!customCoverId && !currentMeta?.thumbnail) {
    toast('No thumbnail or custom image available', 'error');
    return;
  }
  await loadCoverFrame();
  $('#cover-preview-img').classList.toggle('hidden', !coverFrame.src);
});

// ── DOWNLOAD ─────────────────────────────────────────────────────────────────
$('#btn-download').addEventListener('click', startDownload);

async function startDownload() {
  if (!currentMeta) { toast('Validate a URL first', 'error'); return; }

  const btn = $('#btn-download');
  if (btn.disabled) return;  // Bug #16 fix: guard against rapid re-clicks
  btn.disabled = true;
  btn.style.opacity = '0.6';

  try {
    const url = urlInput.value.trim();
    const concatenate = $('#concat-toggle').checked;
    const choice = currentChoice();

    const body = {
      url,
      download_type: choice.type,
      format: choice.format,
      bitrate: choice.bitrate,
      quality: choice.quality,
      concatenate,
      // Crossfade only applies when merging into a single file.
      crossfade: concatenate && currentCrossfade.enabled,
      crossfade_duration: currentCrossfade.duration,
      cover_settings: currentDownloadType === 'cover_audio' ? currentCoverSettings : null,
      cover_id: currentDownloadType === 'cover_audio' ? customCoverId : null,
      include_description: $('#description-toggle')?.checked || false,
      edits: currentEdits,
      skip_segments: skipFor(currentMeta),
    };

    if (body.cover_id) submittedCoverIds.add(body.cover_id);

    // Only send a track selection when it's actually partial — everything
    // ticked is just a normal album download.
    const trackTotal = $$('#tracks-list .track-check').length;
    const pickedTracks = selectedTrackNumbers();
    if (trackTotal && pickedTracks.length < trackTotal) {
      if (!pickedTracks.length) {
        toast('Select at least one track to download', 'error');
        return;
      }
      body.selected_tracks = pickedTracks;
    }

    // Whole-discography mode: one queued download per selected album, each
    // landing in its own folder. Everything else on this form applies to all
    // of them (format, bitrate, description.md, merge).
    const wantsDiscography = $('#discography-toggle')?.checked;
    if (wantsDiscography) {
      const albums = selectedAlbums();
      if (!albums.length) {
        toast('Select at least one release, or turn the option off', 'error');
        return;
      }
      const batch = await api('POST', '/api/discography/download', {
        ...body,
        albums: albums.map(a => ({ url: a.url, title: a.title })),
      });
      toast(`Queued ${countOf(batch.queued.length, 'release')}`, 'success');
      batch.skipped?.forEach(s => toast(`Skipped ${s.url}: ${s.reason}`, 'warning', 6000));
      pollDownloadBatch(batch.queued, batch.artist, batch.batch_id);
      activeSection.classList.remove('hidden');

      const qBody = $('#queue-body');
      if (qBody.classList.contains('open')) renderQueue();
      return;
    }

    const result = await api('POST', '/api/download', body);
    toast(`Download queued: ${result.title || url}`, 'success');
    pollDownload(result.download_id, result.title, result.artist);
    activeSection.classList.remove('hidden');

    const queueBody = $('#queue-body');
    if (queueBody.classList.contains('open')) renderQueue();
  } catch (err) {
    toast('Download failed: ' + err.message, 'error');
  } finally {
    btn.disabled = false;
    btn.style.opacity = '';
  }
}

// ── REAL-TIME PROGRESS (SSE + polling fallback) ───────────────────────────────

// Shared terminal-state notifier: success/error toast, plus one warning toast
// per non-fatal fallback the backend reported (e.g. crossfade → hard cut).
function notifyFinished(s, fallbackTitle, inBatch = false) {
  const name = s.title || fallbackTitle;
  // A discography is announced once, when all of it is done.
  if (!inBatch && s.status === 'completed') browserNotify('Download finished', name, s.download_id);
  if (!inBatch && s.status === 'error') browserNotify('Download failed', name, s.download_id);
  if (s.status === 'completed') {
    toast(`Downloaded: ${s.title || fallbackTitle}`, 'success');
    (s.warnings || []).forEach((w) => toast(w, 'warning', 7000));
  }
  if (s.status === 'error') toast(`Error: ${s.error_message || 'Download failed'}`, 'error');
}

// ── Browser notifications ─────────────────────────────────────────────────────
const notifyOn = () => prefs.notify && window.Notification?.permission === 'granted';

function browserNotify(title, body, tag) {
  // Someone looking at the page already sees it there.
  if (!notifyOn() || (document.visibilityState === 'visible' && document.hasFocus())) return;
  try {
    const n = new Notification(title, { body, tag });
    n.onclick = () => { window.focus(); n.close(); };
  } catch (_) { /* some phones only allow these from a service worker */ }
}

function syncNotifyButton() {
  const btn = $('#btn-notify');
  btn.classList.toggle('is-on', notifyOn());
  btn.setAttribute('aria-pressed', String(notifyOn()));
  btn.title = notifyOn() ? 'Notifications are on' : 'Notify me when a download finishes';
}

$('#btn-notify').addEventListener('click', async () => {
  if (notifyOn()) {
    remember({ notify: false });
    toast('Notifications are off', 'info');
  } else if (!window.isSecureContext || !window.Notification) {
    toast('Browsers only allow notifications on localhost or an HTTPS address.', 'warning', 7000);
  } else if (await Notification.requestPermission() === 'granted') {
    remember({ notify: true });
    toast('You’ll get a notification when a download finishes', 'success');
  } else {
    toast('Notifications are blocked for this page. Allow them in the browser’s site settings.', 'warning', 7000);
  }
  syncNotifyButton();
});
syncNotifyButton();

let _pageHidden = document.hidden;
document.addEventListener('visibilitychange', () => {
  _pageHidden = document.hidden;
  // Catch up straight away instead of waiting for the next tick.
  if (!_pageHidden) pollTrackedDownloads();
});

const TERMINAL_STATES = ['completed', 'error', 'cancelled', 'cleaned'];
// /api/downloads/status refuses more ids than MAX_DISCOGRAPHY_ALBUMS (100).
const STATUS_BATCH = 100;

async function pollTrackedDownloads() {
  // A hidden page doesn't need the progress, unless it has to announce the end.
  if (_pageHidden && !notifyOn()) return;
  const ids = Object.keys(trackedDownloads);
  if (!ids.length) {
    clearInterval(downloadPollTimer);
    downloadPollTimer = null;
    return;
  }
  for (let i = 0; i < ids.length; i += STATUS_BATCH) {
    const chunk = ids.slice(i, i + STATUS_BATCH);
    let states;
    try {
      states = await api('GET', `/api/downloads/status?ids=${chunk.join(',')}`);
    } catch (_) {
      continue;  // transient — try again next tick
    }
    chunk.forEach((id) => {
      if (!(id in trackedDownloads)) return;  // dismissed while in flight
      const s = states[id];
      // An id the server no longer knows about is never coming back.
      if (!s) { delete trackedDownloads[id]; return; }
      updateDlItem(id, s);
      if (TERMINAL_STATES.includes(s.status)) {
        const title = trackedDownloads[id];
        delete trackedDownloads[id];
        notifyFinished(s, title);
      }
    });
  }
}

function pollDownload(id, title, artist) {
  // Also reached when restoring after a refresh, where nothing else un-hides
  // the section — the downloads were tracked but invisible (FE-004).
  activeSection.classList.remove('hidden');
  const item = document.createElement('div');
  item.className = 'dl-item status-queued';
  item.id = `dl-${id}`;
  item.innerHTML = buildDlItem(id, title, artist, 'queued', 0, '', '', '', 0, false);
  activeList.prepend(item);

  trackedDownloads[id] = title;
  if (!downloadPollTimer) downloadPollTimer = setInterval(pollTrackedDownloads, 1000);
  pollTrackedDownloads();
}

// A discography batch queues one download per album. One EventSource each
// would blow past the browser's ~6-connections-per-host limit and stall the
// rest of the page, so the whole batch shares a single polling request.
function pollDownloadBatch(items, artist, batchId) {
  if (batchId) {
    _batchBanner(batchId, artist, items.length);
    const el = $(`#batch-status-${batchId}`);
    if (el) el.textContent = `Queued ${countOf(items.length, 'release')}…`;
  }

  const titles = {};
  items.forEach((d) => {
    titles[d.download_id] = d.title;
    const item = document.createElement('div');
    item.className = 'dl-item status-queued';
    item.id = `dl-${d.download_id}`;
    item.innerHTML = buildDlItem(d.download_id, d.title, artist, 'queued', 0, '', '', '', 0, false);
    activeList.prepend(item);
  });

  const pending = new Set(items.map((d) => d.download_id));
  let timer = null;

  const tick = async () => {
    // Cards the user dismissed (which also cancels them) stop being polled.
    [...pending].forEach((id) => { if (!$(`#dl-${id}`)) pending.delete(id); });
    if (!pending.size) {
      clearInterval(timer);
      if (batchId) finishBatch(batchId);
      return;
    }
    const statusEl = batchId && $(`#batch-status-${batchId}`);
    if (statusEl) {
      statusEl.textContent =
        `${items.length - pending.size} of ${items.length} finished…`;
    }

    let states;
    try {
      states = await api('GET', `/api/downloads/status?ids=${[...pending].join(',')}`);
    } catch (_) {
      return;  // transient — try again next tick
    }

    [...pending].forEach((id) => {
      const s = states[id];
      // An id the server no longer knows about is never coming back.
      if (!s) { pending.delete(id); return; }
      updateDlItem(id, s);
      if (['completed', 'error', 'cancelled', 'cleaned'].includes(s.status)) {
        pending.delete(id);
        notifyFinished(s, titles[id], true);
      }
    });
  };

  timer = setInterval(tick, 1500);
  tick();
}

// Once every album in a batch has settled, offer them all as one zip.
async function finishBatch(batchId) {
  const el = $(`#batch-status-${batchId}`);
  if (!el) return;

  let s;
  try {
    s = await api('GET', `/api/discography/batch/${batchId}`);
  } catch (err) {
    el.textContent = 'Could not read batch status: ' + err.message;
    return;
  }

  if (!s.completed) {
    el.textContent = `All ${s.total} finished, but none downloaded successfully.`;
    return;
  }

  browserNotify('All releases finished', `${s.completed} of ${s.total} ready`, batchId);
  const failedNote = s.failed ? ` · ${s.failed} failed` : '';
  el.innerHTML = `
    <div>${s.completed} of ${s.total} ready${escHtml(failedNote)} · ${fmtSize(s.total_size)}</div>
    <button class="dl-btn batch-dl-btn" onclick="downloadBatchZip('${batchId}')">
      ⬇ Download everything as one zip
    </button>`;
}

// Straight navigation rather than fetch+blob: a discography can run to
// gigabytes, and buffering that in a blob would exhaust the tab's memory.
// Letting the browser handle the response streams it to disk with its own
// progress and resume handling.
function downloadBatchZip(batchId) {
  window.location.href = `/api/discography/batch/${batchId}/file`;
}

function _batchBanner(batchId, artist, total) {
  let banner = $(`#batch-${batchId}`);
  if (banner) return banner;
  banner = document.createElement('div');
  banner.className = 'dl-item batch-banner';
  banner.id = `batch-${batchId}`;
  banner.innerHTML = `
    <div class="batch-title">${escHtml(artist || 'Discography')} — ${countOf(total, 'release')}</div>
    <div class="batch-status" id="batch-status-${batchId}">Loading…</div>`;
  activeList.prepend(banner);
  return banner;
}

// A discography runs for hours, so coming back to a fresh page is normal — not
// an edge case. Batches are re-read from the server on load so the combined-zip
// button survives a refresh instead of living only in the tab that started it.
async function restoreBatches() {
  let data;
  try {
    data = await api('GET', '/api/discography/batches');
  } catch (_) {
    return;
  }
  const batches = data.batches || [];
  if (!batches.length) return;

  activeSection.classList.remove('hidden');
  batches.forEach((b) => {
    _batchBanner(b.batch_id, b.artist, b.total);
    if (b.all_done) finishBatch(b.batch_id);
    else pollBatchSummary(b.batch_id);
  });
}

// Used for restored batches, where the per-album cards aren't on the page —
// the batch summary alone is enough to track progress and offer the zip.
function pollBatchSummary(batchId) {
  const tick = async () => {
    const el = $(`#batch-status-${batchId}`);
    if (!el) { clearInterval(timer); return; }
    let s;
    try {
      s = await api('GET', `/api/discography/batch/${batchId}`);
    } catch (_) {
      return;  // transient — try again next tick
    }
    if (s.all_done) {
      clearInterval(timer);
      finishBatch(batchId);
      return;
    }
    el.textContent = `${s.finished} of ${s.total} finished…`;
  };
  const timer = setInterval(tick, 3000);
  tick();
}

function typeLabel(s) {
  const kind = { audio: 'audio', video: 'video', cover_audio: 'cover video' }[s.download_type];
  return kind && s.format ? `${formatLabel(s.format)} ${kind}` : '';
}

function buildDlItem(id, title, artist, status, progress, speed, eta, message, total_tracks, is_concatenated, warnings, details = {}) {
  const statusBadge = {
    queued: '<span class="dl-status-badge badge-queued">Queued</span>',
    downloading: '<span class="dl-status-badge badge-downloading">Downloading</span>',
    completed: '<span class="dl-status-badge badge-completed">Done</span>',
    error: '<span class="dl-status-badge badge-error">Error</span>',
    cancelled: '<span class="dl-status-badge badge-error">Cancelled</span>',
  }[status] || '';

  // What is really in the finished file, so there is no guessing whether the
  // MP4 that was asked for is the MP4 that arrived.
  const finished = status === 'completed'
    ? describeFinished(details.media_info, details.file_size) : '';
  const metaLeft = (status === 'error' && details.error_message) || finished || message || speed || (status === 'downloading' ? 'Connecting...' : '');
  // "2m 30s" on its own is ambiguous — it could be elapsed, or the track
  // length. Only running downloads have time remaining at all; a finished one
  // showing a countdown would be nonsense even if a stale value arrived.
  const showEta = eta && status === 'downloading';
  const metaRight = [
    progress ? Math.round(progress) + '%' : '',
    showEta ? `${eta} left` : '',
  ].filter(Boolean).join(' · ');

  const showTracks = status === 'completed' && total_tracks > 1 && !is_concatenated;
  const tracksSection = showTracks ? `
    <div id="tracks-${id}" class="track-dl-list hidden"></div>` : '';

  // Merged files carry chapter markers — offer them as a copyable tracklist
  // (YouTube ignores embedded chapters, so uploaders paste this into the description).
  const showChapters = status === 'completed' && is_concatenated && total_tracks > 1;
  const chaptersSection = showChapters ? `
    <div id="chapters-${id}" class="chapters-box hidden"></div>` : '';

  return `
    <div class="dl-header">
      <div style="flex:1;min-width:0">
        <div class="dl-title">${escHtml(title || 'Loading...')}</div>
        <div class="dl-artist">${escHtml([artist, status === 'completed' ? '' : typeLabel(details)].filter(Boolean).join(' · '))}</div>
      </div>
      ${statusBadge}
      <button class="dl-dismiss-btn" onclick="dismissDl('${id}','${status}')" title="Dismiss">×</button>
    </div>
    <div class="dl-progress-bar">
      <div class="dl-progress-fill" style="width:${progress || 0}%"></div>
    </div>
    <div class="dl-meta">
      <span>${escHtml(metaLeft)}</span>
      <span>${metaRight}</span>
    </div>
    ${(warnings || []).map((w) => `<div class="dl-warning">⚠ ${escHtml(w)}</div>`).join('')}
    ${status === 'completed' ? `
      <div class="dl-actions">
        <button class="dl-btn" onclick="downloadFile('${id}')">⬇ Download File</button>
        <button class="dl-btn" data-play="${id}" data-name="${escHtml(title || '')}">▶ Play</button>
        ${showTracks ? `<button class="dl-btn" onclick="toggleTracks('${id}')">↓ Tracks (${total_tracks})</button>` : ''}
        ${showChapters ? `<button class="dl-btn" onclick="toggleChapters('${id}')">≡ Chapters</button>` : ''}
        <button class="dl-btn" onclick="keepFile('${id}', true)">Keep</button>
        ${details.media_info?.missing ? `<button class="dl-btn redo" onclick="redoDl('${id}')">↻ Get the ${details.media_info.missing} missing song${details.media_info.missing === 1 ? '' : 's'}</button>` : ''}
        ${details.matched ? `<button class="dl-btn${details.unsure ? ' attention' : ''}" onclick="toggleVersions('${id}')">Wrong version?</button>` : ''}
      </div>` : status === 'downloading' || status === 'queued' ? `
      <div class="dl-actions">
        <button class="dl-btn danger" onclick="dismissDl('${id}','${status}')">✕ Cancel</button>
      </div>` : status === 'error' ? `
      <div class="dl-actions">
        <button class="dl-btn" onclick="retryDl('${id}')">↻ Try again</button>
      </div>` : ''}
    ${tracksSection}
    ${chaptersSection}
    ${status === 'completed' && details.matched ? `<div id="versions-${id}" class="track-dl-list versions hidden"></div>` : ''}
  `;
}

// ── CHAPTERS (copyable tracklist for merged files) ────────────────────────────
async function toggleChapters(id) {
  const box = $(`#chapters-${id}`);
  if (!box) return;
  box.classList.toggle('hidden');
  if (box.classList.contains('hidden') || box.dataset.loaded) return;

  box.innerHTML = '<div class="empty-msg">Loading chapters…</div>';
  try {
    const data = await api('GET', `/api/download/${id}/chapters`);
    const chs = data.chapters || [];
    if (!chs.length) {
      box.innerHTML = '<div class="empty-msg">No chapters found in this file</div>';
      box.dataset.loaded = 'true';
      return;
    }
    box.dataset.tracklist = '-- TRACKLIST --\n' + chs.map(c => `${c.time} - ${c.title}`).join('\n');
    box.innerHTML = `
      <table class="chapters-table"><tbody>
        ${chs.map(c => `
          <tr><td class="ch-time">${escHtml(c.time)}</td><td>${escHtml(c.title || '—')}</td></tr>
        `).join('')}
      </tbody></table>
      <button class="dl-btn" onclick="copyChapters('${id}')">⧉ Copy for YouTube description</button>
      <a class="dl-btn" href="/api/download/${id}/description.md" download>⬇ description.md</a>
    `;
    box.dataset.loaded = 'true';
  } catch (err) {
    box.innerHTML = `<div class="empty-msg">${escHtml(err.message || 'Could not load chapters')}</div>`;
  }
}

function copyChapters(id) {
  const text = $(`#chapters-${id}`)?.dataset.tracklist || '';
  if (!text) return;
  navigator.clipboard.writeText(text).then(
    () => toast('Tracklist copied — paste it into the YouTube description', 'success'),
    () => toast('Copy failed — your browser blocked clipboard access', 'error'),
  );
}

window.toggleChapters = toggleChapters;
window.copyChapters = copyChapters;

function updateDlItem(id, s) {
  const el = $(`#dl-${id}`);
  if (!el) return;
  el.className = `dl-item status-${s.status}`;
  el.innerHTML = buildDlItem(
    id, s.title, s.artist, s.status,
    s.progress, s.speed, s.eta, s.message, s.total_tracks, s.is_concatenated,
    s.warnings, s
  );
  window.updateLinkRow?.(id, s);
}

async function dismissDl(id, status) {
  if (status === 'downloading' || status === 'queued') {
    try { await api('DELETE', `/api/download/${id}`); } catch (_) {}
    delete trackedDownloads[id];
    toast('Download cancelled', 'info');
  }
  const el = $(`#dl-${id}`);
  if (el) el.remove();
}

// Starts a failed download again with the options it had.
async function retryDl(id) {
  const btn = $(`#dl-${id} .dl-actions .dl-btn`);
  if (btn) btn.disabled = true;
  try {
    const next = await api('POST', `/api/download/${id}/retry`);
    $(`#dl-${id}`)?.remove();
    window.moveLinkRow?.(id, next.download_id);
    pollDownload(next.download_id, next.title, next.artist);
    if (next.batch_id) pollBatchSummary(next.batch_id);
  } catch (err) {
    toast(err.message, 'error', 6000);
    if (btn) btn.disabled = false;
  }
}
window.retryDl = retryDl;

document.addEventListener('click', (e) => {
  const btn = e.target.closest('[data-play]');
  if (btn) playDownload(btn.dataset.play, btn.dataset.name, Number(btn.dataset.at || 0));
});

async function toggleTracks(id) {
  const container = $(`#tracks-${id}`);
  if (!container) return;

  if (container.dataset.loaded === 'true') {
    container.classList.toggle('hidden');
    return;
  }

  container.innerHTML = '<div style="padding:4px;color:var(--text-3);font-size:11px">Loading...</div>';
  container.classList.remove('hidden');

  try {
    const tracks = await api('GET', `/api/download/${id}/tracks`);
    if (!tracks.length) {
      container.innerHTML = '<div style="padding:4px;color:var(--text-3);font-size:11px">No tracks found</div>';
    } else {
      container.innerHTML = tracks.map(t => `
        <div class="track-dl-item">
          <span class="track-dl-num">${t.index}</span>
          <span class="track-dl-name">${escHtml(t.stem)}</span>
          <button class="track-dl-btn" data-play="${id}" data-at="${t.index - 1}" title="Play">▶</button>
          <a href="/api/download/${id}/track/${encodeURIComponent(t.name)}"
             download="${escHtml(t.name)}" class="track-dl-btn">↓</a>
        </div>
      `).join('');
    }
    container.dataset.loaded = 'true';
  } catch (err) {
    container.innerHTML = '<div style="padding:4px;color:var(--text-3);font-size:11px">Could not load tracks</div>';
    container.dataset.loaded = 'true';
  }
}

// Bug #13 fix: use fetch so 404/410 errors show a toast, not a blank error page
async function downloadFile(id) {
  // Check the file is still there first, so a cleaned-up download gives a
  // toast rather than dumping a JSON error into the tab.
  try {
    const s = await api('GET', `/api/download/${id}/status`);
    if (['cleaned', 'error', 'cancelled'].includes(s.status)) {
      toast('That file is no longer on the server — download it again', 'error');
      return;
    }
  } catch (err) {
    toast('Download failed: ' + err.message, 'error');
    return;
  }

  // Straight navigation rather than fetch + blob: a merged album can be
  // hundreds of megabytes, and a blob holds the whole thing in tab memory
  // before writing it. The browser streams it to disk instead, and names it
  // from Content-Disposition — which is now a plain .mp3 for single files and
  // a .zip only when there's genuinely more than one file to carry.
  window.location.href = `/api/download/${id}/file`;
}

async function keepFile(id, keep) {
  await api('POST', `/api/download/${id}/keep`, { keep });
  toast(keep ? 'File marked as keep' : 'File will be cleaned up', 'info');
}

// Expose globally for inline handlers
window.dismissDl = dismissDl;
window.keepFile = keepFile;
window.downloadFile = downloadFile;
window.toggleTracks = toggleTracks;

// ── QUEUE ─────────────────────────────────────────────────────────────────────
async function renderQueue() {
  try {
    const items = await api('GET', '/api/queue');
    const list = $('#queue-list');
    const badge = $('#queue-badge');
    badge.textContent = items.length;

    if (!items.length) {
      list.innerHTML = '<div class="empty-msg">Queue is empty</div>';
      return;
    }

    list.innerHTML = items.map((item, i) => `
      <div class="dl-item status-${item.status}">
        <div class="dl-header">
          <div>
            <div class="dl-title">${escHtml(item.title || item.url)}</div>
            <div class="dl-artist">${escHtml([item.artist, typeLabel(item)].filter(Boolean).join(' · '))}</div>
          </div>
          <span class="dl-status-badge badge-${item.status}">${item.status}</span>
        </div>
        <div class="dl-progress-bar">
          <div class="dl-progress-fill" style="width:${item.progress || 0}%"></div>
        </div>
        <div class="dl-meta">
          <span>${i + 1} of ${items.length} in queue</span>
          <span>${[
            item.progress ? Math.round(item.progress) + '%' : '',
            item.status === 'downloading' && item.eta ? `${escHtml(item.eta)} left` : '',
          ].filter(Boolean).join(' · ')}</span>
        </div>
        ${(item.warnings || []).map((w) => `<div class="dl-warning">⚠ ${escHtml(w)}</div>`).join('')}
      </div>
    `).join('');
  } catch (err) {
    $('#queue-list').innerHTML = '<div class="empty-msg">Failed to load queue</div>';
  }
}

// ── HISTORY ───────────────────────────────────────────────────────────────────
let historyPage = 1, historySearch = '', historySortBy = 'completed_at', historySortDir = 'desc';

function initHistory() {
  const body = $('#history-content');
  body.innerHTML = `
    <div class="history-controls">
      <input type="text" class="history-search" id="h-search" placeholder="Search title or artist…" value="${historySearch}">
      <select class="bitrate-select" id="h-platform" style="min-width:110px">
        <option value="">All platforms</option>
        <option value="youtube">YouTube</option>
        <option value="soundcloud">SoundCloud</option>
        <option value="bandcamp">Bandcamp</option>
        <option value="spotify">Spotify</option>
      </select>
    </div>
    <div id="history-table-wrap"></div>
    <div class="history-actions-row">
      <button class="btn-secondary" style="color:var(--red)" onclick="clearHistory()">Clear History</button>
    </div>
    <div id="history-pagination"></div>
  `;

  $('#h-search').addEventListener('input', debounce(e => {
    historySearch = e.target.value;
    historyPage = 1;
    fetchHistory();
  }, 400));

  $('#h-platform').addEventListener('change', () => fetchHistory());
  fetchHistory();
}

async function fetchHistory() {
  const platform = $('#h-platform')?.value || '';
  try {
    const data = await api('GET',
      `/api/history?page=${historyPage}&search=${encodeURIComponent(historySearch)}&sort_by=${historySortBy}&sort_dir=${historySortDir}&platform=${platform}`
    );
    renderHistoryTable(data);
  } catch (_) {}
}

function renderHistoryTable(data) {
  const wrap = $('#history-table-wrap');
  if (!data.items?.length) {
    wrap.innerHTML = '<div class="empty-msg">No downloads yet</div>';
    return;
  }

  const cols = [
    { key: 'title', label: 'Title' },
    { key: 'artist', label: 'Artist' },
    { key: 'platform', label: 'Platform' },
    { key: 'format', label: 'Format' },
    { key: 'file_size', label: 'Size' },
    { key: 'completed_at', label: 'Date' },
  ];

  wrap.innerHTML = `
    <table class="history-table">
      <thead>
        <tr>${cols.map(c => `
          <th onclick="sortHistory('${c.key}')" title="Sort by ${c.label}">
            ${c.label} ${historySortBy === c.key ? (historySortDir === 'asc' ? '↑' : '↓') : ''}
          </th>`).join('')}
        </tr>
      </thead>
      <tbody>
        ${data.items.map(row => `
          <tr>
            <td title="${escHtml(row.title || '')}">
              <div class="h-title-cell">
                <span class="h-title-text">${escHtml(row.title || '—')}</span>
                ${row.available ? `<button class="h-dl-btn" data-play="${row.download_id}" data-name="${escHtml(row.title || '')}" title="Play">▶</button><button class="h-dl-btn" onclick="downloadFile('${row.download_id}')" title="Download file">⬇</button>` : ''}
              </div>
            </td>
            <td>${escHtml(row.artist || '—')}</td>
            <td>${escHtml(row.platform || '—')}</td>
            <td>${escHtml((row.format || '').toUpperCase()) || '—'}</td>
            <td>${row.file_size ? fmtSize(row.file_size) : '—'}</td>
            <td>${row.completed_at ? fmtDate(row.completed_at) : '—'}</td>
          </tr>
        `).join('')}
      </tbody>
    </table>
  `;

  // Pagination
  const pg = $('#history-pagination');
  if (data.pages > 1) {
    const pages = Array.from({ length: data.pages }, (_, i) => i + 1);
    pg.innerHTML = `<div class="history-pagination">
      ${pages.slice(0, 10).map(p => `
        <button class="page-btn ${p === data.page ? 'active' : ''}" onclick="goHistoryPage(${p})">${p}</button>
      `).join('')}
    </div>`;
  } else {
    pg.innerHTML = '';
  }
}

function sortHistory(col) {
  if (historySortBy === col) {
    historySortDir = historySortDir === 'asc' ? 'desc' : 'asc';
  } else {
    historySortBy = col;
    historySortDir = 'desc';
  }
  fetchHistory();
}

function goHistoryPage(p) { historyPage = p; fetchHistory(); }

async function clearHistory() {
  if (!confirm('Clear all download history?')) return;
  await api('DELETE', '/api/history');
  toast('History cleared', 'info');
  fetchHistory();
}

window.sortHistory = sortHistory;
window.goHistoryPage = goHistoryPage;
window.clearHistory = clearHistory;

// ── STATISTICS ────────────────────────────────────────────────────────────────
async function loadStats() {
  const el = $('#stats-content');
  el.innerHTML = '<div class="empty-msg">Loading…</div>';
  try {
    const s = await api('GET', '/api/statistics');
    el.innerHTML = `
      <div class="stats-grid">
        <div class="stat-card">
          <div class="stat-value">${s.total_downloads}</div>
          <div class="stat-label">Total Downloads</div>
        </div>
        <div class="stat-card">
          <div class="stat-value">${s.total_size_display}</div>
          <div class="stat-label">Total Downloaded</div>
        </div>
        <div class="stat-card">
          <div class="stat-value">${s.storage_display}</div>
          <div class="stat-label">Storage Used</div>
        </div>
      </div>

      <div class="chart-container">
        <div class="chart-title">Downloads — Last 7 Days</div>
        <div class="activity-chart">
          ${(() => {
            const counts = s.activity_7d.map(d => d.count);
            const max = Math.max(...counts, 1);
            return counts.map((c, i) => `
              <div class="activity-bar" style="height:${Math.max(3, (c/max)*100)}%"
                   title="${s.activity_7d[i].date}: ${c} downloads"></div>
            `).join('');
          })()}
        </div>
      </div>

      ${s.by_platform?.length ? `
      <div class="chart-container">
        <div class="chart-title">By Platform</div>
        <div class="bar-chart">
          ${(() => {
            const total = s.by_platform.reduce((a, b) => a + b.count, 0) || 1;
            return s.by_platform.map(p => `
              <div class="bar-row">
                <span class="bar-label">${escHtml(p.platform || 'unknown')}</span>
                <div class="bar-track"><div class="bar-fill" style="width:${(p.count/total)*100}%"></div></div>
                <span class="bar-count">${p.count}</span>
              </div>
            `).join('');
          })()}
        </div>
      </div>` : ''}

      ${s.top_artists?.length ? `
      <div class="chart-container">
        <div class="chart-title">Top Artists</div>
        <div class="bar-chart">
          ${(() => {
            const max = s.top_artists[0]?.count || 1;
            return s.top_artists.slice(0, 5).map(a => `
              <div class="bar-row">
                <span class="bar-label">${escHtml(a.artist || 'Unknown')}</span>
                <div class="bar-track"><div class="bar-fill" style="width:${(a.count/max)*100}%"></div></div>
                <span class="bar-count">${a.count}</span>
              </div>
            `).join('');
          })()}
        </div>
      </div>` : ''}
    `;
  } catch (err) {
    el.innerHTML = `<div class="empty-msg">Error: ${escHtml(err.message)}</div>`;
  }
}

// ── BACKUP ────────────────────────────────────────────────────────────────────
async function loadBackup() {
  const el = $('#backup-content');
  try {
    const backups = await api('GET', '/api/backup');
    el.innerHTML = `
      <div class="backup-actions">
        <button class="btn-secondary" onclick="createBackup()">+ Create Backup</button>
        <button class="btn-secondary" onclick="this.nextElementSibling.click()">Add a saved backup</button>
        <input type="file" accept=".zip" class="hidden" onchange="uploadBackup(this)">
      </div>
      <div class="backup-list" id="backup-list">
        ${!backups.length
          ? '<div class="empty-msg">No backups yet</div>'
          : backups.map(b => `
            <div class="backup-item">
              <div>
                <div class="backup-name">${escHtml(b.filename)}</div>
                <div class="backup-meta">${b.file_count} files · ${fmtSize(b.size)} · ${fmtDate(b.created_at)}</div>
              </div>
              <div class="backup-actions-row">
                <button class="dl-btn" onclick="restoreBackup('${b.id}')">Restore</button>
                <a href="/api/backup/${b.id}/download" class="dl-btn" download>⬇</a>
                <button class="dl-btn danger" onclick="deleteBackup('${b.id}')">✕</button>
              </div>
            </div>
          `).join('')}
      </div>
    `;
  } catch (err) {
    el.innerHTML = `<div class="empty-msg">Error loading backups</div>`;
  }
}

async function createBackup() {
  try {
    toast('Creating backup…', 'info');
    const result = await api('POST', '/api/backup', {});
    toast(`Backup created: ${result.filename} (${fmtSize(result.size)})`, 'success');
    loadBackup();
  } catch (err) {
    toast('Backup failed: ' + err.message, 'error');
  }
}

async function uploadBackup(input) {
  const file = input.files[0];
  if (!file) return;
  toast('Adding the backup…', 'info');
  try {
    const res = await authFetch('/api/backup/upload', { method: 'POST', body: file });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) throw new Error(errorText(data.detail) || `HTTP ${res.status}`);
    toast('Backup added. Press Restore to use it', 'success');
  } catch (err) {
    toast('Backup not added: ' + err.message, 'error');
  }
  loadBackup();
}

async function restoreBackup(id) {
  if (!confirm('Bring back the files, history and followed artists of this backup? Nothing you have now is replaced or deleted.')) return;
  toast('Restoring…', 'info');
  try {
    const r = await api('POST', `/api/backup/${id}/restore`);
    toast(`Restored: ${r.downloads} downloads, ${r.history} history entries, ${r.follows} followed artists`, 'success');
  } catch (err) {
    toast('Restore failed: ' + err.message, 'error');
  }
}

async function deleteBackup(id) {
  if (!confirm('Delete this backup?')) return;
  await api('DELETE', `/api/backup/${id}`);
  toast('Backup deleted', 'info');
  loadBackup();
}

window.createBackup = createBackup;
window.uploadBackup = uploadBackup;
window.restoreBackup = restoreBackup;
window.deleteBackup = deleteBackup;

// ── PLATFORM STATUS (header dots) ────────────────────────────────────────────
async function checkPlatforms() {
  try {
    const status = await api('GET', '/api/platforms');
    for (const [p, online] of Object.entries(status)) {
      const dot = $(`.platform-pill[data-platform="${p}"] .status-dot`);
      if (dot) dot.classList.toggle('online', online);
    }
  } catch (_) {}
}

// ── HELP MODAL ────────────────────────────────────────────────────────────────
$('#btn-help').addEventListener('click', () => {
  $('#help-modal').classList.remove('hidden');
  showBuildInfo();
});

// Which build is running and whether YouTube cookies loaded — answers "did my
// update/cookies actually take effect?" without a terminal.
async function showBuildInfo() {
  const el = $('#build-info');
  try {
    const h = await api('GET', '/api/health');
    el.textContent = `Build ${h.build || 'unknown'} · YouTube cookies: ${h.youtube_cookies ? 'loaded' : 'not set'}`;
  } catch (_) {
    el.textContent = '';
  }
}

// ── CLEAN NOW ─────────────────────────────────────────────────────────────────
// Deletes everything downloads left on the server, at once instead of after the
// retention window. Asks first and lists what goes, because this destroys files
// the user may not have collected yet.
const countOf = (n, one, many = `${one}s`) => `${n} ${n === 1 ? one : many}`;

function cleanupQuestion(p) {
  const running = p.active_downloads;
  const parts = [];
  if (p.items) {
    parts.push(`• ${countOf(p.items, 'finished download')} (${p.size}), including files marked Keep `
      + "and discography ZIPs you haven't collected");
  }
  if (p.orphans && !running) {
    const names = p.orphan_names.map((n) => `     ${n}`);
    if (p.orphans > names.length) names.push(`     …and ${p.orphans - names.length} more`);
    parts.push(`• ${countOf(p.orphans, 'file or folder', 'files and folders')} Median has no record of `
      + `(${p.orphan_size}):\n${names.join('\n')}`);
  }
  if (p.covers && !running) {
    parts.push(`• ${countOf(p.covers, 'saved cover picture')} (${p.cover_size}), made again when needed`);
  }
  return `Delete this from the server and free ${p.total_size}?\n\n${parts.join('\n')}\n\n`
    + "This can't be undone. History, statistics, followed artists and backups stay."
    + (running ? `\n\n${countOf(running, 'download')} still running will be left alone.` : '');
}

function hideEmptyDownloads() {
  if (!activeList.children.length) activeSection.classList.add('hidden');
}

async function cleanNow() {
  const buttons = [$('#btn-cleanup'), $('#disk-clean')];
  if (buttons.some((b) => b.disabled)) return;
  buttons.forEach((b) => { b.disabled = true; });

  try {
    const p = await api('GET', '/api/cleanup/preview');
    const idle = !p.active_downloads;
    if (!p.items && !(idle && (p.orphans || p.covers))) {
      toast(idle ? 'Nothing to clean. No downloads are left on the server'
        : 'Nothing to clean while a download is running', 'info');
      return;
    }
    if (!confirm(cleanupQuestion(p))) return;

    // Only what the question listed: strays that weren't shown stay.
    const strays = idle && p.orphans > 0;
    const r = await api('POST', `/api/cleanup/now?include_orphans=${strays}`);
    toast(`Cleaned. ${r.freed} freed`, 'success', 6000);

    // Cards whose files are gone. A batch only has the button once it's finished.
    activeList.querySelectorAll('.status-completed, .batch-banner:not(#artists-run):has(.batch-dl-btn)')
      .forEach((el) => el.remove());
    hideEmptyDownloads();
    document.dispatchEvent(new Event('median:cleaned'));

    // Reflect the emptied server in whatever panels are open
    if ($('#queue-body')?.classList.contains('open')) renderQueue();
    if ($('#history-body')?.classList.contains('open')) initHistory();
    if ($('#stats-body')?.classList.contains('open')) loadStats();
  } catch (err) {
    toast('Cleanup failed: ' + err.message, 'error');
  } finally {
    buttons.forEach((b) => { b.disabled = false; });
    loadServerStatus();
  }
}
$('#btn-cleanup').addEventListener('click', cleanNow);
$('#disk-clean').addEventListener('click', cleanNow);

$('#modal-close').addEventListener('click', () => $('#help-modal').classList.add('hidden'));
$('#help-modal').addEventListener('click', e => {
  if (e.target === e.currentTarget) e.currentTarget.classList.add('hidden');
});

// ── UTILS ─────────────────────────────────────────────────────────────────────
function escHtml(s) {
  return String(s || '')
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;');
}

function fmtSize(bytes) {
  if (!bytes) return '—';
  if (bytes < 1024) return bytes + ' B';
  if (bytes < 1048576) return (bytes / 1024).toFixed(1) + ' KB';
  if (bytes < 1073741824) return (bytes / 1048576).toFixed(1) + ' MB';
  return (bytes / 1073741824).toFixed(2) + ' GB';
}

function fmtDur(seconds) {
  if (!seconds) return '';
  const total = Math.floor(seconds);   // yt-dlp returns floats — floor to int
  const h = Math.floor(total / 3600);
  const m = Math.floor((total % 3600) / 60);
  const s = total % 60;
  if (h > 0) return `${h}:${String(m).padStart(2,'0')}:${String(s).padStart(2,'0')}`;
  return `${m}:${String(s).padStart(2,'0')}`;
}

function fmtDate(dateStr) {
  if (!dateStr) return '—';
  const d = new Date(dateStr);
  return isNaN(d) ? dateStr : d.toLocaleDateString(undefined, { month: 'short', day: 'numeric', year: 'numeric' });
}

function debounce(fn, ms) {
  let t;
  return (...args) => { clearTimeout(t); t = setTimeout(() => fn(...args), ms); };
}

// ── INIT ─────────────────────────────────────────────────────────────────────
(function init() {
  checkPlatforms();
  setInterval(checkPlatforms, 60000);
  restoreBatches();

  // Bug #16 fix: Restore active downloads from localStorage but validate each ID
  // against the server first — skip IDs that no longer exist in the DB.
  let saved = [];
  try { saved = JSON.parse(storageGet('median_active', '[]')) || []; } catch (_) {}
  saved.forEach(async ({ id, title, artist }) => {
    try {
      const s = await api('GET', `/api/download/${id}/status`);
      // Only resume polling for IDs that still exist and aren't finished
      if (s && !['cleaned', 'error', 'cancelled'].includes(s.status)) {
        pollDownload(id, s.title || title, s.artist || artist);
      }
      // If completed, show it as done without restarting the poller
      else if (s && s.status === 'completed') {
        activeSection.classList.remove('hidden');
        const item = document.createElement('div');
        item.className = 'dl-item status-completed';
        item.id = `dl-${id}`;
        item.innerHTML = buildDlItem(
          id, s.title || title, s.artist || artist, 'completed', 100, '', '', '',
          s.total_tracks, s.is_concatenated, s.warnings, s
        );
        activeList.appendChild(item);
      }
    } catch (_) {
      // ID doesn't exist on server — silently skip (don't start poller)
    }
  });

  // Persist only active (non-finished) download IDs before unload
  window.addEventListener('beforeunload', () => {
    const active = Object.keys(trackedDownloads).map(id => {
      const el = $(`#dl-${id}`);
      return {
        id,
        title: el?.querySelector('.dl-title')?.textContent || '',
        artist: el?.querySelector('.dl-artist')?.textContent || '',
      };
    });
    storageSet('median_active', JSON.stringify(active));
  });
})();
