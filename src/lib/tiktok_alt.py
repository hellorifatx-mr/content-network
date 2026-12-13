"""Backup sources for TikTok links (NEW FILE, Page 23).

tikwm stays the FIRST choice (it is the only free source of the creator's
ORIGINAL file we know of). This file is only used when tikwm cannot help:
  - yt-dlp        : best video file TikTok itself serves (usually 1080p), no tikwm needed
  - TikTok page   : reads the public TikTok page for caption / photo list
  - TikTok oEmbed : official public endpoint, caption + author only
  - gallery-dl    : downloads all images of a photo post
It also remembers, for the length of one run, when tikwm is down, so a dead tikwm
costs a few seconds per run instead of minutes.
"""
import json, os, pathlib, re, shutil, subprocess, threading, time
import requests
from .util import LOG, ApiError

UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
      "Referer": "https://www.tiktok.com/"}
DOWN_AFTER = int(os.environ.get("TIKWM_DOWN_AFTER") or "3")       # failures in a row
DOWN_FOR_S = int(os.environ.get("TIKWM_DOWN_FOR_MIN") or "30") * 60

_h_lock = threading.Lock()
_health = {"fails": 0, "down_until": 0.0}


# ------------------------------------------------------------------ tikwm health
def tikwm_ok() -> bool:
    with _h_lock:
        return time.time() >= _health["down_until"]


def tikwm_failed(why=""):
    if "limit" in str(why).lower():
        return                      # just busy (1 request/second rule), not down
    with _h_lock:
        _health["fails"] += 1
        if _health["fails"] >= DOWN_AFTER and time.time() >= _health["down_until"]:
            _health["down_until"] = time.time() + DOWN_FOR_S
            LOG.warning("tikwm looks DOWN (%s failures in a row: %s) - using backup "
                        "sources for the next %s min", _health["fails"], why[:120],
                        DOWN_FOR_S // 60)


def tikwm_worked():
    with _h_lock:
        _health["fails"] = 0
        _health["down_until"] = 0.0


# ------------------------------------------------------------------ link type
def final_url(url: str) -> str:
    """vt.tiktok.com/ZS.. short links -> the full /video/ or /photo/ link."""
    if str(url).isdigit() or ("/video/" in url or "/photo/" in url):
        return url
    try:
        r = requests.get(url, headers=UA, timeout=30, allow_redirects=True, stream=True)
        u = r.url
        r.close()
        return u.split("?")[0]
    except requests.RequestException:
        return url


def kind_from_url(url: str):
    u = str(url or "")
    if "/photo/" in u:
        return "photo"
    if "/video/" in u:
        return "video"
    return None


# ------------------------------------------------------------------ TikTok page
def _page_item(url: str):
    """The video/photo details TikTok puts inside its own public web page."""
    if str(url).isdigit():
        url = f"https://www.tiktok.com/@i/video/{url}"
    r = requests.get(url, headers=UA, timeout=30, allow_redirects=True)
    m = re.search(r'<script[^>]+id="__UNIVERSAL_DATA_FOR_REHYDRATION__"[^>]*>(.*?)</script>',
                  r.text, re.S)
    if not m:
        return None
    try:
        data = json.loads(m.group(1))
        scope = data.get("__DEFAULT_SCOPE__", {})
        return scope["webapp.video-detail"]["itemInfo"]["itemStruct"]
    except (ValueError, KeyError, TypeError):
        return None


def page_images(url: str) -> list:
    item = _page_item(url) or {}
    out = []
    for im in ((item.get("imagePost") or {}).get("images") or []):
        lst = (im.get("imageURL") or {}).get("urlList") or []
        if lst:
            out.append(lst[0])
    return out


def oembed(url: str) -> dict:
    try:
        r = requests.get("https://www.tiktok.com/oembed", params={"url": url},
                         headers=UA, timeout=30)
        if r.status_code == 200:
            return r.json()
    except (requests.RequestException, ValueError):
        pass
    return {}


def info_without_tikwm(url: str) -> dict:
    """Same shape as tiktok_source.resolve(), built from TikTok itself."""
    full = final_url(url)
    kind = kind_from_url(full)
    item, ytinfo = None, None
    try:
        item = _page_item(full)
    except requests.RequestException:
        item = None
    if kind != "photo" and not (item and item.get("imagePost")):
        ytinfo = ytdlp_info(full)
    if item and item.get("imagePost"):
        kind = "photo"
    vid = str((item or {}).get("id") or (ytinfo or {}).get("id") or "")
    if not vid:
        m = re.search(r"/(?:video|photo)/(\d{8,})", full)
        vid = m.group(1) if m else ""
    caption = ((item or {}).get("desc") or (ytinfo or {}).get("description") or "").strip()
    author = (((item or {}).get("author") or {}).get("uniqueId")
              or (ytinfo or {}).get("uploader") or "")
    if not caption or not author:
        oe = oembed(full)
        caption = caption or (oe.get("title") or "").strip()
        author = author or (oe.get("author_unique_id") or "")
    if not vid and not caption:
        raise ApiError(503, "backup sources could not read this TikTok either", "tt.alt")
    images = page_images(full) if kind == "photo" else []
    return {"video_id": vid, "caption": caption, "author": author,
            "duration": int((ytinfo or {}).get("duration") or 0),
            "hd_url": "", "sd_url": "", "hd_size": 0, "sd_size": 0,
            "create_time": int((item or {}).get("createTime") or
                               (ytinfo or {}).get("timestamp") or 0),
            "is_photo": kind == "photo", "images": images,
            "kind": kind or "video", "provider": "tiktok/yt-dlp"}


# ------------------------------------------------------------------ yt-dlp
def _ytdlp():
    try:
        import yt_dlp            # noqa
        return yt_dlp
    except ImportError:
        return None


def ytdlp_info(url: str):
    y = _ytdlp()
    if not y:
        return None
    try:
        with y.YoutubeDL({"quiet": True, "no_warnings": True, "skip_download": True}) as ydl:
            return ydl.extract_info(url, download=False)
    except Exception as e:
        LOG.warning("yt-dlp could not read %s: %s", url, str(e)[:200])
        return None


def ytdlp_download(url: str, dest: pathlib.Path) -> pathlib.Path:
    """Best file TikTok serves: highest resolution, then highest bitrate.
    Watermarked versions are always ranked last by yt-dlp."""
    y = _ytdlp()
    if not y:
        raise ApiError(503, "yt-dlp is not installed (add it to requirements.txt)",
                       "tt.ytdlp")
    base = dest.with_suffix("")
    opts = {"quiet": True, "no_warnings": True, "outtmpl": str(base) + ".%(ext)s",
            "format": "bv*+ba/b", "format_sort": ["res", "br", "size"],
            "merge_output_format": "mp4", "retries": 3, "http_headers": UA}
    try:
        with y.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=True)
            got = pathlib.Path(ydl.prepare_filename(info))
    except Exception as e:
        raise ApiError(503, f"yt-dlp download failed: {str(e)[:200]}", "tt.ytdlp")
    cands = [p for p in (got, got.with_suffix(".mp4")) if p.exists()]
    cands += sorted(base.parent.glob(base.name + ".*"))
    cands = [p for p in cands if p.suffix not in (".part", ".ytdl") and p.exists()]
    if not cands:
        raise ApiError(503, "yt-dlp finished but no file was saved", "tt.ytdlp")
    src = cands[0]
    if src.stat().st_size < 50_000:
        src.unlink(missing_ok=True)
        raise ApiError(503, "yt-dlp file too small to be a video", "tt.ytdlp")
    if src != dest:
        src.replace(dest)
    return dest


# ------------------------------------------------------------------ gallery-dl
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".avif"}


def gallerydl_images(url: str, folder: pathlib.Path) -> list:
    exe = shutil.which("gallery-dl")
    if not exe:
        raise ApiError(503, "gallery-dl is not installed (add it to requirements.txt)",
                       "tt.gallerydl")
    folder.mkdir(parents=True, exist_ok=True)
    cmd = [exe, "--quiet", "-D", str(folder), "-f", "{num:>02}.{extension}",
           "-o", "audio=false", "-o", "videos=false", url]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
    files = sorted(p for p in folder.iterdir() if p.suffix.lower() in IMAGE_EXT)
    if not files:
        raise ApiError(503, f"gallery-dl got no images ({(r.stderr or '')[-200:]})",
                       "tt.gallerydl")
    return files
