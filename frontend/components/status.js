/* Free space on the server, and whether yt-dlp has a newer release. */

let diskFree = 0;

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
  $('#ytdlp-note').classList.toggle('hidden', !update || hidden);
  $('#ytdlp-note').dataset.version = update;
  $('#ytdlp-text').innerHTML = `yt-dlp ${escHtml(update)} is out and this server has ${escHtml(h.yt_dlp_version)}. `
    + 'Update if downloads start failing: <code>docker compose build --no-cache median &amp;&amp; docker compose up -d</code>';
  updateOutput();
}

$('#disk-clean').addEventListener('click', () => $('#btn-cleanup').click());
$('#ytdlp-dismiss').addEventListener('click', () => {
  storageSet('median_ytdlp_hidden', $('#ytdlp-note').dataset.version);
  $('#ytdlp-note').classList.add('hidden');
});

loadServerStatus();
setInterval(loadServerStatus, 60000);
