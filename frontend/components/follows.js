/* Followed artists: the button on the preview, and the panel with new albums. */

let follows = [];
const announcedAlbums = new Set();   // already said on this page

const followPage = (url) => {
  try {
    const host = new URL(url.includes('://') ? url : `https://${url}`).hostname.toLowerCase();
    return host.endsWith('.bandcamp.com') ? `https://${host}/music` : '';
  } catch (_) { return ''; }
};
const followOf = (url) => follows.find((f) => f.page_url === followPage(url));

function syncFollowButton() {
  const btn = $('#btn-follow');
  const url = urlInput.value.trim();
  btn.classList.toggle('hidden', !followPage(url));
  btn.textContent = followOf(url) ? 'Following' : 'Follow this artist';
}

$('#btn-follow').addEventListener('click', async () => {
  const btn = $('#btn-follow');
  const url = urlInput.value.trim();
  if (followOf(url)) {
    const header = $('[data-panel=follows]');
    if (!header.classList.contains('open')) header.click();
    $('#follows-panel').scrollIntoView({ behavior: 'smooth', block: 'center' });
    return;
  }
  btn.disabled = true;
  btn.textContent = 'Following…';
  try {
    const f = await api('POST', '/api/follows', { url });
    follows.push(f);
    renderFollows();
    toast(`Following ${f.artist}. New albums will show under Followed artists.`, 'success', 5000);
  } catch (err) {
    toast('Could not follow: ' + err.message, 'error', 6000);
  } finally {
    btn.disabled = false;
    syncFollowButton();
  }
});

async function loadFollows() {
  try {
    follows = (await api('GET', '/api/follows')).follows;
  } catch (_) { return; }
  renderFollows();
  syncFollowButton();
  // Said once per browser, not on every visit until it is dismissed.
  let told = [];
  try { told = JSON.parse(storageGet('median_told_albums', '[]')) || []; } catch (_) { /* none */ }
  told.forEach((url) => announcedAlbums.add(url));
  const fresh = follows.flatMap((f) => f.new.map((a) => ({ ...a, artist: f.artist })));
  for (const a of fresh.filter((x) => !announcedAlbums.has(x.url))) {
    const text = a.download_id ? 'New album, downloading' : 'New album';
    toast(`${text}: ${a.artist} — ${a.title}`, 'info', 7000);
    browserNotify(text, `${a.artist} — ${a.title}`, a.url);
    announcedAlbums.add(a.url);
    if (a.download_id) pollDownload(a.download_id, a.title, a.artist);
  }
  storageSet('median_told_albums', JSON.stringify(fresh.map((a) => a.url)));
}

function renderFollows() {
  const count = follows.reduce((n, f) => n + f.new.length, 0);
  const badge = $('#follows-badge');
  badge.textContent = count;
  badge.classList.toggle('hidden', !count);
  badge.title = count === 1 ? '1 new album' : `${count} new albums`;

  const list = $('#follows-list');
  if (!follows.length) {
    list.innerHTML = '<p class="follow-empty">Open a Bandcamp album and press “Follow this artist”. New albums will show up here.</p>';
    return;
  }
  list.innerHTML = follows.map((f) => {
    const kind = f.download_type === 'audio' ? 'audio' : 'cover video';
    const checked = f.checked_at ? `Checked ${fmtDate(`${f.checked_at.replace(' ', 'T')}Z`)}` : '';
    return `
    <div class="follow" data-id="${f.id}">
      <div class="follow-head">
        <a href="${escHtml(f.page_url)}" target="_blank" rel="noopener" class="follow-name">${escHtml(f.artist)}</a>
        <span class="follow-info">${escHtml(f.error || checked)}</span>
        <button type="button" class="link-btn" data-act="check">Check now</button>
        <button type="button" class="link-btn" data-act="remove">Unfollow</button>
      </div>
      <label class="follow-auto">
        <input type="checkbox" data-act="auto" ${f.auto_download ? 'checked' : ''}>
        Download new albums${f.auto_download && f.format ? ` as ${escHtml(formatLabel(f.format))} ${kind}` : ''}
      </label>
      ${f.new.map((a) => `
        <div class="follow-album" data-url="${escHtml(a.url)}">
          <span class="follow-new">New</span>
          <span class="follow-title">${escHtml(a.title)}</span>
          <button type="button" class="dl-btn" data-act="open">${a.download_id ? 'Open again' : 'Open album'}</button>
          <button type="button" class="link-btn" data-act="dismiss">Dismiss</button>
        </div>`).join('')}
    </div>`;
  }).join('');
}

function updateFollow(changed) {
  follows = follows.map((f) => (f.id === changed.id ? changed : f));
  renderFollows();
}

// What automatic downloads of this artist will be made with: the form as it is.
function followOptions(url) {
  const { type, format } = choiceFor('bandcamp');
  return {
    url, download_type: type, format, bitrate: bitrateFor(type, format), quality: prefs.quality,
    cover_settings: type === 'cover_audio' ? currentCoverSettings : null,
    include_description: $('#description-toggle')?.checked || false,
  };
}

$('#follows-list').addEventListener('click', async (e) => {
  const act = e.target.dataset.act;
  if (!act) return;
  const id = e.target.closest('.follow').dataset.id;
  const f = follows.find((x) => x.id === id);
  const album = e.target.closest('.follow-album')?.dataset.url;
  const path = `/api/follows/${id}`;
  if (act === 'remove' && !confirm(`Stop following ${f.artist}?`)) return;
  e.target.disabled = true;
  try {
    if (act === 'check') {
      e.target.textContent = 'Checking…';
      const before = f.new.length;
      await api('POST', `${path}/check`);
      await loadFollows();
      const now = follows.find((x) => x.id === id);
      if (now?.error) toast(now.error, 'error', 6000);
      else if (now && now.new.length === before) toast(`Nothing new by ${now.artist}`, 'info');
    } else if (act === 'auto') {
      const on = e.target.checked;
      updateFollow(await api('POST', `${path}/auto`, {
        auto_download: on, options: on ? followOptions(f.page_url) : null,
      }));
    } else if (act === 'remove') {
      await api('DELETE', path);
      follows = follows.filter((x) => x.id !== id);
      renderFollows();
      syncFollowButton();
    } else {
      updateFollow(await api('POST', `${path}/dismiss`, { url: album }));
      if (act === 'open') {
        urlInput.value = album;
        urlInput.dispatchEvent(new Event('input'));
        window.scrollTo({ top: 0, behavior: 'smooth' });
        validateURL();
      }
    }
  } catch (err) {
    toast(err.message, 'error');
    renderFollows();
  }
});

loadFollows();
setInterval(loadFollows, 5 * 60000);
