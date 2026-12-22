/* Listening to a finished download without saving it first.
 *
 * One bar at the bottom of the page, using the browser's own controls. An album
 * kept as separate songs plays through, one after the other. */
(() => {
  const bar = $('#player');
  const media = $('#player-media');
  let songs = [];    // [{ url, name }]
  let at = 0;
  let loading = 0;   // the newest request wins

  function load(i) {
    at = i;
    const song = songs[i];
    $('#player-title').textContent = song.name;
    $('#player-count').textContent = songs.length > 1 ? `${i + 1} of ${songs.length}` : '';
    $('#player-prev').classList.toggle('hidden', songs.length < 2);
    $('#player-next').classList.toggle('hidden', songs.length < 2);
    $('#player-prev').disabled = i === 0;
    $('#player-next').disabled = i === songs.length - 1;
    $('#player-error').classList.add('hidden');
    media.src = song.url;
    media.play().catch(() => { /* the error event says why, or it was paused */ });
  }

  window.playDownload = async function (id, name, startAt = 0) {
    const mine = ++loading;
    const base = `/api/download/${id}/play`;
    let list = [{ url: base, name }];
    try {
      const status = await api('GET', `/api/download/${id}/status`);
      if (status.is_playlist && !status.is_concatenated) {
        const tracks = await api('GET', `/api/download/${id}/tracks`);
        list = tracks.map((t) => ({ url: `${base}?track=${encodeURIComponent(t.name)}`, name: t.stem }));
      }
      if (!list.length) throw new Error('There is nothing to play here');
    } catch (err) {
      toast(err.message, 'error');
      return;
    }
    if (mine !== loading) return;
    songs = list;
    bar.classList.remove('hidden');
    document.body.classList.add('has-player');
    load(Math.min(startAt, songs.length - 1));
  };

  // A picture gets room of its own; sound alone stays a thin bar.
  media.addEventListener('loadedmetadata', () => {
    bar.classList.toggle('has-picture', media.videoWidth > 0);
  });
  media.addEventListener('ended', () => { if (at < songs.length - 1) load(at + 1); });
  media.addEventListener('error', () => {
    if (!media.getAttribute('src')) return;   // closed
    const note = $('#player-error');
    note.textContent = media.error?.code === MediaError.MEDIA_ERR_SRC_NOT_SUPPORTED
      ? 'This browser can’t play this kind of file, or it was removed from the server. If it is still there, download it and open it in a player such as VLC.'
      : 'Playback stopped. Check the connection to the server and try again.';
    note.classList.remove('hidden');
    bar.classList.remove('has-picture');
  });

  $('#player-prev').addEventListener('click', () => load(at - 1));
  $('#player-next').addEventListener('click', () => load(at + 1));
  $('#player-close').addEventListener('click', () => {
    loading++;
    media.pause();
    media.removeAttribute('src');
    media.load();
    bar.classList.add('hidden');
    document.body.classList.remove('has-player');
  });
})();
