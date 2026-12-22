import os
import re
import hashlib
import asyncio
from pathlib import Path
from typing import Optional, Tuple
from PIL import Image, ImageFilter
from backend.config import settings
from backend.logger import app_logger

Image.MAX_IMAGE_PIXELS = 50_000_000

RESOLUTION_MAP = {
    'low': (854, 480),
    'medium': (1280, 720),
    'high': (1920, 1080),
}

RATIO_MAP = {
    '1:1': (1, 1),
    '16:9': (16, 9),
    '9:16': (9, 16),
    '4:3': (4, 3),
}

COVER_CACHE_DIR = Path(settings.UPLOAD_FOLDER) / ".cover_cache"

# Bandcamp art: https://f4.bcbits.com/img/a{ID}_{size}.jpg
# Size codes downscale the source; _0 is the artist's full original upload.
_BCBITS_ART_RE = re.compile(r"(https?://f4\.bcbits\.com/img/a\d+)_\d+(\.\w+)$")

# Spotify album art: https://{host}/image/ab67616d{size}{ID}
# The size is encoded in the id itself — 00004851 is 64px, 00001e02 is 300px
# (the largest the embed player ever links) and 0000b273 is 640px. Swapping the
# code in yields the big one; the small variants are useless as embedded cover
# art. Every image host mirrors the same paths, so they are normalized onto
# i.scdn.co, which keeps the proxy's allow-list to a single entry.
_SPOTIFY_ART_RE = re.compile(
    r"https?://[\w.-]*(?:scdn\.co|spotifycdn\.com)/image/ab67616d[0-9a-f]{8}(\w+)$",
    re.IGNORECASE,
)


def upgrade_thumbnail_url(url: str) -> str:
    if not url:
        return url
    m = _BCBITS_ART_RE.match(url)
    if m:
        return f"{m.group(1)}_0{m.group(2)}"
    m = _SPOTIFY_ART_RE.match(url)
    if m:
        return f"https://i.scdn.co/image/ab67616d0000b273{m.group(1)}"
    return url


_YTIMG_RE = re.compile(
    r'^https?://i\d*\.ytimg\.com/(?:vi|vi_webp)/([\w-]{6,})/[^/?#]+$'
)


def thumbnail_candidates(url: str) -> list:
    """`url` plus smaller fallbacks to try if it 404s.

    yt-dlp reports YouTube's `maxresdefault` as the best thumbnail without
    checking it exists, and older or low-resolution videos don't have one —
    the preview showed a broken image and cover art fell back to nothing.
    `hqdefault.jpg` exists for every video.
    """
    url = upgrade_thumbnail_url(url)
    if not url:
        return []
    m = _YTIMG_RE.match(url)
    if not m:
        return [url]
    base = f"https://i.ytimg.com/vi/{m.group(1)}"
    out = [url]
    for name in ('maxresdefault.jpg', 'sddefault.jpg', 'hqdefault.jpg'):
        candidate = f"{base}/{name}"
        if candidate not in out:
            out.append(candidate)
    return out


def parse_ratio(ratio_str: str) -> Tuple[int, int]:
    if ':' in ratio_str:
        parts = ratio_str.split(':')
        if len(parts) == 2:
            try:
                return int(parts[0]), int(parts[1])
            except ValueError:
                pass
    return 1, 1


def get_target_dimensions(ratio: str, resolution: str) -> Tuple[int, int]:
    if resolution == 'original':
        return None, None
    # Original ratio resolves to the source image's actual size — the caller
    # has to read the processed file's dimensions to show a real W×H.
    if ratio == 'original':
        return None, None

    r_w, r_h = parse_ratio(ratio)
    base = RESOLUTION_MAP.get(resolution, (1280, 720))

    w = base[0]
    h = int(w * r_h / r_w)

    if h > base[1]:
        h = base[1]
        w = int(h * r_w / r_h)

    w = w if w % 2 == 0 else w - 1
    h = h if h % 2 == 0 else h - 1

    return w, h


def get_cache_key(image_path: str, ratio: str, resolution: str) -> str:
    try:
        h = hashlib.md5()
        # Bump when rendering changes, so covers cached by an older version
        # aren't served for it.
        h.update(b'v2')
        h.update(str(settings.BLURRY_PADDING_ENABLED).encode())
        h.update(ratio.encode())
        h.update(resolution.encode())
        with open(image_path, 'rb') as f:
            h.update(f.read(65536))
        return h.hexdigest()
    except Exception:
        key = f"{image_path}|{ratio}|{resolution}"
        return hashlib.md5(key.encode()).hexdigest()


def _prune_cover_cache():
    """Remove oldest cached covers when total size exceeds COVER_CACHE_MAX_MB."""
    try:
        max_bytes = settings.COVER_CACHE_MAX_MB * 1024 * 1024
        files = [p for p in COVER_CACHE_DIR.glob('*.jpg') if p.is_file()]
        if not files:
            return
        total = sum(p.stat().st_size for p in files)
        if total <= max_bytes:
            return
        files.sort(key=lambda p: p.stat().st_mtime)
        while total > max_bytes and files:
            oldest = files.pop(0)
            size = oldest.stat().st_size
            oldest.unlink(missing_ok=True)
            total -= size
            app_logger.debug(f"Cover cache pruned: {oldest.name}")
    except Exception as e:
        app_logger.warning(f"Cover cache prune error: {e}")


async def process_cover_image(
    image_path: str,
    ratio: str = "1:1",
    resolution: str = "medium",
    use_cache: bool = True
) -> Optional[str]:
    # Validate ratio/resolution against known values so unknown keys don't crash
    if ratio not in RATIO_MAP and ratio != 'original':
        app_logger.warning(f"Unknown cover ratio {ratio!r}, falling back to 1:1")
        ratio = '1:1'
    if resolution not in RESOLUTION_MAP and resolution != 'original':
        app_logger.warning(f"Unknown cover resolution {resolution!r}, falling back to medium")
        resolution = 'medium'

    COVER_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    # No-op fast path: original ratio AND original resolution means
    # "use the source as-is", so nothing to render. A fixed ratio with
    # resolution='original' still needs processing — the ratio crop/pad
    # is applied at the source's native size in _process_image_sync.
    if resolution == 'original' and ratio == 'original':
        return image_path

    cache_key = get_cache_key(image_path, ratio, resolution)
    cache_path = COVER_CACHE_DIR / f"{cache_key}.jpg"

    if use_cache and cache_path.exists():
        app_logger.debug(f"Cover cache hit: {cache_key}")
        return str(cache_path)

    try:
        loop = asyncio.get_running_loop()
        result = await loop.run_in_executor(
            None,
            _process_image_sync,
            image_path, ratio, resolution, str(cache_path)
        )
        # Prune old entries after adding a new one
        await loop.run_in_executor(None, _prune_cover_cache)
        return result
    except Exception as e:
        app_logger.error(f"Image processing error: {e}")
        return image_path


# Padded canvases stop here: beyond it, H.264 needs a level that phones and
# TVs refuse to decode.
_MAX_LONG_SIDE, _MAX_SHORT_SIDE = 3840, 2160


def _enclosing_canvas(w: int, h: int, r_w: int, r_h: int) -> Tuple[int, int]:
    """Smallest r_w:r_h canvas the whole image fits in at its own size."""
    if w * r_h >= h * r_w:
        cw, ch = w, w * r_h / r_w
    else:
        cw, ch = h * r_w / r_h, h
    scale = min(1.0, _MAX_LONG_SIDE / max(cw, ch), _MAX_SHORT_SIDE / min(cw, ch))
    cw, ch = round(cw * scale), round(ch * scale)
    return max(2, cw - cw % 2), max(2, ch - ch % 2)


def _save_render(img, output_path: str):
    # 4:4:4: these are encoded to video next, which halves colour detail
    # itself. Doing it twice is what smears red text and thin outlines.
    img.save(output_path, 'JPEG', quality=95, subsampling=0)


def _process_image_sync(
    image_path: str,
    ratio: str,
    resolution: str,
    output_path: str
) -> str:
    with Image.open(image_path) as img:
        if img.width * img.height > 25_000_000:
            img.thumbnail((4096, 4096), Image.LANCZOS)

        orig_w, orig_h = img.size
        img = img.convert('RGB')

        if ratio == 'original':
            # Source aspect is preserved. Pick output dims so the chosen
            # resolution is always honored:
            #  - source larger than the box on any axis -> downscale to fit
            #    (no padding; output may be smaller than the box).
            #  - source smaller-or-equal on both axes -> upscale to fit and
            #    fill any aspect gap with blurry padding, so output matches
            #    the requested resolution exactly. Same blurry-pixel
            #    behavior as the fixed-ratio paths.
            base_w, base_h = RESOLUTION_MAP.get(resolution, (1280, 720))
            base_w = max(2, base_w - (base_w % 2))
            base_h = max(2, base_h - (base_h % 2))
            fit_scale = min(base_w / orig_w, base_h / orig_h)
            if fit_scale < 1.0:
                new_w = max(2, int(orig_w * fit_scale))
                new_h = max(2, int(orig_h * fit_scale))
                new_w -= new_w % 2
                new_h -= new_h % 2
                result = img.resize((new_w, new_h), Image.LANCZOS)
            elif orig_w == base_w and orig_h == base_h:
                return image_path
            elif settings.BLURRY_PADDING_ENABLED:
                result = _apply_blurry_padding(img, base_w, base_h)
            else:
                return image_path
            _save_render(result, output_path)
            app_logger.debug(f"Cover processed (original ratio): {output_path}")
            return output_path

        orig_ratio = orig_w / orig_h
        r_w, r_h = parse_ratio(ratio)

        if resolution == 'original':
            if settings.BLURRY_PADDING_ENABLED:
                # The canvas grows around the cover, which keeps its own
                # resolution. It used to be cut to fit inside the cover, so a
                # 640px square went into a 16:9 frame at only 360px (blurry).
                target_w, target_h = _enclosing_canvas(orig_w, orig_h, r_w, r_h)
            else:
                # Cropping: the largest area of this ratio inside the source.
                target_w = min(orig_w, int(orig_h * r_w / r_h))
                target_h = min(orig_h, int(orig_w * r_h / r_w))
                target_w = max(2, target_w - (target_w % 2))
                target_h = max(2, target_h - (target_h % 2))
        else:
            target_w, target_h = get_target_dimensions(ratio, resolution)
            if target_w is None:
                return image_path

        target_ratio = r_w / r_h

        ratio_diff = abs(orig_ratio - target_ratio) / target_ratio

        if ratio_diff < 0.01:
            # Already this shape: at 'original' keep its own pixels.
            if resolution == 'original':
                target_w, target_h = orig_w - orig_w % 2, orig_h - orig_h % 2
                result = img.crop((0, 0, target_w, target_h))
            else:
                result = img.resize((target_w, target_h), Image.LANCZOS)
        elif settings.BLURRY_PADDING_ENABLED:
            result = _apply_blurry_padding(img, target_w, target_h)
        else:
            result = _center_crop(img, target_w, target_h)

        _save_render(result, output_path)
        app_logger.debug(f"Cover processed: {output_path} ({target_w}x{target_h})")
        return output_path


def _apply_blurry_padding(img, target_w: int, target_h: int):
    # The backdrop fills the canvas by cropping, not stretching. It is blurred
    # small and scaled up: the result looks the same and takes a fraction of
    # the time. The radius is for a 1080p canvas and scales with the size, so
    # the softness looks alike at every resolution.
    small = 8
    bw, bh = max(2, target_w // small), max(2, target_h // small)
    radius = settings.BLURRY_PADDING_BLUR_RADIUS * min(target_w, target_h) / 1080 / small
    bg = _center_crop(img, bw, bh).filter(ImageFilter.GaussianBlur(radius=radius))
    bg = bg.resize((target_w, target_h), Image.BICUBIC)

    img_ratio = img.width / img.height
    target_ratio = target_w / target_h

    if img_ratio > target_ratio:
        new_w = target_w
        new_h = int(target_w / img_ratio)
    else:
        new_h = target_h
        new_w = int(target_h * img_ratio)

    new_w = new_w if new_w % 2 == 0 else new_w - 1
    new_h = new_h if new_h % 2 == 0 else new_h - 1

    sharp = img.resize((new_w, new_h), Image.LANCZOS)

    x = (target_w - new_w) // 2
    y = (target_h - new_h) // 2

    result = bg.copy()
    result.paste(sharp, (x, y))
    return result


def _center_crop(img, target_w: int, target_h: int):
    img_ratio = img.width / img.height
    target_ratio = target_w / target_h

    if img_ratio > target_ratio:
        new_h = img.height
        new_w = int(img.height * target_ratio)
    else:
        new_w = img.width
        new_h = int(img.width / target_ratio)

    left = (img.width - new_w) // 2
    top = (img.height - new_h) // 2
    cropped = img.crop((left, top, left + new_w, top + new_h))
    return cropped.resize((target_w, target_h), Image.LANCZOS)


def cover_bytes_for_tags(image_path: str) -> Tuple[bytes, str]:
    """The cover as (bytes, 'jpeg' | 'png'), ready to embed in tags.

    Tags only reliably carry JPEG and PNG, and the format used to be guessed
    from the extension: YouTube's WebP thumbnails, saved under a .jpg name,
    and uploaded .webp/.gif covers went in labelled as JPEG and no player
    could decode them (BE-036). JPEG and PNG pass through untouched; anything
    else is re-encoded as JPEG.
    """
    data = Path(image_path).read_bytes()
    with Image.open(image_path) as img:
        fmt = (img.format or '').upper()
        if fmt in ('JPEG', 'PNG'):
            return data, fmt.lower()
        import io
        buf = io.BytesIO()
        img.convert('RGB').save(buf, 'JPEG', quality=92)
        return buf.getvalue(), 'jpeg'


def save_cover_as(src: str, dest: str):
    """Write `src` to `dest` in the format dest's extension names (.jpg/.png)."""
    data, fmt = cover_bytes_for_tags(src)
    want = 'png' if dest.lower().endswith('.png') else 'jpeg'
    if fmt != want:
        with Image.open(src) as img:
            out = img if want == 'png' else img.convert('RGB')
            out.save(dest, 'PNG' if want == 'png' else 'JPEG', quality=92)
        return
    Path(dest).write_bytes(data)


async def download_cover_image(url: str, dest_path: str) -> Optional[str]:
    import aiohttp

    try:
        async with aiohttp.ClientSession() as session:
            for candidate in thumbnail_candidates(url):
                async with session.get(candidate, timeout=aiohttp.ClientTimeout(total=30)) as resp:
                    if resp.status != 200:
                        continue
                    content_type = resp.headers.get('Content-Type', '').split(';')[0].strip()
                    if content_type and not content_type.startswith('image/'):
                        app_logger.warning(
                            f"Cover download returned non-image content-type "
                            f"{content_type!r} for {candidate}"
                        )
                        return None
                    with open(dest_path, 'wb') as f:
                        async for chunk in resp.content.iter_chunked(8192):
                            f.write(chunk)
                    # Callers name the file .jpg, but YouTube serves WebP
                    # thumbnails — make the content match the name (BE-036).
                    try:
                        await asyncio.get_running_loop().run_in_executor(
                            None, save_cover_as, dest_path, dest_path)
                    except Exception as e:
                        app_logger.warning(f"Downloaded cover is not a readable image: {e}")
                        os.remove(dest_path)
                        return None
                    return dest_path
    except Exception as e:
        app_logger.error(f"Cover download error: {e}")
    return None
