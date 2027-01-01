/* Your Bandcamp artists: who a Bandcamp account follows, each one press from the
 * preview, or several ticked, listed, and downloaded one after another. */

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
  const allBtn = $('#artists-all');
  const bar = $('#artists-bar');
  const formatSelect = $('#artists-format');

  const USER_KEY = 'median_bandcamp_user';
  const HINT = 'Type your Bandcamp username, or paste your profile link, to see the artists you follow there.';
  const onTouch = window.matchMedia('(pointer: coarse)');

  let artists = [];     // newest follow first, each with its tile in `el`
  let shown = null;     // { user, total, truncated } of the list on the page
  let request = 0;      // the latest one; older answers are dropped
  let asked = '';       // the name being loaded, '' when nothing is
  let opening = null;   // the artist being looked up
  const picked = new Set();   // the links of the ticked artists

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
    const el = document.createElement('div');
    el.className = 'artist-tile';
    el.innerHTML = `
      <button type="button" class="artist-open">
        <span class="artist-pic"><span aria-hidden="true">${escHtml([...a.name][0].toUpperCase())}</span></span>
        <span class="artist-name" dir="auto">${escHtml(a.name)}</span>
        <span class="artist-genre" dir="auto">${escHtml(a.genre)}</span>
      </button>
      <button type="button" class="artist-pick" role="checkbox" aria-checked="false">
        <svg viewBox="0 0 20 20" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M5 10.5l3.5 3.5L15 7"/></svg>
      </button>`;
    el.firstElementChild.title = a.location ? `${a.name}, ${a.location}` : a.name;
    el.lastElementChild.title = `Select ${a.name}`;
    el.lastElementChild.setAttribute('aria-label', `Select ${a.name}`);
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
      el.querySelector('.artist-pic').appendChild(img);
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
    // A refreshed list keeps the ticks of who is still on it.
    const listed = new Set(artists.map((a) => a.url));
    picked.forEach((url) => { if (!listed.has(url)) picked.delete(url); });
    syncPicked();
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
    picked.clear();
    syncPicked();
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
    allBtn.classList.toggle('hidden', !found.size);
    allBtn.textContent = found.size < artists.length ? `Select these ${found.size}` : 'Select all';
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
    const el = artist.el.firstElementChild;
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

  // ── Several at once ────────────────────────────────────────────────────────
  function syncPicked() {
    artists.forEach((a) => {
      const on = picked.has(a.url);
      a.el.classList.toggle('is-picked', on);
      a.el.lastElementChild.setAttribute('aria-checked', String(on));
    });
    // The first tick brings the choice made in the main form.
    if (picked.size && bar.classList.contains('hidden')) {
      const { type, format } = choiceFor('bandcamp');
      formatSelect.innerHTML = formatOptions('bandcamp');
      formatSelect.value = `${type}:${format}`;
    }
    bar.classList.toggle('hidden', !picked.size);
    list.classList.toggle('is-picking', !!picked.size);
    $('#artists-picked').textContent = `${countOf(picked.size, 'artist')} selected`;
  }

  function togglePicked(artist) {
    if (!picked.delete(artist.url)) picked.add(artist.url);
    syncPicked();
  }

  async function downloadPicked() {
    const btn = $('#artists-download');
    if (btn.disabled || !picked.size) return;
    btn.disabled = true;
    const [type, format] = formatSelect.value.split(':');
    // In the order they are listed.
    const chosen = [...list.children].map((el) => artists.find((a) => a.el === el))
      .filter((a) => picked.has(a.url));
    try {
      const run = await api('POST', '/api/bandcamp/artists', {
        artists: chosen.map((a) => ({ url: a.url, name: a.name })),
        download_type: type,
        format,
        bitrate: bitrateFor(type, format),
        cover_settings: type === 'cover_audio'
          ? { ...currentCoverSettings, output_format: format } : null,
        include_description: $('#description-toggle')?.checked || false,
      });
      toast(run.added ? 'Nothing is downloaded until you confirm the list' : 'Already on the list',
        run.added ? 'success' : 'info');
      picked.clear();
      syncPicked();
      showRun(run);
      runCard?.scrollIntoView({ behavior: 'smooth', block: 'center' });
    } catch (err) {
      toast('Could not start: ' + err.message, 'error');
    } finally {
      btn.disabled = false;
    }
  }

  // The run has one card, with the zip of every artist that is ready. The server
  // works through the list, so the card only follows.
  let runCard = null;
  let runTimer = null;
  let wasRunning = false;

  function showRun(run) {
    clearTimeout(runTimer);
    if (!runCard) {
      runCard = document.createElement('div');
      runCard.className = 'dl-item batch-banner';
      runCard.id = 'artists-run';
      runCard.innerHTML = `
        <div class="batch-title"></div>
        <div class="batch-status" aria-live="polite"></div>
        <ul class="artists-problems hidden"></ul>
        <div class="artists-review hidden"></div>
        <div class="artists-run-actions">
          <a class="dl-btn batch-dl-btn" href="/api/bandcamp/artists/file" download></a>
          <button type="button" class="dl-btn" data-act="continue">Continue</button>
          <button type="button" class="dl-btn" data-act="stop">Stop</button>
        </div>`;
      runCard.addEventListener('click', async (e) => {
        const act = e.target.closest('[data-act]')?.dataset.act;
        if (!act) return;
        try {
          const run = await api('POST', `/api/bandcamp/artists/${act}`);
          if (act === 'stop') {
            wasRunning = false;   // not the end that gets announced
            toast(run.ready.artists ? 'Stopped. What is finished can still be saved' : 'Stopped', 'info');
            showOrDrop(run);
          } else showRun(run);
        } catch (err) { toast(err.message, 'error'); }
      });
    }
    const running = run.active || run.paused || run.review;
    if (activeList.firstElementChild !== runCard) activeList.prepend(runCard);
    activeSection.classList.remove('hidden');

    const { ready, releases } = run;
    const names = run.now.length > 3
      ? `${run.now.slice(0, 3).join(', ')} and ${run.now.length - 3} more` : run.now.join(', ');
    runCard.querySelector('.batch-title').textContent = run.review
      ? `Check what ${countOf(run.review, 'artist')} will add`
      : run.checking && !run.now.length
      ? `Reading the artists’ pages, ${run.checking} left`
      : running
      ? `${run.finished} of ${countOf(run.total, 'artist')} finished`
      : `${countOf(run.total, 'artist')} finished`;
    runCard.querySelector('.batch-status').textContent = run.note
      || (names ? `Downloading ${names}: ${releases.finished} of ${countOf(releases.total, 'release')}`
        : run.review ? 'Nothing is downloaded until you press Download.'
        : run.checking ? 'You choose what to download when they are all read. This page can be closed meanwhile.'
        : (running ? 'Starting the next artist…'
          : (ready.artists ? 'Ready to save.' : 'Nothing left to save.')));
    const zip = runCard.querySelector('.batch-dl-btn');
    zip.textContent = `⬇ Download ${countOf(ready.artists, 'artist')} as one zip · ${fmtSize(ready.size)}`;
    zip.classList.toggle('hidden', !ready.artists);
    syncReview(run);
    if (wasRunning && !running) {
      browserNotify('All artists finished', `${countOf(ready.artists, 'artist')} ready to save`, 'artists-run');
    }
    wasRunning = running;
    const problems = runCard.querySelector('ul');
    problems.replaceChildren(...(run.problems || []).map((p) => {
      const li = document.createElement('li');
      li.textContent = `${p.artist}: ${p.note}`;
      return li;
    }));
    problems.classList.toggle('hidden', !run.problems?.length);
    runCard.querySelector('[data-act=continue]').classList.toggle('hidden', !run.paused);
    runCard.querySelector('[data-act=stop]').classList.toggle('hidden', !running);
    runCard.querySelector('[data-act=stop]').textContent = run.review && !run.active && !run.now.length ? 'Cancel' : 'Stop';
    // Slower while nothing downloads: the zip may be saved, or a full disk emptied.
    if (running || ready.artists) runTimer = setTimeout(followRun, run.active ? 3000 : 10000);
  }

  // ── What was found, before it is downloaded ────────────────────────────────
  let reviewed = '';      // which list is on the card, so the ticks on it stay
  let review = [];
  let reviewCall = 0;

  async function syncReview(run) {
    const box = runCard.querySelector('.artists-review');
    box.classList.toggle('hidden', !run.review);
    const key = run.review ? `${run.review}/${run.total}` : '';
    if (key === reviewed) return;
    reviewed = key;
    box.replaceChildren();
    if (!key) return;
    const mine = ++reviewCall;
    try {
      const { artists: found } = await api('GET', '/api/bandcamp/artists/review');
      if (mine !== reviewCall || reviewed !== key) return;
      review = found;
      buildReview(box);
      if (document.hidden) browserNotify('The list is ready', 'Check what will be downloaded', 'artists-run');
    } catch (_) {
      if (mine === reviewCall) reviewed = '';   // the next look asks again
    }
  }

  function buildReview(box) {
    const had = review.some((a) => a.had || a.others_had);
    box.innerHTML = `
      <div class="disco-list">${review.map((a) => `
        <div class="review-artist" data-id="${a.id}">
          <label class="disco-item">
            <input type="checkbox" class="disco-check" data-role="take" ${a.releases ? 'checked' : 'disabled'}>
            <span class="disco-name" dir="auto">${escHtml(a.name)}</span>
            <span class="disco-count"></span>
          </label>
          ${a.others.length ? `
          <details>
            <summary>${a.others_total} by other artists left out</summary>
            <label class="review-others-toggle">
              <input type="checkbox" class="disco-check" data-role="others">
              Download ${a.others.length < a.others_total ? `${a.others.length} of these` : 'these'} too
            </label>
            <ul>${a.others.map((r) => `<li><bdi>${escHtml(r.by)}</bdi>: <bdi>${escHtml(r.title)}</bdi></li>`).join('')}</ul>
          </details>` : ''}
        </div>`).join('')}
      </div>
      <label class="review-again ${had ? '' : 'hidden'}">
        <input type="checkbox" class="disco-check" data-role="again">
        <span></span>
      </label>
      <button type="button" class="link-download" data-role="confirm"></button>`;
    box.onchange = () => countReview(box);
    box.querySelector('[data-role=confirm]').addEventListener('click', () => confirmReview(box));
    countReview(box);
  }

  const reviewRows = (box) => [...box.querySelectorAll('.review-artist')].map((el, n) => {
    const others = el.querySelector('[data-role=others]');
    const take = el.querySelector('[data-role=take]');
    // A page with nothing of its own can still be taken for what others made.
    if (!review[n].releases) take.checked = !!others?.checked;
    return { a: review[n], el, take: take.checked, others: !!others?.checked };
  });

  function countReview(box) {
    const again = box.querySelector('[data-role=again]').checked;
    let releases = 0;
    let old = 0;
    reviewRows(box).forEach(({ a, el, take, others }) => {
      const all = a.releases + (others ? a.others.length : 0);
      const had = a.had + (others ? a.others_had : 0);
      if (take) { releases += again ? all : all - had; old += had; }
      el.querySelector('.disco-count').textContent = countOf(all, 'release')
        + (had ? `, ${had} downloaded before` : '');
    });
    box.querySelector('.review-again span').textContent =
      `Download again the ${countOf(old, 'release')} Median had before`;
    const btn = box.querySelector('[data-role=confirm]');
    btn.textContent = releases ? `Download ${countOf(releases, 'release')}` : 'Nothing to download';
    btn.disabled = !releases;
  }

  async function confirmReview(box) {
    const btn = box.querySelector('[data-role=confirm]');
    btn.disabled = true;
    const rows = reviewRows(box);
    try {
      showRun(await api('POST', '/api/bandcamp/artists/confirm', {
        leave_out: rows.filter((r) => !r.take).map((r) => r.a.id),
        with_others: rows.filter((r) => r.others).map((r) => r.a.id),
        again: box.querySelector('[data-role=again]').checked,
      }));
    } catch (err) {
      toast('Could not start: ' + err.message, 'error');
      btn.disabled = false;
    }
  }

  const isAlive = (run) => run.active || run.paused || run.review || run.ready.artists;

  // With nothing running and nothing to save, the card has no more use.
  function showOrDrop(run) {
    if (isAlive(run)) { showRun(run); return; }
    clearTimeout(runTimer);
    runCard?.remove();
    runCard = null;
    hideEmptyDownloads();
  }

  async function followRun() {
    if (document.hidden) { runTimer = setTimeout(followRun, 3000); return; }
    try {
      showRun(await api('GET', '/api/bandcamp/artists'));
    } catch (_) {
      runTimer = setTimeout(followRun, 5000);
    }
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
    if (found.length !== 1) return;
    if (picked.size) togglePicked(found[0]);
    else openArtist(found[0]);
  });
  list.addEventListener('click', (e) => {
    const el = e.target.closest('.artist-tile');
    const artist = el && artists.find((a) => a.el === el);
    if (!artist) return;
    // Once one is ticked, pressing anywhere on the others ticks them too.
    if (picked.size || e.target.closest('.artist-pick')) togglePicked(artist);
    else openArtist(artist);
  });
  allBtn.addEventListener('click', () => {
    matching().forEach((a) => picked.add(a.url));
    syncPicked();
  });
  $('#artists-clear').addEventListener('click', () => { picked.clear(); syncPicked(); });
  $('#artists-download').addEventListener('click', downloadPicked);

  // Bandcamp is asked the first time the panel is opened, not on every visit.
  header.addEventListener('click', () => {
    if (!isOpen()) genresCall?.abort();
    else if (!request && nameInput.value.trim()) load(nameInput.value.trim());
  });

  nameInput.value = storageGet(USER_KEY, '');
  say(HINT);

  document.addEventListener('median:cleaned', () => {
    if (runCard) api('GET', '/api/bandcamp/artists').then(showOrDrop).catch(() => {});
  });

  // Left running, or not saved yet, by an earlier visit.
  api('GET', '/api/bandcamp/artists').then((run) => {
    if (!runCard && isAlive(run)) showRun(run);
  }).catch(() => {});
})();
