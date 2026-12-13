"""TikTok-link content source.

A second way to get videos into the system, next to Google Drive:
  links/<category_code>.csv in the repo  ->  tiktok_import.py  ->  content table
plan.py / publish.py treat these items exactly like Drive items. The only
difference is WHERE the video file comes from at post time:
  Drive item  -> drive.download()       (unchanged)
  TikTok item -> download_video() here  (fresh no-watermark SOURCE file from tikwm)

v2 (Page 21):
- CSV position decides order (top = newest, bottom = oldest), refreshed every import.
- v3 (Page 22): ORIGINAL quality comes from tikwm's "Original Downloader"
  (task API: /api/video/task/submit -> /api/video/task/result). tikwm's normal
  'hdplay' is only TikTok's own 1080p re-encode since May 2025 (~5 MB instead of
  ~80 MB). Category column tiktok_quality:
      original (default) = original file only; if not ready, wait + retry
      hd                 = original first, else tikwm HD (1080p re-encode)
      any                = original, else HD, else SD
- Every download is measured with ffprobe (resolution, codec, bitrate, MB) and
  compared with the size tikwm says the original has. Saved per post.
- A status file per category is written to data/export/tiktok/<category>.csv.
v4 (Page 23):
- tikwm is still tried FIRST for the original file. If tikwm is down / shut down,
  backup sources take over automatically (lib/tiktok_alt.py: yt-dlp, the TikTok page,
  TikTok oEmbed). tiktok_quality:
      original (default) = original first; if it is still not available on the
                           job's 3rd try (about 2 hours later), the BEST other file
                           (yt-dlp, then tikwm HD, then SD)
      original_only      = never compromise (the old strict behaviour)
      hd / any           = as before, now with yt-dlp as an extra source
v5 (Page 24.3):
      normal             = NEVER ask for the original. Free sources only: tikwm HD,
                           TikTok's own page, yt-dlp, then tikwm SD. No waiting.
- every download gets a SHA-256 fingerprint and the name of the source that served it
- PHOTO posts (1 image = image, 2+ = carousel) are downloaded by lib/tiktok_photos.py
"""
import csv, io, json, os, pathlib, re, subprocess, threading, time
import hashlib, shutil
import requests
from .util import LOG, ApiError, iso, now_utc
from . import tiktok_alt as alt

PREFIX = "tiktok_"
API = os.environ.get("TIKWM_API", "https://www.tikwm.com/api/")
HOST = "https://www.tikwm.com"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
TMP = pathlib.Path("tmp")
STATUS_DIR = pathlib.Path("data/export/tiktok")
SNAPSHOT = pathlib.Path("config/snapshot.json")
MIN_GAP_S = float(os.environ.get("TIKWM_MIN_GAP_S") or "1.3")   # free API: 1 request/sec

SCHEMA = """
CREATE TABLE IF NOT EXISTS tiktok_sources (
  content_id TEXT PRIMARY KEY, url TEXT NOT NULL UNIQUE, video_id TEXT,
  author TEXT, original_caption TEXT, caption_mode TEXT, status TEXT NOT NULL,
  note TEXT, added_at_utc TEXT NOT NULL, updated_at_utc TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS tiktok_downloads (
  id INTEGER PRIMARY KEY AUTOINCREMENT, content_id TEXT NOT NULL, job_id INTEGER,
  platform TEXT, rendition TEXT, quality TEXT, bytes INTEGER, tikwm_hd_bytes INTEGER,
  width INTEGER, height INTEGER, codec TEXT, bitrate_kbps INTEGER, fps REAL,
  at_utc TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_ttdl_content ON tiktok_downloads(content_id, id);
"""
NEW_COLUMNS = {"category_code": "TEXT", "position": "INTEGER", "in_file": "INTEGER DEFAULT 1",
               "create_time": "INTEGER"}
NEW_DL_COLUMNS = {"sha256": "TEXT", "provider": "TEXT"}
PATIENCE = int(os.environ.get("ORIGINAL_PATIENCE") or "3")   # tries (hourly) before compromising

_lock = threading.Lock()
_last_call = [0.0]


def is_tiktok(content_id) -> bool:
    return str(content_id or "").startswith(PREFIX)


def ensure_table(con):
    con.executescript(SCHEMA)
    have = {r[1] for r in con.execute("PRAGMA table_info(tiktok_sources)").fetchall()}
    for col, kind in NEW_COLUMNS.items():          # upgrade a Page 20 table in place
        if col not in have:
            try:
                con.execute(f"ALTER TABLE tiktok_sources ADD COLUMN {col} {kind}")
            except Exception:
                pass                               # another worker just added it
    have = {r[1] for r in con.execute("PRAGMA table_info(tiktok_downloads)").fetchall()}
    for col, kind in NEW_DL_COLUMNS.items():
        if col not in have:
            try:
                con.execute(f"ALTER TABLE tiktok_downloads ADD COLUMN {col} {kind}")
            except Exception:
                pass


def clean_url(raw: str) -> str:
    u = str(raw or "").strip().strip('"').strip("'")
    if not u or u.startswith("#"):
        return ""
    if u.isdigit():                                   # a bare video id also works
        return u
    if not u.lower().startswith("http"):
        u = "https://" + u
    return u.split("?")[0].rstrip("/") if "/video/" in u or "/photo/" in u else u


def video_id_from_url(u: str):
    m = re.search(r"/(?:video|photo)/(\d{8,})", u or "")
    if m:
        return m.group(1)
    return u if str(u).isdigit() else None


def create_time_from_id(video_id):
    """TikTok ids carry their upload time in the top 32 bits."""
    try:
        return int(video_id) >> 32
    except (TypeError, ValueError):
        return 0


def _abs(u):
    if not u:
        return ""
    return u if u.startswith("http") else HOST + (u if u.startswith("/") else "/" + u)


def resolve(url: str) -> dict:
    """Ask tikwm for the video's details. Raises ApiError 404 if the video is
    gone/private/wrong, 503 if tikwm is busy (try again later)."""
    if not alt.tikwm_ok():
        raise ApiError(503, "tikwm is marked down for this run", "tt.resolve")
    last = None
    for attempt in range(4):
        with _lock:                                   # never faster than 1 req/sec
            wait = _last_call[0] + MIN_GAP_S - time.time()
            if wait > 0:
                time.sleep(wait)
            _last_call[0] = time.time()
        try:
            r = requests.get(API, params={"url": url, "hd": 1}, headers=UA, timeout=60)
        except requests.RequestException as e:
            last = ApiError(None, f"tikwm unreachable: {e}", "tt.resolve")
            time.sleep(3 + 3 * attempt)
            continue
        if r.status_code >= 500 or r.status_code == 429:
            last = ApiError(503, f"tikwm busy (HTTP {r.status_code})", "tt.resolve")
            time.sleep(3 + 3 * attempt)
            continue
        try:
            j = r.json()
        except ValueError:
            last = ApiError(503, f"tikwm returned non-JSON: {r.text[:200]}", "tt.resolve")
            time.sleep(3 + 3 * attempt)
            continue
        msg = str(j.get("msg") or "")
        if j.get("code") != 0 or not j.get("data"):
            if "limit" in msg.lower():
                last = ApiError(503, f"tikwm rate limit: {msg}", "tt.resolve")
                time.sleep(2 + 2 * attempt)
                continue
            alt.tikwm_worked()
            raise ApiError(404, f"tikwm could not read this TikTok ({msg or 'no data'}) "
                                f"- deleted, private or wrong link: {url}", "tt.resolve")
        alt.tikwm_worked()
        d = j["data"]
        vid = str(d.get("id") or video_id_from_url(url) or "")
        return {
            "video_id": vid,
            "caption": (d.get("title") or "").strip(),
            "author": (d.get("author") or {}).get("unique_id") or "",
            "duration": d.get("duration") or 0,
            "hd_url": _abs(d.get("hdplay")),
            "sd_url": _abs(d.get("play")),
            "hd_size": int(d.get("hd_size") or 0),
            "sd_size": int(d.get("size") or 0),
            "create_time": int(d.get("create_time") or create_time_from_id(vid) or 0),
            "is_photo": bool(d.get("images")),
            "images": [_abs(u) for u in (d.get("images") or []) if u],
            "kind": "photo" if d.get("images") else "video",
            "provider": "tikwm",
        }
    alt.tikwm_failed(str(last))
    raise last or ApiError(503, "tikwm failed", "tt.resolve")


def resolve_any(url: str) -> dict:
    """tikwm first; if tikwm is down or says 'cannot read', ask TikTok itself.
    Raises ApiError 404 only when BOTH say the post does not exist."""
    try:
        return resolve(url)
    except ApiError as e:
        first = e
    try:
        info = alt.info_without_tikwm(url)
        LOG.info("tikwm unavailable (%s) - details read from backup source", first)
        return info
    except Exception as e2:
        LOG.warning("backup source could not read %s either: %s", url, e2)
    raise first



TASK_SUBMIT = HOST + "/api/video/task/submit"
TASK_RESULT = HOST + "/api/video/task/result"


def _paced(method, url, **kw):
    """Every tikwm call goes through here: max ~1 request/second, shared by threads."""
    with _lock:
        wait = _last_call[0] + MIN_GAP_S - time.time()
        if wait > 0:
            time.sleep(wait)
        _last_call[0] = time.time()
    return requests.request(method, url, headers=UA, timeout=60, **kw)


def original(url: str, max_wait_s: int = 240) -> dict:
    """tikwm Original Downloader: returns {"url", "size"} of the creator's original
    upload. Raises ApiError 503 (try later) or 404 (video gone)."""
    if not alt.tikwm_ok():
        raise ApiError(503, "tikwm is marked down for this run", "tt.original.down")
    task_id, last = None, ""
    for attempt in range(4):
        try:
            r = _paced("POST", TASK_SUBMIT, data={"url": url, "web": 1})
            j = r.json()
        except (requests.RequestException, ValueError) as e:
            time.sleep(3 + 3 * attempt)
            last = str(e)
            continue
        if j.get("code") == 0 and (j.get("data") or {}).get("task_id"):
            task_id = j["data"]["task_id"]
            break
        last = str(j.get("msg") or "")
        if "limit" in last.lower():
            time.sleep(2 + 2 * attempt)
            continue
        time.sleep(3 + 3 * attempt)
    if not task_id:
        alt.tikwm_failed(last)
        raise ApiError(503, f"original downloader would not accept the task: {last}",
                       "tt.original.submit")
    deadline = time.time() + max_wait_s
    msg = ""
    while time.time() < deadline:
        time.sleep(3)
        try:
            j = _paced("GET", TASK_RESULT, params={"task_id": task_id}).json()
        except (requests.RequestException, ValueError):
            continue
        d = j.get("data") or {}
        det = d.get("detail") or {}
        if j.get("code") == 0 and d.get("status") == 2 and det.get("download_url"):
            alt.tikwm_worked()
            return {"url": _abs(det["download_url"]), "size": int(det.get("size") or 0),
                    "duration": det.get("duration") or 0}
        msg = str(d.get("msg") or j.get("msg") or "")
        if d.get("status") in (3, -1) or (j.get("code") not in (0, None) and
                                          "limit" not in msg.lower()):
            raise ApiError(503, f"original downloader failed: {msg or d}", "tt.original")
    raise ApiError(503, f"original file not ready after {max_wait_s}s {msg}",
                   "tt.original.wait")

def _stream(url, dest: pathlib.Path):
    part = dest.with_name(dest.name + ".part")
    part.unlink(missing_ok=True)
    with requests.get(url, headers=UA, stream=True, timeout=(30, 300),
                      allow_redirects=True) as r:
        if r.status_code >= 400:
            raise ApiError(503 if r.status_code >= 500 or r.status_code in (403, 429)
                           else 404, f"video download HTTP {r.status_code}", "tt.download")
        ctype = (r.headers.get("Content-Type") or "").lower()
        if "text/html" in ctype or "json" in ctype:
            raise ApiError(503, f"video link returned {ctype}, not a video", "tt.download")
        with open(part, "wb") as fh:
            for chunk in r.iter_content(chunk_size=1024 * 1024):
                if chunk:
                    fh.write(chunk)
    if part.stat().st_size < 50_000:                  # an error page, not a video
        part.unlink(missing_ok=True)
        raise ApiError(503, "downloaded file is too small to be a video", "tt.download")
    part.replace(dest)
    return dest


def measure(path: pathlib.Path) -> dict:
    """Real numbers from the file itself (ffprobe is preinstalled on GitHub runners)."""
    out = {"width": 0, "height": 0, "codec": "", "bitrate_kbps": 0, "fps": 0.0}
    try:
        j = json.loads(subprocess.run(
            ["ffprobe", "-v", "quiet", "-print_format", "json", "-show_format",
             "-show_streams", str(path)], capture_output=True, text=True,
            timeout=60).stdout or "{}")
        v = next((s for s in j.get("streams", []) if s.get("codec_type") == "video"), {})
        out["width"], out["height"] = int(v.get("width") or 0), int(v.get("height") or 0)
        out["codec"] = v.get("codec_name") or ""
        br = v.get("bit_rate") or (j.get("format") or {}).get("bit_rate") or 0
        out["bitrate_kbps"] = int(int(br) / 1000) if str(br).isdigit() else 0
        num, _, den = str(v.get("avg_frame_rate") or "0/1").partition("/")
        out["fps"] = round(float(num) / float(den or 1), 2) if float(den or 1) else 0.0
    except Exception as e:
        LOG.warning("ffprobe could not measure %s: %s", path.name, e)
    return out


def _category_setting(category_code, key, default):
    """Read a category column from the Cockpit copy saved at the start of this run."""
    try:
        cfg = json.loads(SNAPSHOT.read_text(encoding="utf-8"))
        for c in cfg.get("categories", []):
            if str(c.get("category_code", "")).strip().lower() == str(category_code).lower():
                return (str(c.get(key) or "").strip().lower()) or default
    except Exception:
        pass
    return default


IG_MAX_WIDTH = 1920            # Instagram Reels limits (Meta docs)
IG_MAX_KBPS = 25000
IG_MAX_BYTES = 300 * 1024 * 1024


def _job_platform(con, tag):
    if str(tag).isdigit():
        r = con.execute("SELECT platform FROM jobs WHERE job_id=?", (int(tag),)).fetchone()
        return r[0] if r else None
    return None


def _fit_for_instagram(path: pathlib.Path, m: dict):
    """Only if the original is ABOVE Instagram's hard limits (wider than 1920 px,
    over 25 Mbps or over 300 MB): make one high-quality copy that fits, so Instagram
    accepts it at all. Facebook always gets the untouched original."""
    too_big = (m["width"] > IG_MAX_WIDTH or m["bitrate_kbps"] > IG_MAX_KBPS
               or path.stat().st_size > IG_MAX_BYTES)
    if not too_big:
        return path, False
    out = path.with_name(path.stem + "-ig.mp4")
    vf = "scale='if(gt(iw,ih),min(1920,iw),min(1080,iw))':-2:flags=lanczos"
    cmd = ["ffmpeg", "-y", "-v", "error", "-i", str(path), "-vf", vf, "-c:v", "libx264",
           "-preset", "medium", "-crf", "17", "-maxrate", "20M", "-bufsize", "40M",
           "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "192k", "-movflags", "+faststart",
           str(out)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1500)
    if r.returncode != 0 or not out.exists():
        LOG.warning("could not fit original for Instagram (%s) - uploading as-is",
                    (r.stderr or "")[-300:])
        return path, False
    path.unlink(missing_ok=True)
    out.replace(path)
    return path, True


def _mode_of(category_code):
    mode = _category_setting(category_code, "tiktok_quality", "original")
    if mode in ("source", "", "orig", "auto"):
        mode = "original"
    if mode in ("strict", "original-only", "originalonly", "only_original"):
        mode = "original_only"
    if mode in ("normal", "standard", "regular", "normal_quality", "hd_only", "hd-only"):
        mode = "normal"
    return mode


def _attempt_of(con, tag):
    if str(tag).isdigit():
        r = con.execute("SELECT attempts FROM jobs WHERE job_id=?", (int(tag),)).fetchone()
        return int(r[0] or 1) if r else 1
    return 1


# ------------------------------------------------------------------ Normal mode (free sources only)
def _looks_like_mp4(path: pathlib.Path) -> bool:
    try:
        with open(path, "rb") as fh:
            return b"ftyp" in fh.read(16)[:12]
    except OSError:
        return False


def _page_download(url, dest: pathlib.Path):
    """Free step: the video address TikTok puts inside its own public web page.
    Highest bitrate first, no watermarked 'download' address. Needs no account or key.
    TikTok sometimes shows a challenge page instead of the video data - then this step
    simply fails and the next one runs."""
    try:
        item = alt._page_item(alt.final_url(url))
    except requests.RequestException as e:
        raise ApiError(503, f"TikTok page not reachable: {str(e)[:100]}", "tt.page")
    v = (item or {}).get("video") or {}
    cands = []
    for b in sorted(v.get("bitrateInfo") or [], key=lambda x: x.get("Bitrate") or 0, reverse=True):
        for u in ((b.get("PlayAddr") or {}).get("UrlList") or [])[:2]:
            if isinstance(u, str) and u.startswith("http") and u not in cands:
                cands.append(u)
    u = v.get("playAddr")
    if isinstance(u, str) and u.startswith("http") and u not in cands:
        cands.append(u)
    if not cands:
        raise ApiError(503, "TikTok page gave no video address (challenge page?)", "tt.page")
    errs = []
    for u in cands[:4]:
        try:
            _stream(u, dest)
            if not _looks_like_mp4(dest):
                raise ApiError(503, "file is not an MP4", "tt.page")
            return 0
        except (ApiError, requests.RequestException) as e:
            errs.append(str(e)[:70])
            dest.unlink(missing_ok=True)
    raise ApiError(503, "no TikTok page address worked: " + " | ".join(errs[:3]), "tt.page")


def _fetch_normal(url, dest: pathlib.Path, errors):
    """tiktok_quality = normal. Never asks for the original. FREE sources only, in order
    (the first that works wins):
       1) tikwm HD         TikTok's normal public 1080p copy
       2) TikTok page      the address inside TikTok's own public page (no account, no key)
       3) yt-dlp           straight from TikTok (needs curl_cffi + a fresh build)
       4) tikwm SD         lowest quality, last resort
    Every failure reason is kept and shown if all four fail."""
    info = None
    try:
        info = resolve(url)
    except ApiError as e:
        errors.append(f"tikwm details: {str(e)[:120]}")
    steps = []
    if info and info.get("hd_url"):
        steps.append(("HD", "NORMAL: HD 1080p (TikTok public copy via tikwm, tiktok_quality=normal)",
                      "tikwm hd", lambda: (_stream(info["hd_url"], dest), info["hd_size"])[1]))
    steps.append(("HD", "NORMAL: public copy from TikTok's own page (tiktok_quality=normal)",
                  "tiktok page", lambda: _page_download(url, dest)))
    steps.append(("BEST", "NORMAL: best available via yt-dlp (tiktok_quality=normal)",
                  "yt-dlp", lambda: (alt.ytdlp_download(alt.final_url(url), dest), 0)[1]))
    if info and info.get("sd_url"):
        steps.append(("SD", "NORMAL: SD (all better copies failed, tiktok_quality=normal)",
                      "tikwm sd", lambda: (_stream(info["sd_url"], dest), info["sd_size"])[1]))
    for rendition, label, provider, run in steps:
        try:
            expected = run()
            return dest, rendition, label, expected, provider
        except (ApiError, requests.RequestException) as e:
            errors.append(f"{provider}: {str(e)[:140]}")
            LOG.warning("normal mode: %s failed (%s)", provider, str(e)[:140])
            dest.unlink(missing_ok=True)
    raise ApiError(503, "could not download the TikTok video from any source: "
                   + " | ".join(errors), "tt.download")


def fetch_video(url, dest: pathlib.Path, mode="original", attempt=1):
    """The download chain. No ledger access, so the verify tool can use it too.
    Returns (path, rendition, label, expected_bytes, provider)."""
    errors = []
    if mode == "normal":
        return _fetch_normal(url, dest, errors)
    # 1) the creator's ORIGINAL upload (tikwm Original Downloader)
    try:
        o = original(url)
        _stream(o["url"], dest)
        got = dest.stat().st_size
        if o["size"] and got < 0.5 * o["size"]:
            raise ApiError(503, f"original cut off: {got} of {o['size']} bytes",
                           "tt.original.size")
        return dest, "ORIGINAL", "ORIGINAL", o["size"], "tikwm original"
    except (ApiError, requests.RequestException) as e:
        errors.append(f"original: {str(e)[:160]}")
        LOG.warning("TikTok %s: original file not available (%s)", url, e)
        dest.unlink(missing_ok=True)
    if mode == "original_only" or (mode == "original" and attempt < PATIENCE):
        raise ApiError(503, "ORIGINAL quality not available right now - waiting and "
                            "retrying instead of posting a re-encoded copy. "
                            + " | ".join(errors), "tt.download.original")
    why = "original unavailable" if mode == "original" else f"tiktok_quality={mode}"

    # 2) best other file. yt-dlp needs no tikwm at all.
    plan = [("BEST", None, 0, f"BEST AVAILABLE via yt-dlp ({why})", "yt-dlp")]
    info = None
    try:
        info = resolve(url)
    except ApiError as e:
        errors.append(f"tikwm details: {str(e)[:120]}")
    if info and info.get("hd_url"):
        plan.append(("HD", info["hd_url"], info["hd_size"],
                     f"HD 1080p (TikTok re-encode, {why})", "tikwm hd"))
    if info and info.get("sd_url") and mode in ("any", "original"):
        plan.append(("SD", info["sd_url"], info["sd_size"],
                     f"SD (TikTok re-encode, {why})", "tikwm sd"))
    for rendition, u, expected, label, provider in plan:
        try:
            if u is None:
                alt.ytdlp_download(alt.final_url(url), dest)
            else:
                _stream(u, dest)
            return dest, rendition, label, expected, provider
        except (ApiError, requests.RequestException) as e:
            errors.append(f"{provider}: {str(e)[:120]}")
            dest.unlink(missing_ok=True)
    raise ApiError(503, "could not download the TikTok video from any source: "
                   + " | ".join(errors), "tt.download")


def download_video(con, item, tag="") -> pathlib.Path:
    """Fresh download for one post. tikwm links expire, so we always ask again."""
    ensure_table(con)
    row = con.execute("SELECT url FROM tiktok_sources WHERE content_id=?",
                      (item["content_id"],)).fetchone()
    if not row:
        raise ApiError(404, f"no TikTok link stored for {item['content_id']}", "tt.download")
    TMP.mkdir(exist_ok=True)
    dest = TMP / f"{item['content_id']}-{tag}.mp4"
    mode = _mode_of(item.get("category_code"))
    dest, rendition, label, expected, provider = fetch_video(
        row[0], dest, mode, _attempt_of(con, tag))
    return _finish(con, item, tag, dest, rendition, label, expected, provider)


def download_media(con, item, tag=""):
    """Video -> one .mp4 file. Photo post -> one .jpg (image) or a FOLDER of .jpg
    files in order (carousel)."""
    if str(item.get("content_type")) not in ("image", "carousel"):
        return download_video(con, item, tag)
    from . import tiktok_photos
    ensure_table(con)
    row = con.execute("SELECT url FROM tiktok_sources WHERE content_id=?",
                      (item["content_id"],)).fetchone()
    if not row:
        raise ApiError(404, f"no TikTok link stored for {item['content_id']}", "tt.photo")
    TMP.mkdir(exist_ok=True)
    raw_dir = TMP / f"{item['content_id']}-{tag}-raw"
    out_dir = TMP / f"{item['content_id']}-{tag}"
    shutil.rmtree(raw_dir, ignore_errors=True)
    shutil.rmtree(out_dir, ignore_errors=True)
    try:
        raws, provider = tiktok_photos.get_images(row[0], raw_dir, resolve)
        platform = _job_platform(con, tag) or ""
        files = tiktok_photos.prepare(raws, platform, out_dir)
    finally:
        shutil.rmtree(raw_dir, ignore_errors=True)
    total = sum(f.stat().st_size for f in files)
    h = hashlib.sha256()
    for f in files:
        h.update(_sha256(f).encode())
    from PIL import Image
    with Image.open(files[0]) as im:
        w, hgt = im.size
    m = {"width": w, "height": hgt, "codec": "jpeg", "bitrate_kbps": 0, "fps": 0.0}
    label = f"{len(files)} photo(s) via {provider}"
    _log_download(con, item["content_id"], tag, "PHOTOS", label, total, 0, m,
                  h.hexdigest(), provider)
    LOG.info("downloaded TikTok photo post %s: %s, %.1fMB", item["content_id"], label,
             total / 1e6)
    if item["content_type"] == "image" or len(files) == 1:
        single = TMP / f"{item['content_id']}-{tag}.jpg"
        files[0].replace(single)
        shutil.rmtree(out_dir, ignore_errors=True)
        return single
    return out_dir


def _sha256(path: pathlib.Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _finish(con, item, tag, dest, rendition, label, expected, provider=""):
    got = dest.stat().st_size
    digest = _sha256(dest)                 # fingerprint of the file exactly as received
    m = measure(dest)
    quality = label
    if expected and abs(got - expected) > 0.05 * expected:
        quality += f" (size {got / 1e6:.1f}MB vs tikwm {expected / 1e6:.1f}MB)"
    if str(_job_platform(con, tag) or "").startswith("instagram"):
        dest, changed = _fit_for_instagram(dest, m)
        if changed:
            m2 = measure(dest)
            quality += (f" -> fitted to Instagram limits {m2['width']}x{m2['height']} "
                        f"{m2['bitrate_kbps']}kbps")
    _log_download(con, item["content_id"], tag, rendition, quality, got, expected, m,
                  digest, provider)
    LOG.info("downloaded TikTok %s: %s %sx%s %s %skbps %.1fMB from %s sha256=%s",
             item["content_id"], quality, m["width"], m["height"], m["codec"],
             m["bitrate_kbps"], got / 1e6, provider, digest[:16])
    return dest


def _log_download(con, content_id, tag, rendition, quality, got, hd_bytes, m,
                  digest="", provider=""):
    job_id = int(tag) if str(tag).isdigit() else None
    platform = None
    if job_id:
        r = con.execute("SELECT platform FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        platform = r[0] if r else None
    con.execute("""INSERT INTO tiktok_downloads(content_id,job_id,platform,rendition,quality,
        bytes,tikwm_hd_bytes,width,height,codec,bitrate_kbps,fps,at_utc,sha256,provider)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (content_id, job_id, platform, rendition, quality, got, hd_bytes, m["width"],
         m["height"], m["codec"], m["bitrate_kbps"], m["fps"], iso(now_utc()), digest,
         provider))


# ------------------------------------------------------------------ Gemini
GEMINI_PROMPT = (
    "Rewrite this social media video caption so it reads fresh and original, for a "
    "Facebook Reel and an Instagram Reel. Rules: keep the same language as the "
    "original; keep the same meaning and mood; keep emojis where they fit; keep it "
    "about the same length or shorter; keep relevant hashtags at the end and remove "
    "TikTok-only tags like #fyp #foryou #foryoupage #tiktok; never invent facts, "
    "names, places or prices; no quotation marks, no explanations, no options. "
    "Reply with the new caption only.")


def gemini_rewrite(caption: str):
    """Returns the rewritten caption, or None if Gemini is not set up / fails.
    A failure NEVER blocks a post - the original caption is used instead."""
    key = os.environ.get("GEMINI_API_KEY", "").strip()
    if not key:
        LOG.warning("caption_mode=gemini but GEMINI_API_KEY is not set - keeping original")
        return None
    if not caption.strip():
        return None
    model = (os.environ.get("GEMINI_MODEL") or "gemini-3.5-flash-lite").strip()
    url = f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent"
    body = {"contents": [{"parts": [{"text": GEMINI_PROMPT + " Original caption: " +
                                     caption}]}],
            "generationConfig": {"temperature": 0.8, "maxOutputTokens": 800}}
    for attempt in range(3):
        try:
            r = requests.post(url, json=body, timeout=60,
                              headers={"x-goog-api-key": key,
                                       "Content-Type": "application/json"})
        except requests.RequestException as e:
            LOG.warning("Gemini unreachable (%s)", e)
            time.sleep(3)
            continue
        if r.status_code in (429, 500, 503):
            time.sleep(5 + 5 * attempt)
            continue
        if r.status_code >= 400:
            LOG.warning("Gemini error HTTP %s: %s - keeping original caption",
                        r.status_code, r.text[:200])
            return None
        try:
            parts = r.json()["candidates"][0]["content"]["parts"]
            text = "".join(p.get("text", "") for p in parts if not p.get("thought")).strip()
        except (KeyError, IndexError, ValueError):
            LOG.warning("Gemini gave no text - keeping original caption")
            return None
        text = text.strip().strip('"').strip()
        if len(text) < 2:
            return None
        return text[:2100]
    LOG.warning("Gemini busy after retries - keeping original caption")
    return None


def record(con, content_id, url, video_id, author, original, mode, status, note="",
           category_code=None, position=None, create_time=None):
    now = iso(now_utc())
    con.execute("""INSERT INTO tiktok_sources(content_id,url,video_id,author,original_caption,
        caption_mode,status,note,added_at_utc,updated_at_utc,category_code,position,in_file,
        create_time) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,1,?)
        ON CONFLICT(content_id) DO UPDATE SET status=excluded.status, note=excluded.note,
        updated_at_utc=excluded.updated_at_utc""",
        (content_id, url, video_id, author, original, mode, status, note[:400], now, now,
         category_code, position, create_time))


# ------------------------------------------------------------------ status files
STATUS_COLUMNS = ["position", "url", "status", "facebook", "instagram", "quality",
                  "resolution", "codec", "bitrate_kbps", "file_mb", "original_mb",
                  "caption_source", "video_id", "note", "source", "sha256", "type",
                  "ig_story", "fb_story", "youtube", "pinterest"]


def _fmt(ts):
    return ts.replace("T", " ").replace("Z", " UTC") if ts else ""


def export_status(con):
    """Write data/export/tiktok/<category>.csv - one row per link, same order as
    your links file, showing what happened to it. Never raises."""
    try:
        ensure_table(con)
        STATUS_DIR.mkdir(parents=True, exist_ok=True)
        cats = [r[0] for r in con.execute("""SELECT DISTINCT category_code FROM tiktok_sources
            WHERE category_code IS NOT NULL""").fetchall()]
        for code in cats:
            rows = con.execute("""SELECT ts.*, c.caption_source, c.content_type AS ctype
                FROM tiktok_sources ts
                LEFT JOIN content c ON c.content_id = ts.content_id
                WHERE ts.category_code=? ORDER BY ts.in_file DESC, ts.position ASC""",
                (code,)).fetchall()
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(STATUS_COLUMNS)
            for r in rows:
                r = dict(r)
                cid = r["content_id"]
                per = {}
                for p in ("facebook", "instagram", "instagram_story", "facebook_story",
                          "youtube", "pinterest"):
                    j = con.execute("""SELECT state, slot_at_utc, published_at_utc, last_error
                        FROM jobs WHERE content_id=? AND platform=? ORDER BY job_id DESC
                        LIMIT 1""", (cid, p)).fetchone()
                    if not j:
                        per[p] = ""
                    elif j["state"] == "PUBLISHED":
                        when = j["slot_at_utc"] if p in ("facebook", "youtube") else j["published_at_utc"]
                        per[p] = "PUBLISHED " + _fmt(when)
                    elif j["state"] in ("SCHEDULED", "RETRY_WAIT", "PUBLISHING", "IN_DOUBT"):
                        per[p] = f"{j['state']} for " + _fmt(j["slot_at_utc"])
                    else:
                        per[p] = f"{j['state']}: {(j['last_error'] or '')[:80]}"
                d = con.execute("""SELECT * FROM tiktok_downloads WHERE content_id=?
                    ORDER BY id DESC LIMIT 1""", (cid,)).fetchone()
                qual = []
                for p, short in (("facebook", "FB"), ("instagram", "IG")):
                    q = con.execute("""SELECT quality FROM tiktok_downloads WHERE content_id=?
                        AND platform=? ORDER BY id DESC LIMIT 1""", (cid, p)).fetchone()
                    if q:
                        qual.append(f"{short} {q[0]}")
                stories = {k: per.pop(k, "") for k in ("instagram_story", "facebook_story")}
                pub_any = any(v.startswith("PUBLISHED") for v in per.values())
                if r["status"] in ("FAILED", "DUPLICATE"):
                    status = r["status"]
                elif not r.get("in_file"):
                    status = "REMOVED FROM FILE"
                elif all(v.startswith("PUBLISHED") for v in per.values() if v) and pub_any:
                    status = "PUBLISHED"
                elif pub_any:
                    status = "PARTLY PUBLISHED"
                elif any(v.split(" ")[0].rstrip(":") in ("SCHEDULED", "RETRY_WAIT",
                         "PUBLISHING", "IN_DOUBT") for v in per.values() if v):
                    status = "PLANNED"
                elif any(per.values()):
                    status = "NEEDS REVIEW"
                else:
                    status = "QUEUED"
                w.writerow([
                    r.get("position") if r.get("position") is not None else "",
                    r["url"], status, per.get("facebook", ""), per.get("instagram", ""),
                    " / ".join(qual) or (d["quality"] if d else ""),
                    f"{d['width']}x{d['height']}" if d and d["width"] else "",
                    d["codec"] if d else "", d["bitrate_kbps"] if d else "",
                    round(d["bytes"] / 1e6, 1) if d else "",
                    round(d["tikwm_hd_bytes"] / 1e6, 1) if d and d["tikwm_hd_bytes"] else "",
                    r.get("caption_source") or "", r.get("video_id") or "",
                    r.get("note") or "",
                    (d["provider"] if d and "provider" in d.keys() else "") or "",
                    (d["sha256"] if d and "sha256" in d.keys() else "") or "",
                    r.get("ctype") or "", stories["instagram_story"],
                    stories["facebook_story"], per.get("youtube", ""), per.get("pinterest", "")])
            target = STATUS_DIR / f"{code}.csv"
            new_text = buf.getvalue()
            if target.exists() and target.read_text(encoding="utf-8-sig") == new_text:
                continue                       # nothing changed: leave the file alone
            target.write_text(new_text, encoding="utf-8-sig")
    except Exception as e:
        LOG.warning("could not write TikTok status files: %s", e)
