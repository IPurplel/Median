/* Free space on the server, and newer versions of yt-dlp and of Median. */

let diskFree = 0;
let updaterReady = false;

async function loadServerStatus() {
  let h;
  try { h = await api('GET', '/api/health'); } catch (_) { return; }
  $('#server-status').classList.remove('hidden');

  diskFree = h.disk_free || 0;
  $('.disk-row').classList.toggle('hidden', !h.disk_total);
  if (h.disk_total) {
    const used = 1 - h.disk_free / h.disk_total;
    $('#disk-text').textContent = `${fmtSize(h.disk_free)} free of ${fmtSize(h.disk_total)}`;
    $('#disk-fill').style.width = `${Math.round(used * 100)}%`;
  }
  $('#server-status').classList.toggle('is-low', !!h.disk_low);
  $('#disk-warning').classList.toggle('hidden', !h.disk_low);

  const update = h.yt_dlp_update || '';
  const hidden = storageGet('median_ytdlp_hidden') === update;
  // With the updater set up, its row speaks for yt-dlp too.
  $('#ytdlp-note').classList.toggle('hidden', !update || hidden || updaterReady);
  $('#ytdlp-note').dataset.version = update;
  $('#ytdlp-text').innerHTML = `yt-dlp ${escHtml(update)} is out and this server has ${escHtml(h.yt_dlp_version)}. `
    + 'Update if downloads start failing: <code>docker compose build --no-cache median &amp;&amp; docker compose up -d</code>';
  updateOutput();
  showCleanable();
}

/* The size on the button is what one press would free. */
async function showCleanable() {
  let p;
  try { p = await api('GET', '/api/cleanup/preview'); } catch (_) { return; }
  $('#disk-clean').classList.toggle('has-leftovers', p.total_bytes > 0);
  $('#disk-clean').textContent = p.total_bytes ? `Clean now · ${p.total_size}` : 'Clean now';
}

$('#ytdlp-dismiss').addEventListener('click', () => {
  storageSet('median_ytdlp_hidden', $('#ytdlp-note').dataset.version);
  $('#ytdlp-note').classList.add('hidden');
});

// ── The update button ────────────────────────────────────────────────────────

let runningBuild = '';    // the version this page came from
let updateStarted = false;
let updateTimer = 0;

async function loadUpdate() {
  clearTimeout(updateTimer);
  let u = null;
  try { u = await api('GET', '/api/update'); } catch (_) { /* restarting, or offline */ }

  if (u) {
    // The page still runs the old version's code, so it has to load again.
    if (runningBuild && u.build !== runningBuild) {
      storageSet('median_updated_to', u.build);
      location.reload();
      return;
    }
    runningBuild = u.build;
    updaterReady = u.installed;
    showUpdate(u);
    if (updateStarted && u.state !== 'working') {
      updateStarted = false;
      if (u.error) toast(u.error, 'error', 9000);
      else toast('Median is up to date', 'success');
    }
  } else if (updateStarted) {
    $('#update-text').textContent = 'Restarting. This page comes back by itself.';
  }
  const busy = updateStarted || (u && u.state === 'working');
  updateTimer = setTimeout(loadUpdate, busy ? 2000 : 60000);
}

function showUpdate(u) {
  const working = u.state === 'working';
  const fresh = u.behind > 0;
  const waiting = fresh || !!u.yt_dlp_update;
  $('#update-row').classList.toggle('hidden', !u.installed);
  if (!u.installed) return;
  $('#update-row').classList.toggle('is-new', waiting && !working);

  let text = 'Median is up to date';
  if (working) text = `Updating: ${u.step || 'starting'}…`;
  else if (fresh) text = 'A new version of Median is ready';
  else if (u.yt_dlp_update) text = `A new yt-dlp is out (${u.yt_dlp_update})`;
  $('#update-text').textContent = !working && u.error ? `${text}. ${u.error}` : text;

  $('#update-changes').classList.toggle('hidden', !fresh || !u.changes.length || working);
  $('#update-changes ul').innerHTML = u.changes.map((c) => `<li>${escHtml(c)}</li>`).join('');
  $('#update-go').classList.toggle('hidden', !waiting || working);
  $('#update-check').classList.toggle('hidden', waiting || working);
}

$('#update-go').addEventListener('click', async () => {
  const running = document.querySelectorAll('#active-downloads-list > *').length;
  if (running && !confirm('Median restarts at the end of the update. Downloads that are still running '
    + 'then go on by themselves afterwards. Update now?')) return;
  $('#update-go').disabled = true;
  try {
    await api('POST', '/api/update');
    updateStarted = true;
    await loadUpdate();
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    $('#update-go').disabled = false;
  }
});

$('#update-check').addEventListener('click', async () => {
  const btn = $('#update-check');
  btn.disabled = true;
  btn.textContent = 'Checking…';
  try {
    const before = (await api('GET', '/api/update')).checked_at;
    await api('POST', '/api/update/check');
    let u;
    for (let i = 0; i < 15; i++) {
      await new Promise((done) => setTimeout(done, 1000));
      u = await api('GET', '/api/update');
      if (u.checked_at !== before || u.error) break;
    }
    showUpdate(u);
    if (u.checked_at === before && !u.error) toast("The updater didn't answer. Try again in a minute.", 'error');
    else if (!u.error && !u.behind && !u.yt_dlp_update) toast('You have the newest version', 'success');
  } catch (err) {
    toast(err.message, 'error');
  } finally {
    btn.disabled = false;
    btn.textContent = 'Check for updates';
  }
});

if (storageGet('median_updated_to')) {
  storageSet('median_updated_to', '');
  toast('Median was updated', 'success', 6000);
}

loadUpdate().then(loadServerStatus);
setInterval(loadServerStatus, 60000);
