/* What a choice will produce, worked out before downloading.
 *
 * Shared by the main form and the several-links rows. Nothing here touches the
 * page. Sizes and codecs come from the server's own format selection
 * (meta.outputs) when it sent one, and from length × bitrate otherwise. */

const CODEC_NAMES = {
  avc1: 'H.264', h264: 'H.264', hev1: 'H.265', hvc1: 'H.265', hevc: 'H.265',
  vp09: 'VP9', vp9: 'VP9', vp8: 'VP8', av01: 'AV1', av1: 'AV1',
  mp4a: 'AAC', aac: 'AAC', opus: 'Opus', mp3: 'MP3', vorbis: 'Vorbis',
  flac: 'FLAC', alac: 'ALAC',
};
const codecName = (c) => CODEC_NAMES[(c || '').toLowerCase()] || (c || '').toUpperCase();

const VIDEO_FORMATS = ['mp4', 'mkv', 'webm'];
const AUDIO_FORMATS = ['mp3', 'flac', 'aac'];

// Which kinds of download make sense for a site. SoundCloud and Bandcamp have
// no video of their own, so their videos are made from the cover.
function allowedTypes(platform) {
  if (platform === 'youtube') return ['audio', 'video'];
  if (platform === 'soundcloud' || platform === 'bandcamp') return ['audio', 'cover_audio'];
  return ['audio', 'video', 'cover_audio'];
}

const KINDS = [
  ['audio', 'Audio', AUDIO_FORMATS],
  ['video', 'Video', VIDEO_FORMATS],
  ['cover_audio', 'Cover + Audio', VIDEO_FORMATS],
];

// The choices of a format list, limited to what the site can give. A value is
// "type:format".
function formatOptions(platform) {
  const allowed = allowedTypes(platform);
  return KINDS.filter(([type]) => allowed.includes(type)).map(([type, label, formats]) => `
    <optgroup label="${label}">
      ${formats.map((f) => `<option value="${type}:${f}">${formatLabel(f)}</option>`).join('')}
    </optgroup>`).join('');
}

// Someone who chose a video still gets a video on a site that lacks that exact
// kind. It never turns into audio.
function typeForPlatform(type, platform) {
  const allowed = allowedTypes(platform);
  if (allowed.includes(type)) return type;
  return type === 'video' ? 'cover_audio' : 'video';
}

// Audio that fits each container as it is, without converting.
const COVER_COPIES = {
  mp4: ['mp4a', 'aac'],
  webm: ['opus', 'vorbis'],
  mkv: ['mp4a', 'aac', 'mp3', 'opus', 'vorbis', 'flac'],
};

// Resolutions to offer for a real video. A single video lists only what it
// has; a playlist can't be known up front, so there the choice is a ceiling.
const RESOLUTIONS = ['4320', '2160', '1440', '1080', '720', '480', '360'];
const resolutionName = (q) => ({ 4320: '8K', 2160: '4K' }[q] || `${q}p`);

function availableResolutions(meta) {
  if (!meta) return [];
  const known = RESOLUTIONS.filter((q) =>
    VIDEO_FORMATS.some((f) => meta.outputs?.[`video:${f}:${q}`]));
  return known.length ? known : RESOLUTIONS.slice(1, 6);
}

// The remembered resolution, or the nearest one below it that exists.
function resolutionFor(meta, wanted) {
  const list = availableResolutions(meta);
  return list.find((q) => Number(q) <= Number(wanted)) || list[list.length - 1] || wanted;
}

const cleanName = (s) => String(s || '').replace(/[<>:"/\\|?*\x00-\x1f]/g, '').trim();

// { ext, picture, sound, size } — any of them '' or 0 when it isn't known yet.
function describeOutput(meta, choice, { seconds, frame } = {}) {
  const { type, format, bitrate, quality } = choice;
  const key = { audio: 'audio:mp3', video: `video:${format}:${quality}` }[type] || `${type}:${format}`;
  const source = meta.outputs?.[key] || {};
  const length = seconds ?? (meta.duration || meta.total_duration || 0);
  const kbps = Number(bitrate) || 0;
  const atRate = (rate) => Math.round((length * rate * 1000) / 8);
  const sourceSound = source.acodec
    ? codecName(source.acodec) + (source.abr ? ` ${source.abr} kbps` : '') : '';
  const kept = (text) => (text ? `${text}, untouched` : 'As the site serves it, untouched');

  if (type === 'video') {
    const picture = source.height
      ? [`${source.width}×${source.height}`, codecName(source.vcodec),
        source.fps > 30 ? `${Math.round(source.fps)} fps` : ''].filter(Boolean).join(' · ')
      : `Up to ${resolutionName(quality)}`;
    return { ext: format, picture, sound: sourceSound || 'Best the site has', size: source.size || 0 };
  }

  if (type === 'cover_audio') {
    const fits = (COVER_COPIES[format] || []).includes((source.acodec || '').toLowerCase());
    const copied = fits && (!kbps || (source.abr || 0) <= kbps * 1.1);
    const codec = format === 'webm' ? 'Opus' : 'AAC';
    let sound = kbps ? `${codec} ${kbps} kbps` : `${codec}, best quality`;
    if (copied) sound = kept(sourceSound);
    else if (sourceSound) sound += `, from ${sourceSound}`;
    return {
      ext: format,
      picture: frame ? `${frame.replace('x', '×')} · cover art` : 'Cover art',
      sound,
      size: copied && source.size ? source.size : (kbps ? atRate(kbps) : source.size || 0),
    };
  }

  // Audio
  if (bitrate === 'original' && format !== 'flac') {
    const ext = { opus: 'opus', mp4a: 'm4a', aac: 'm4a', mp3: 'mp3', vorbis: 'ogg', flac: 'flac' };
    return {
      ext: ext[(source.acodec || '').toLowerCase()] || '',
      picture: '', sound: kept(sourceSound), size: source.size || 0,
    };
  }
  const from = sourceSound ? `, from ${sourceSound}` : '';
  if (format === 'flac') return { ext: 'flac', picture: '', sound: sourceSound ? `FLAC${from}` : 'FLAC, lossless', size: 0 };
  // Already the right kind and no bigger than asked for: it is copied, since
  // turning 128 kbps into 320 adds size and takes quality away.
  const same = { mp3: ['mp3'], aac: ['mp4a', 'aac'] }[format] || [];
  if (same.includes((source.acodec || '').toLowerCase()) && source.abr && source.abr <= kbps * 1.1) {
    return {
      ext: format === 'aac' ? 'm4a' : format, picture: '',
      sound: `${sourceSound}, untouched. The site has nothing higher`, size: source.size || atRate(source.abr),
    };
  }
  return {
    ext: format === 'aac' ? 'm4a' : format,
    picture: '',
    sound: `${format.toUpperCase()} ${kbps} kbps${from}`,
    size: atRate(kbps),
  };
}

// The same facts for a finished file, from what the server measured.
function describeFinished(info, size) {
  if (!info) return '';
  return [
    (info.container || '').toUpperCase(),
    info.height ? `${info.width}×${info.height}` : '',
    codecName(info.vcodec),
    info.acodec ? codecName(info.acodec) + (info.abr ? ` ${info.abr} kbps` : '') : '',
    size ? fmtSize(size) : '',
  ].filter(Boolean).filter((v, i, all) => all.indexOf(v) === i).join(' · ');
}
