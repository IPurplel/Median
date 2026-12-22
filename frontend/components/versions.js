/* Which YouTube upload each Spotify song came from, and choosing another one.
 * Songs that stay as they are get copied, not downloaded again. */
(() => {
  const length = (s) => (s ? `${Math.floor(s / 60)}:${String(Math.round(s % 60)).padStart(2, '0')}` : '');
  const describe = (o) => [o.title || 'The link you gave', o.channel, length(o.duration)].filter(Boolean).join(' · ');

  function songRow(m) {
    const options = m.options || [];
    const used = options.some((o) => o.url === m.url) || !m.url ? options
      : [{ url: m.url, title: m.found, channel: m.channel, duration: m.found_duration }, ...options];
    const state = !m.url ? '<span class="version-flag">Not found</span>'
      : !m.sure ? '<span class="version-flag">Check this one</span>' : '';
    return `
      <div class="version-row" data-index="${m.index}" data-url="${escHtml(m.url)}">
        <div class="version-name">${escHtml(m.title)}
          <span class="version-length">${length(m.duration)}</span> ${state}</div>
        <div class="version-pick">
          <select aria-label="Version of ${escHtml(m.title)}">
            ${m.url ? '' : '<option value="">Leave it out</option>'}
            ${used.map((o) => `<option value="${escHtml(o.url)}" ${o.url === m.url ? 'selected' : ''}>${escHtml(describe(o))}</option>`).join('')}
            <option value="paste">Paste a YouTube link…</option>
          </select>
          <a class="track-dl-btn" target="_blank" rel="noopener" title="Listen on YouTube">↗</a>
        </div>
        <input type="url" class="version-link hidden" placeholder="https://www.youtube.com/watch?v=…"
               aria-label="YouTube link for ${escHtml(m.title)}">
      </div>`;
  }

  const chosen = (row) => {
    const value = row.querySelector('select').value;
    return value === 'paste' ? row.querySelector('.version-link').value.trim() : value;
  };

  function sync(box) {
    let changed = 0;
    box.querySelectorAll('.version-row').forEach((row) => {
      const url = chosen(row);
      const link = row.querySelector('a');
      row.querySelector('.version-link').classList.toggle(
        'hidden', row.querySelector('select').value !== 'paste');
      link.classList.toggle('hidden', !/^https:\/\//.test(url));
      if (/^https:\/\//.test(url)) link.href = url; else link.removeAttribute('href');
      if (url && url !== row.dataset.url) changed++;
    });
    const btn = box.querySelector('.version-go');
    btn.disabled = !changed;
    btn.textContent = changed > 1 ? `Download with ${changed} changes` : 'Download with this change';
  }

  window.toggleVersions = async function (id) {
    const box = $(`#versions-${id}`);
    if (!box) return;
    box.classList.toggle('hidden');
    if (box.classList.contains('hidden') || box.dataset.loaded) return;
    box.innerHTML = '<div class="empty-msg">Loading…</div>';
    let matches;
    try {
      matches = await api('GET', `/api/download/${id}/matches`);
    } catch (err) {
      box.innerHTML = `<div class="empty-msg">${escHtml(err.message)}</div>`;
      return;
    }
    // The ones worth a look come first.
    matches.sort((a, b) => (a.sure - b.sure) || (a.index - b.index));
    box.innerHTML = `${matches.map(songRow).join('')}
      <button type="button" class="btn-secondary btn-sm version-go"></button>`;
    box.dataset.loaded = 'true';
    box.oninput = () => sync(box);
    box.querySelector('.version-go').onclick = () => {
      const sources = {};
      box.querySelectorAll('.version-row').forEach((row) => {
        const url = chosen(row);
        if (url && url !== row.dataset.url) sources[row.dataset.index] = url;
      });
      redoDl(id, sources);
    };
    sync(box);
  };
})();

// Runs a finished download again for the songs it lacks or that were swapped.
async function redoDl(id, sources = {}) {
  const buttons = $$(`#dl-${id} .redo, #dl-${id} .version-go`);
  buttons.forEach((b) => { b.disabled = true; });
  try {
    const next = await api('POST', `/api/download/${id}/redo`, { sources });
    pollDownload(next.download_id, next.title, next.artist);
    toast('Started. The first download stays until this one is ready.', 'info');
    $(`#versions-${id}`)?.classList.add('hidden');
  } catch (err) {
    toast(err.message, 'error', 6000);
  } finally {
    buttons.forEach((b) => { b.disabled = false; });
  }
}
window.redoDl = redoDl;
