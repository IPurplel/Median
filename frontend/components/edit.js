/* Correcting names before a download. The form starts from what the site says,
 * and only what was changed is sent. */

let siteMeta = null;       // the names as the site gave them
let currentEdits = null;   // what was changed, or null

const editForm = $('#edit-form');

function resetEdits() {
  siteMeta = currentMeta;
  currentEdits = null;
  toggleEditForm(false);
  $('#btn-edit').textContent = 'Edit names';
}

function toggleEditForm(open) {
  editForm.classList.toggle('hidden', !open);
  $('#btn-edit').setAttribute('aria-expanded', String(open));
}

function fillEditForm(meta) {
  const album = meta.is_playlist ? meta.album || meta.title : meta.album;
  editForm.elements.artist.value = meta.artist || '';
  editForm.elements.title.value = meta.title || '';
  editForm.elements.album.value = album || '';
  editForm.elements.year.value = meta.year || '';
  $('#edit-title-field').classList.toggle('hidden', !!meta.is_playlist);

  const list = $('#edit-tracks');
  const tracks = (meta.is_playlist && meta.tracks) || [];
  list.classList.toggle('hidden', !tracks.length);
  list.innerHTML = tracks.map((t, i) => `
    <label class="edit-track"><span>${i + 1}</span>
      <input type="text" maxlength="300" data-number="${t.index || i + 1}" value="${escHtml(t.title)}"
             aria-label="Name of song ${i + 1}"></label>`).join('');
}

$('#btn-edit').addEventListener('click', () => {
  const open = editForm.classList.contains('hidden');
  if (open) fillEditForm(currentMeta);
  toggleEditForm(open);
  if (open) editForm.elements.artist.focus();
});

editForm.addEventListener('submit', (e) => {
  e.preventDefault();
  const edits = { tracks: {} };
  const read = (input) => input.value.trim();
  const siteAlbum = siteMeta.is_playlist ? siteMeta.album || siteMeta.title : siteMeta.album;
  const site = { artist: siteMeta.artist, album: siteAlbum, year: siteMeta.year, title: siteMeta.title };
  for (const key of Object.keys(site)) {
    if (key === 'title' && siteMeta.is_playlist) continue;
    const value = read(editForm.elements[key]);
    if (value && value !== String(site[key] || '')) edits[key] = value;
  }
  const names = new Map((siteMeta.tracks || []).map((t, i) => [t.index || i + 1, t.title]));
  $$('#edit-tracks input').forEach((input) => {
    const number = Number(input.dataset.number);
    const value = read(input);
    if (value && value !== names.get(number)) edits.tracks[number] = value;
  });
  const changed = Object.keys(edits).length > 1 || Object.keys(edits.tracks).length > 0;
  showEdits(changed ? edits : null);
  toggleEditForm(false);
  $('#btn-edit').focus();
});

$('#edit-reset').addEventListener('click', () => {
  showEdits(null);
  toggleEditForm(false);
});

// The preview shows the names the files will get. Ticked songs stay ticked.
function showEdits(edits) {
  currentEdits = edits;
  const meta = { ...siteMeta };
  if (edits) {
    if (edits.artist) meta.artist = edits.artist;
    if (edits.year) meta.year = edits.year;
    if (edits.album) {
      meta.album = edits.album;
      if (meta.is_playlist) meta.title = edits.album;
    }
    if (edits.title) meta.title = edits.title;
    if (meta.tracks) {
      meta.tracks = meta.tracks.map((t, i) =>
        ({ ...t, title: edits.tracks[t.index || i + 1] || t.title }));
    }
  }
  currentMeta = meta;
  showNames(meta);
  $$('#tracks-list .track-name').forEach((el, i) => { el.textContent = meta.tracks[i].title; });
  $('#btn-edit').textContent = edits ? 'Edit names (changed)' : 'Edit names';
  updateOutput();
}
