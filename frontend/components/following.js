/* Your Bandcamp artists: who a Bandcamp account follows, each one press from the preview. */

(function () {
  const header = $('[data-panel=artists]');
  const form = $('#artists-form');
  if (!header || !form) return;

  const nameInput = $('#artists-user');
  const showBtn = $('#artists-show');
  const refreshBtn = $('#artists-refresh');
  const status = $('#artists-status');
  const tools = $('#artists-tools');
  const filterInput = $('#artists-filter');
  const sortSelect = $('#artists-sort');
  const list = $('#artists-list');

  const USER_KEY = 'median_bandcamp_user';
  const HINT = 'Type your Bandcamp username, or paste your profile link, to see the artists you follow there.';
  const onTouch = window.matchMedia('(pointer: coarse)');

  let artists = [];     // newest follow first, each with its tile in `el`
  let shown = null;     // { user, total, truncated } of the list on the page
  let request = 0;      // the latest one; older answers are dropped
  let asked = '';       // the name being loaded, '' when nothing is
  let opening = null;   // the artist being looked up

  const isOpen = () => header.classList.contains('open');

  function say(text, isError = false) {
    status.textContent = text;
    status.classList.toggle('is-error', isError);
  }

  function webUrl(value) {
    try {
      const url = new URL(value);
      return /^https?:$/.test(url.protocol) ? url.href : '';
    } catch (_) { return ''; }
  }

  // "Møl" is found by "mol", and "أحمد" by "احمد".
  const LETTERS = { ø: 'o', ł: 'l', đ: 'd', ð: 'd', þ: 'th', æ: 'ae', œ: 'oe', ß: 'ss', ı: 'i' };
  const fold = (text) => text.toLowerCase().normalize('NFKD')
    .replace(/\p{M}/gu, '').replace(/[øłđðþæœßı]/g, (c) => LETTERS[c]);
  const setKey = (a) => { a.key = fold(`${a.name}\n${a.location}\n${a.genre || ''}`); };

  // ── The list ───────────────────────────────────────────────────────────────
  function buildTile(a) {
    const el = document.createElement('button');
    el.type = 'button';
    el.className = 'artist-tile';
    el.title = a.location ? `${a.name}, ${a.location}` : a.name;
    el.innerHTML = `
      <span class="artist-pic"><span aria-hidden="true">${escHtml([...a.name][0].toUpperCase())}</span></span>
      <span class="artist-name" dir="auto">${escHtml(a.name)}</span>
      <span class="artist-genre" dir="auto">${escHtml(a.genre)}</span>`;
    const src = webUrl(a.image);
    if (src) {
      const img = document.createElement('img');
      img.alt = '';
      img.width = 120;
      img.height = 120;
      img.loading = 'lazy';
      img.decoding = 'async';
      img.referrerPolicy = 'no-referrer';
      img.addEventListener('error', () => img.remove());
      img.src = src;
      el.firstElementChild.appendChild(img);
    }
    return el;
  }

  function showList(data) {
    artists = (data.artists || []).map((a) => ({
      id: a.id,
      name: String(a.name || '').trim() || 'No name',
      url: webUrl(a.url),
      location: a.location || '',
      image: a.image,
      genre: a.genre,
    })).filter((a) => a.url);
    artists.forEach((a) => { a.el = buildTile(a); setKey(a); });
    shown = { user: data.user, total: data.total, truncated: data.truncated };
    tools.classList.toggle('hidden', !artists.length);
    refreshBtn.classList.remove('hidden');
    sortList();
    applyFilter();
    watchGenres();
  }

  function clearList() {
    artists = [];
    shown = null;
    list.replaceChildren();
    list.classList.add('hidden');
    tools.classList.add('hidden');
    refreshBtn.classList.add('hidden');
    filterInput.value = '';
    watchGenres();
  }

  function sortList() {
    const sorted = [...artists];
    if (sortSelect.value === 'name') {
      const { compare } = new Intl.Collator(undefined, { sensitivity: 'base', numeric: true });
      sorted.sort((a, b) => compare(a.name, b.name));
    }
    list.replaceChildren(...sorted.map((a) => a.el));
    list.scrollTop = 0;
  }

  const matching = () => {
    const wanted = fold(filterInput.value.trim());
    return artists.filter((a) => a.key.includes(wanted));
  };

  function applyFilter() {
    const found = new Set(matching());
    artists.forEach((a) => a.el.classList.toggle('hidden', !found.has(a)));
    list.classList.toggle('hidden', !found.size);
    list.scrollTop = 0;
    if (!artists.length) {
      say(`“${shown.user}” doesn’t follow any artists on Bandcamp.`);
    } else if (!found.size) {
      say(`No artist matches “${filterInput.value.trim()}”.`);
    } else {
      const all = countOf(shown.truncated ? Math.max(shown.total || 0, artists.length) : artists.length, 'artist');
      say((found.size < artists.length ? `${found.size} of ${all}` : all)
        + (shown.truncated ? ` · only the first ${artists.length} are listed` : ''));
    }
  }

  // ── Loading ────────────────────────────────────────────────────────────────
  // A corrected name can be sent while the first one is still loading.
  function syncButtons() {
    const busy = !!asked && nameInput.value.trim() === asked;
    showBtn.disabled = busy;
    showBtn.textContent = busy ? 'Loading…' : 'Show artists';
    refreshBtn.disabled = !!asked;
  }

  async function load(user, { refresh = false, focusFilter = false } = {}) {
    const mine = ++request;
    asked = user;
    syncButtons();
    if (!refresh) clearList();
    say(refresh ? 'Refreshing…' : 'Loading the artists you follow…');
    try {
      const data = await api('POST', '/api/bandcamp/following', { user, refresh });
      if (mine !== request) return;
      if (nameInput.value.trim() === user && data.user) nameInput.value = data.user;
      storageSet(USER_KEY, data.user || user);
      showList(data);
      // Not on touch screens, where it would open the keyboard.
      const at = document.activeElement;
      if (focusFilter && !onTouch.matches && (at === document.body || form.contains(at))) filterInput.focus();
    } catch (err) {
      if (mine === request) say(err.message, true);
    } finally {
      if (mine === request) {
        asked = '';
        syncButtons();
      }
    }
  }

  // ── Genres ─────────────────────────────────────────────────────────────────
  // Each unknown one costs the server a slow visit to Bandcamp, so only the
  // artists on screen are asked about, a few at a time.
  const BATCH = 6;
  let waiting = [];          // on screen without a genre, the latest to appear first
  let genresCall = null;     // the AbortController of the one request in flight
  let genresStopped = false;
  let genreTimer = null;

  const byTile = new WeakMap();
  const watcher = new IntersectionObserver((entries) => {
    const changed = new Set(entries.map((e) => byTile.get(e.target)));
    entries.forEach((e) => { byTile.get(e.target).onScreen = e.isIntersecting; });
    const appeared = entries.filter((e) => e.isIntersecting)
      .sort((a, b) => a.boundingClientRect.top - b.boundingClientRect.top
        || a.boundingClientRect.left - b.boundingClientRect.left)
      .map((e) => byTile.get(e.target));
    waiting = [...appeared, ...waiting.filter((a) => !changed.has(a))];
    planGenres();
  });

  function watchGenres() {
    watcher.disconnect();
    genresCall?.abort();
    waiting = [];
    genresStopped = false;
    artists.filter((a) => a.genre === null && Number.isInteger(a.id)).forEach((a) => {
      byTile.set(a.el, a);
      watcher.observe(a.el);
    });
  }

  // The pause lets rows that only scroll past leave again.
  function planGenres() {
    clearTimeout(genreTimer);
    if (waiting.length && !genresCall && !genresStopped) genreTimer = setTimeout(askGenres, 300);
  }

  async function askGenres() {
    if (!isOpen() || opening || !waiting.length || genresCall || genresStopped) return;
    const from = artists;
    const batch = waiting.splice(0, BATCH);
    const call = new AbortController();
    genresCall = call;
    try {
      // Not api(): the server stops its visits when this request is dropped.
      const res = await authFetch(`${API}/api/bandcamp/genres`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ user: shown.user, ids: batch.map((a) => a.id) }),
        signal: call.signal,
      });
      if (!res.ok) throw new Error(`HTTP ${res.status}`);
      const { genres, paused } = await res.json();
      if (from !== artists) return;
      batch.forEach((a) => {
        watcher.unobserve(a.el);
        const genre = genres?.[a.id];
        if (!genre) return;
        a.genre = genre;
        a.el.querySelector('.artist-genre').textContent = genre;
        setKey(a);
      });
      if (paused) genresStopped = true;
    } catch (_) {
      if (from !== artists) return;
      if (call.signal.aborted) waiting = [...batch.filter((a) => a.onScreen), ...waiting];
      else genresStopped = true;   // the list works without them
    } finally {
      genresCall = null;
      planGenres();
    }
  }

  // ── Opening an artist ──────────────────────────────────────────────────────
  // The preview and the album list share one place on the page, so a second
  // lookup has to wait: its answers would mix with the first one's.
  async function openArtist(artist) {
    if (opening === artist) return;
    if (opening || discoLoading || btnValidate.classList.contains('loading')) {
      toast('Still looking up the last one. Try again in a moment.', 'info');
      return;
    }
    opening = artist;
    genresCall?.abort();   // the artist's page goes first
    const { el } = artist;
    const hadFocus = document.activeElement === el;
    el.disabled = true;
    let userMoved = false;
    const moved = () => { userMoved = true; };
    const moves = ['wheel', 'touchmove', 'pointerdown', 'keydown'];
    try {
      urlInput.value = artist.url;
      urlInput.dispatchEvent(new Event('input'));
      window.scrollTo({ top: 0, behavior: 'smooth' });
      await validateURL();
      if (!currentMeta) {
        el.disabled = false;
        if (hadFocus) el.focus({ preventScroll: true });
        return;   // the reason is under the link field, where the page now is
      }
      metaSection.tabIndex = -1;
      metaSection.focus({ preventScroll: true });
      showPreview();
      moves.forEach((type) => window.addEventListener(type, moved, { passive: true }));
      const link = urlInput.value;
      while (discoLoading) await new Promise((done) => { setTimeout(done, 150); });
      // The album list has pushed the Download button down.
      if (!userMoved && currentMeta && urlInput.value === link) showPreview();
    } finally {
      moves.forEach((type) => window.removeEventListener(type, moved));
      el.disabled = false;
      opening = null;
      planGenres();
    }
  }

  // All of the preview when it fits, otherwise its end, where Download is.
  function showPreview() {
    const fits = metaSection.offsetHeight < window.innerHeight - 100;
    metaSection.scrollIntoView({ behavior: 'smooth', block: fits ? 'start' : 'end' });
  }

  // ── Events ─────────────────────────────────────────────────────────────────
  form.addEventListener('submit', (e) => {
    e.preventDefault();
    const user = nameInput.value.trim();
    if (!user) {
      say(HINT);
      nameInput.focus();
    } else if (user !== asked) {
      load(user, { focusFilter: true });
    }
  });
  nameInput.addEventListener('input', syncButtons);
  refreshBtn.addEventListener('click', () => load(shown.user, { refresh: true }));
  sortSelect.addEventListener('change', sortList);
  filterInput.addEventListener('input', applyFilter);
  filterInput.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' || e.isComposing) return;
    const found = matching();
    if (found.length === 1) openArtist(found[0]);
  });
  list.addEventListener('click', (e) => {
    const el = e.target.closest('.artist-tile');
    const artist = el && artists.find((a) => a.el === el);
    if (artist) openArtist(artist);
  });

  // Bandcamp is asked the first time the panel is opened, not on every visit.
  header.addEventListener('click', () => {
    if (!isOpen()) genresCall?.abort();
    else if (!request && nameInput.value.trim()) load(nameInput.value.trim());
  });

  nameInput.value = storageGet(USER_KEY, '');
  say(HINT);
})();
