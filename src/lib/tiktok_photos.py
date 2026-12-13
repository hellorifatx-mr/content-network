"""TikTok PHOTO posts -> images ready for Facebook / Instagram (NEW FILE, Page 23).

Where the images come from (first one that works wins):
  1) tikwm            (same service as videos; its answer lists every photo)
  2) the TikTok page  (TikTok's own public page lists the photos)
  3) gallery-dl       (independent downloader)
Every image is converted to JPEG (Pillow) and, only where a platform demands it,
fitted on a canvas with a blurred copy of itself behind it - nothing is cut off:
  Instagram feed / carousel : 4:5  (1080x1350)  - Instagram rejects taller images
  Stories (IG + FB)         : 9:16 (1080x1920)
  Facebook feed             : untouched (just converted to JPEG)
Set IMAGE_FIT=crop (workflow env) if you prefer centre-cropping to blurred bars.
"""
import os, pathlib, shutil
import requests
from .util import LOG, ApiError
from . import tiktok_alt as alt

MAX_ITEMS = int(os.environ.get("CAROUSEL_MAX") or "10")      # Instagram allows 10
FIT = (os.environ.get("IMAGE_FIT") or "blur").strip().lower()
TMP = pathlib.Path("tmp")


def _fetch(urls, folder: pathlib.Path) -> list:
    folder.mkdir(parents=True, exist_ok=True)
    out = []
    for i, u in enumerate(urls[:MAX_ITEMS], 1):
        r = requests.get(u, headers=alt.UA, timeout=(30, 120))
        if r.status_code >= 400 or len(r.content) < 2000:
            raise ApiError(503, f"image {i} download HTTP {r.status_code}", "tt.photo")
        p = folder / f"{i:02}.raw"
        p.write_bytes(r.content)
        out.append(p)
    return out


def get_images(url: str, folder: pathlib.Path, tikwm_resolve=None):
    """Returns (list of raw image files, provider name)."""
    errors = []
    if tikwm_resolve and alt.tikwm_ok():
        try:
            info = tikwm_resolve(url)
            if info.get("images"):
                files = _fetch(info["images"], folder)
                return files, "tikwm"
            errors.append("tikwm: no images in answer")
        except Exception as e:
            errors.append(f"tikwm: {str(e)[:120]}")
        shutil.rmtree(folder, ignore_errors=True)
    try:
        full = alt.final_url(url)
        imgs = alt.page_images(full)
        if imgs:
            return _fetch(imgs, folder), "tiktok page"
        errors.append("tiktok page: no images found")
    except Exception as e:
        errors.append(f"tiktok page: {str(e)[:120]}")
    shutil.rmtree(folder, ignore_errors=True)
    try:
        return alt.gallerydl_images(alt.final_url(url), folder)[:MAX_ITEMS], "gallery-dl"
    except Exception as e:
        errors.append(f"gallery-dl: {str(e)[:120]}")
    shutil.rmtree(folder, ignore_errors=True)
    raise ApiError(503, "could not download the photo post: " + " | ".join(errors),
                   "tt.photo")


def _canvas(img, W, H):
    from PIL import Image, ImageFilter, ImageEnhance
    w, h = img.size
    if FIT == "crop":
        s = max(W / w, H / h)
        big = img.resize((max(W, int(w * s + 0.5)), max(H, int(h * s + 0.5))),
                         Image.LANCZOS)
        L, T = (big.width - W) // 2, (big.height - H) // 2
        return big.crop((L, T, L + W, T + H))
    s = max(W / w, H / h)
    bg = img.resize((max(W, int(w * s + 0.5)), max(H, int(h * s + 0.5))), Image.LANCZOS)
    L, T = (bg.width - W) // 2, (bg.height - H) // 2
    bg = bg.crop((L, T, L + W, T + H)).filter(ImageFilter.GaussianBlur(40))
    bg = ImageEnhance.Brightness(bg).enhance(0.75)
    s = min(W / w, H / h)
    fg = img.resize((max(1, int(w * s + 0.5)), max(1, int(h * s + 0.5))), Image.LANCZOS)
    bg.paste(fg, ((W - fg.width) // 2, (H - fg.height) // 2))
    return bg


IG_MAX_BYTES = 8 * 1000 * 1000        # Instagram rejects photos over 8 MB


def _register_heif():
    try:
        import pillow_heif
        pillow_heif.register_heif_opener()
    except Exception:
        pass


def _save_jpeg(img, dest, platform):
    """Saves a high-quality JPEG; for Instagram keeps it under Instagram's 8 MB limit."""
    q = 93
    img.save(dest, "JPEG", quality=q, optimize=True)
    if str(platform).startswith("instagram"):
        while dest.stat().st_size > IG_MAX_BYTES and q > 60:
            q -= 8
            img.save(dest, "JPEG", quality=q, optimize=True)


def prepare(raw_files, platform: str, out_dir: pathlib.Path, many=None, numbers=None) -> list:
    """JPEG conversion + platform fitting. Returns the final .jpg files in order.
    many=True forces the same-size canvas used for carousels; numbers = file numbers
    to use for the output names (so a carousel keeps its order)."""
    from PIL import Image, ImageOps
    _register_heif()
    out_dir.mkdir(parents=True, exist_ok=True)
    p = str(platform or "")
    many = (len(raw_files) > 1) if many is None else many
    out = []
    for i, f in enumerate(raw_files, 1):
        try:
            img = ImageOps.exif_transpose(Image.open(f)).convert("RGB")
        except Exception as e:
            LOG.warning("image %s could not be read (%s) - left out", f.name, e)
            continue
        w, h = img.size
        if p.endswith("_story"):
            img = _canvas(img, 1080, 1920)
        elif p == "instagram":
            r = w / h
            if many or r < 0.8:
                img = _canvas(img, 1080, 1350)           # 4:5, same size for all items
            elif r > 1.91:
                img = _canvas(img, 1080, 566)
        dest = out_dir / f"{(numbers[i - 1] if numbers else i):02}.jpg"
        _save_jpeg(img, dest, p)
        out.append(dest)
    if not out:
        raise ApiError(400, "none of the images could be opened", "tt.photo.convert")
    return out
