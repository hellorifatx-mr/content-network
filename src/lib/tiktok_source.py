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
"""
import csv, io, json, os, pathlib, re, subprocess, threading, time
import requests
from .util import LOG, ApiError, iso, now_utc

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
            raise ApiError(404, f"tikwm could not read this TikTok ({msg or 'no data'}) "
                                f"- deleted, private or wrong link: {url}", "tt.resolve")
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
        }
    raise last or ApiError(503, "tikwm failed", "tt.resolve")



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


def download_video(con, item, tag="") -> pathlib.Path:
    """Fresh download for one post. tikwm links expire, so we always ask again."""
    ensure_table(con)
    row = con.execute("SELECT url FROM tiktok_sources WHERE content_id=?",
                      (item["content_id"],)).fetchone()
    if not row:
        raise ApiError(404, f"no TikTok link stored for {item['content_id']}", "tt.download")
    url = row[0]
    TMP.mkdir(exist_ok=True)
    dest = TMP / f"{item['content_id']}-{tag}.mp4"
    mode = _category_setting(item.get("category_code"), "tiktok_quality", "original")
    if mode in ("source", "", "orig"):
        mode = "original"
    errors = []

    # 1) the creator's ORIGINAL upload (tikwm Original Downloader)
    try:
        o = original(url)
        _stream(o["url"], dest)
        got = dest.stat().st_size
        if o["size"] and got < 0.5 * o["size"]:
            raise ApiError(503, f"original cut off: {got} of {o['size']} bytes",
                           "tt.original.size")
        return _finish(con, item, tag, dest, "ORIGINAL", "ORIGINAL", o["size"])
    except (ApiError, requests.RequestException) as e:
        errors.append(f"original: {str(e)[:160]}")
        LOG.warning("TikTok %s: original file not available (%s)", item["content_id"], e)
        dest.unlink(missing_ok=True)
    if mode == "original":
        raise ApiError(503, "ORIGINAL quality not available right now - waiting and "
                            "retrying instead of posting a re-encoded copy. "
                            + " | ".join(errors), "tt.download.original")

    # 2) fallbacks, only if the category allows them
    info = resolve(url)
    plan = []
    if info["hd_url"]:
        plan.append(("HD", info["hd_url"], info["hd_size"], "HD 1080p (TikTok re-encode)"))
    if mode == "any" and info["sd_url"]:
        plan.append(("SD", info["sd_url"], info["sd_size"], "SD (TikTok re-encode)"))
    for rendition, u, expected, label in plan:
        try:
            _stream(u, dest)
            return _finish(con, item, tag, dest, rendition, label, expected)
        except (ApiError, requests.RequestException) as e:
            errors.append(f"{rendition}: {str(e)[:120]}")
            dest.unlink(missing_ok=True)
    raise ApiError(503, "could not download the TikTok video: " + " | ".join(errors),
                   "tt.download")


def _finish(con, item, tag, dest, rendition, label, expected):
    got = dest.stat().st_size
    m = measure(dest)
    quality = label
    if expected and abs(got - expected) > 0.05 * expected:
        quality += f" (size {got / 1e6:.1f}MB vs tikwm {expected / 1e6:.1f}MB)"
    if _job_platform(con, tag) == "instagram":
        dest, changed = _fit_for_instagram(dest, m)
        if changed:
            m2 = measure(dest)
            quality += (f" -> fitted to Instagram limits {m2['width']}x{m2['height']} "
                        f"{m2['bitrate_kbps']}kbps")
    _log_download(con, item["content_id"], tag, rendition, quality, got, expected, m)
    LOG.info("downloaded TikTok %s: %s %sx%s %s %skbps %.1fMB", item["content_id"], quality,
             m["width"], m["height"], m["codec"], m["bitrate_kbps"], got / 1e6)
    return dest


def _log_download(con, content_id, tag, rendition, quality, got, hd_bytes, m):
    job_id = int(tag) if str(tag).isdigit() else None
    platform = None
    if job_id:
        r = con.execute("SELECT platform FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        platform = r[0] if r else None
    con.execute("""INSERT INTO tiktok_downloads(content_id,job_id,platform,rendition,quality,
        bytes,tikwm_hd_bytes,width,height,codec,bitrate_kbps,fps,at_utc)
        VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (content_id, job_id, platform, rendition, quality, got, hd_bytes, m["width"],
         m["height"], m["codec"], m["bitrate_kbps"], m["fps"], iso(now_utc())))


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
                  "caption_source", "video_id", "note"]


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
            rows = con.execute("""SELECT ts.*, c.caption_source FROM tiktok_sources ts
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
                for p in ("facebook", "instagram"):
                    j = con.execute("""SELECT state, slot_at_utc, published_at_utc, last_error
                        FROM jobs WHERE content_id=? AND platform=? ORDER BY job_id DESC
                        LIMIT 1""", (cid, p)).fetchone()
                    if not j:
                        per[p] = ""
                    elif j["state"] == "PUBLISHED":
                        when = j["slot_at_utc"] if p == "facebook" else j["published_at_utc"]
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
                    r.get("note") or ""])
            (STATUS_DIR / f"{code}.csv").write_text(buf.getvalue(), encoding="utf-8-sig")
    except Exception as e:
        LOG.warning("could not write TikTok status files: %s", e)
