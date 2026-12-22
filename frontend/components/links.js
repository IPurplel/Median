/* Several links: one row per link, each checked and downloaded on its own. */

(function () {
  const list = document.getElementById('links-list');
  const addBtn = document.getElementById('links-add');
  if (!list || !addBtn) return;

  const rows = new Map();          // row id → { el, url, meta, choice, downloadId }
  const byDownload = new Map();    // download id → row id
  let nextId = 1;

  const KINDS = [
    ['audio', 'Audio', AUDIO_FORMATS],
    ['video', 'Video', VIDEO_FORMATS],
    ['cover_audio', 'Cover + Audio', VIDEO_FORMATS],
  ];

  const part = (row, name) => row.el.querySelector(`[data-part="${name}"]`);

  function renumber() {
    [...list.children].forEach((el, i) => {
      el.querySelector('[data-part="num"]').textContent = i + 1;
      el.querySelector('input').setAttribute('aria-label', `Link ${i + 1}`);
    });
  }

  function addRow(url = '') {
    const id = nextId++;
    const el = document.createElement('div');
    el.className = 'link-row';
    el.innerHTML = `
      <span class="link-num" data-part="num"></span>
      <div class="link-art" data-part="art"></div>
      <div class="link-main">
        <input type="text" class="url-input link-input" placeholder="Paste a link…"
               autocomplete="off" spellcheck="false">
        <div class="link-title hidden" data-part="title"></div>
        <div class="link-note" data-part="note" aria-live="polite"></div>
        <div class="link-note link-before hidden" data-part="before"></div>
      </div>
      <div class="link-actions">
        <select class="bitrate-select hidden" data-part="format" aria-label="Format"></select>
        <button type="button" class="dl-btn hidden" data-part="pick">Pick songs</button>
        <button type="button" class="link-download" data-part="download" disabled>Download</button>
        <button type="button" class="btn-icon" data-part="remove" title="Remove this link"
                aria-label="Remove this link">✕</button>
      </div>`;
    list.appendChild(el);
    const row = { el, url: '', meta: null, choice: null, downloadId: null };
    rows.set(id, row);

    const input = el.querySelector('input');
    const check = debounce(() => validateRow(row), 500);
    input.addEventListener('input', check);
    input.addEventListener('keydown', (e) => { if (e.key === 'Enter') validateRow(row); });
    input.addEventListener('paste', (e) => {
      // A pasted list fills one row per link.
      const urls = (e.clipboardData?.getData('text') || '').split(/\s+/)
        .filter((u) => /^(https?:\/\/|spotify:)/i.test(u));
      if (urls.length < 2) return;
      e.preventDefault();
      input.value = urls[0];
      validateRow(row);
      urls.slice(1).forEach((u) => {
        const empty = [...rows.values()].find((r) => !r.el.querySelector('input').value.trim());
        if (empty) {
          empty.el.querySelector('input').value = u;
          validateRow(empty);
        } else addRow(u);
      });
    });
    part(row, 'format').addEventListener('change', (e) => {
      const [type, format] = e.target.value.split(':');
      row.choice = { type, format };
      describeRow(row);
      resetDownload(row);
    });
    part(row, 'download').addEventListener('click', () => {
      if (row.done) downloadFile(row.downloadId);
      else startRow(row);
    });
    part(row, 'pick').addEventListener('click', () => {
      urlInput.value = row.url;
      urlInput.dispatchEvent(new Event('input'));
      validateURL();
      urlInput.scrollIntoView({ behavior: 'smooth', block: 'center' });
    });
    part(row, 'remove').addEventListener('click', () => {
      if (row.downloadId) byDownload.delete(row.downloadId);
      rows.delete(id);
      el.remove();
      if (!rows.size) addRow();
      renumber();
    });

    renumber();
    if (url) { input.value = url; validateRow(row); }
    return row;
  }

  function note(row, text, isError = false) {
    const el = part(row, 'note');
    el.textContent = text;
    el.classList.toggle('is-error', isError);
  }

  function resetDownload(row) {
    if (row.downloadId) byDownload.delete(row.downloadId);
    row.downloadId = null;
    row.done = false;
    const btn = part(row, 'download');
    btn.textContent = row.meta?.is_playlist ? 'Download album' : 'Download';
    btn.disabled = !row.meta;
  }

  async function validateRow(row) {
    const url = row.el.querySelector('input').value.trim();
    if (url === row.url) return;
    row.url = url;
    row.meta = null;
    row.choice = null;
    resetDownload(row);
    part(row, 'art').style.backgroundImage = '';
    ['title', 'format', 'pick', 'before'].forEach((p) => part(row, p).classList.add('hidden'));
    note(row, url ? 'Checking the link…' : '');
    if (!url) return;

    let meta;
    try {
      meta = await api('POST', '/api/validate', { url });
    } catch (err) {
      if (row.url === url) {
        note(row, err.message, true);
        row.url = '';   // so the same link can be tried again
      }
      return;
    }
    if (row.url !== url) return;   // the link was changed while this was checked

    row.meta = meta;
    if (meta.use_url) row.url = meta.use_url;
    const title = part(row, 'title');
    const artist = meta.artist && meta.artist !== 'Unknown' ? `${meta.artist} — ` : '';
    title.textContent = `${artist}${meta.title || url}`;
    title.title = title.textContent;
    title.classList.remove('hidden');
    if (meta.thumbnail) {
      part(row, 'art').style.backgroundImage =
        `url("/api/thumbnail?url=${encodeURIComponent(meta.thumbnail)}")`;
    }

    // Starts on the remembered choice, limited to what this site can give.
    row.choice = choiceFor(meta.platform);
    const allowed = allowedTypes(meta.platform);
    const select = part(row, 'format');
    select.innerHTML = KINDS.filter(([type]) => allowed.includes(type)).map(([type, label, fmts]) => `
      <optgroup label="${label}">
        ${fmts.map((f) => `<option value="${type}:${f}">${formatLabel(f)}</option>`).join('')}
      </optgroup>`).join('');
    select.value = `${row.choice.type}:${row.choice.format}`;
    select.classList.remove('hidden');
    part(row, 'pick').classList.toggle('hidden', !meta.is_playlist);
    describeRow(row);
    resetDownload(row);
    if (meta.downloaded_before) {
      const warn = part(row, 'before');
      warn.textContent = beforeText(meta.downloaded_before);
      warn.classList.remove('hidden');
    }

    // The last row is always free for the next link.
    if (list.lastElementChild === row.el) addRow();
  }

  function rowChoice(row) {
    const { type, format } = row.choice;
    return { type, format, bitrate: bitrateFor(type, format), quality: resolutionFor(row.meta, prefs.quality) };
  }

  function describeRow(row) {
    const meta = row.meta;
    const out = describeOutput(meta, rowChoice(row));
    const length = meta.is_playlist
      ? `${meta.track_count || 0} tracks` : (meta.duration_display || '');
    note(row, [length, out.picture, out.sound, out.size ? `about ${fmtSize(out.size)}` : '']
      .filter(Boolean).join(' · '));
  }

  async function startRow(row) {
    const btn = part(row, 'download');
    if (!row.meta || btn.disabled) return;
    btn.disabled = true;
    btn.textContent = 'Starting…';
    const choice = rowChoice(row);
    try {
      const result = await api('POST', '/api/download', {
        url: row.url,
        download_type: choice.type,
        format: choice.format,
        bitrate: choice.bitrate,
        quality: choice.quality,
        cover_settings: choice.type === 'cover_audio'
          ? { ...currentCoverSettings, output_format: choice.format } : null,
        include_description: $('#description-toggle')?.checked || false,
        skip_segments: skipFor(row.meta),
      });
      row.downloadId = result.download_id;
      byDownload.set(result.download_id, row);
      btn.textContent = 'Waiting…';
      pollDownload(result.download_id, result.title, result.artist);
    } catch (err) {
      note(row, err.message, true);
      resetDownload(row);
    }
  }

  // Called for every status update, so the row follows its own download.
  window.updateLinkRow = function (downloadId, s) {
    const row = byDownload.get(downloadId);
    if (!row) return;
    const btn = part(row, 'download');
    if (s.status === 'completed') {
      row.done = true;
      btn.disabled = false;
      btn.textContent = 'Save file';
      note(row, describeFinished(s.media_info, s.file_size) || 'Ready');
    } else if (s.status === 'downloading') {
      btn.textContent = s.progress ? `${Math.round(s.progress)}%` : 'Starting…';
    } else if (s.status === 'error' || s.status === 'cancelled') {
      resetDownload(row);
      row.failedId = downloadId;
      note(row, s.status === 'error' ? (s.error_message || 'Download failed') : 'Cancelled',
        s.status === 'error');
      btn.textContent = 'Try again';
    }
  };

  // A failed download was started again from its card.
  window.moveLinkRow = function (oldId, newId) {
    const row = byDownload.get(oldId) || [...rows.values()].find((r) => r.failedId === oldId);
    if (!row) return;
    byDownload.delete(oldId);
    row.downloadId = newId;
    byDownload.set(newId, row);
    part(row, 'download').disabled = true;
    part(row, 'download').textContent = 'Waiting…';
    describeRow(row);
  };

  addBtn.addEventListener('click', () => addRow().el.querySelector('input').focus());
  addRow();
  addRow();
})();
