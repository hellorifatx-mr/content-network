"""TikTok-link content source (NEW FILE).

A second way to get videos into the system, next to Google Drive:
  links/<category_code>.csv in the repo  ->  tiktok_import.py  ->  content table
Then plan.py / publish.py treat these items exactly like Drive items. The only
difference is WHERE the video file comes from when a post is made:
  Drive item  -> drive.download()       (unchanged)
  TikTok item -> download_video() here  (fresh no-watermark link from tikwm)

TikTok items are recognised by their id, which always starts with 'tiktok_'.
Nothing here touches Drive, R2, Facebook or Instagram code.
"""
import os, pathlib, re, threading, time
import requests
from .util import LOG, ApiError, iso, now_utc

PREFIX = "tiktok_"
API = os.environ.get("TIKWM_API", "https://www.tikwm.com/api/")
HOST = "https://www.tikwm.com"
UA = {"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"}
TMP = pathlib.Path("tmp")
MIN_GAP_S = float(os.environ.get("TIKWM_MIN_GAP_S") or "1.3")   # free API: 1 request/sec
QUALITY = (os.environ.get("TIKTOK_QUALITY") or "hd").strip().lower()

SCHEMA = """
CREATE TABLE IF NOT EXISTS tiktok_sources (
  content_id TEXT PRIMARY KEY, url TEXT NOT NULL UNIQUE, video_id TEXT,
  author TEXT, original_caption TEXT, caption_mode TEXT, status TEXT NOT NULL,
  note TEXT, added_at_utc TEXT NOT NULL, updated_at_utc TEXT NOT NULL);
"""

_lock = threading.Lock()
_last_call = [0.0]


def is_tiktok(content_id) -> bool:
    return str(content_id or "").startswith(PREFIX)


def ensure_table(con):
    con.executescript(SCHEMA)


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


def _abs(u):
    if not u:
        return ""
    return u if u.startswith("http") else HOST + (u if u.startswith("/") else "/" + u)


def resolve(url: str) -> dict:
    """Ask tikwm for the video's details. Returns
    {video_id, caption, author, duration, hd_url, sd_url, size, is_photo}.
    Raises ApiError: 404-class if the video is gone/private, 503 if tikwm is busy."""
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
            if "limit" in msg.lower():                # "Free Api Limit: 1 request/second"
                last = ApiError(503, f"tikwm rate limit: {msg}", "tt.resolve")
                time.sleep(2 + 2 * attempt)
                continue
            raise ApiError(404, f"tikwm could not read this TikTok ({msg or 'no data'}) "
                                f"- deleted, private or wrong link: {url}", "tt.resolve")
        d = j["data"]
        author = (d.get("author") or {}).get("unique_id") or ""
        return {
            "video_id": str(d.get("id") or video_id_from_url(url) or ""),
            "caption": (d.get("title") or "").strip(),
            "author": author,
            "duration": d.get("duration") or 0,
            "hd_url": _abs(d.get("hdplay")),
            "sd_url": _abs(d.get("play")),
            "size": d.get("hd_size") or d.get("size") or 0,
            "is_photo": bool(d.get("images")),
        }
    raise last or ApiError(503, "tikwm failed", "tt.resolve")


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


def download_video(con, item, tag="") -> pathlib.Path:
    """Fresh download for one post. Links from tikwm expire, so we always ask again."""
    ensure_table(con)
    row = con.execute("SELECT url FROM tiktok_sources WHERE content_id=?",
                      (item["content_id"],)).fetchone()
    if not row:
        raise ApiError(404, f"no TikTok link stored for {item['content_id']}", "tt.download")
    info = resolve(row["url"] if hasattr(row, "keys") else row[0])
    TMP.mkdir(exist_ok=True)
    dest = TMP / f"{item['content_id']}-{tag}.mp4"
    order = [info["hd_url"], info["sd_url"]] if QUALITY != "sd" else [info["sd_url"]]
    errors = []
    for u in [x for x in order if x]:
        try:
            _stream(u, dest)
            LOG.info("downloaded TikTok %s (%.1f MB, %s)", info["video_id"],
                     dest.stat().st_size / 1e6, "HD" if u == info["hd_url"] else "SD")
            return dest
        except (ApiError, requests.RequestException) as e:
            errors.append(str(e)[:150])
            LOG.warning("TikTok %s: %s link failed (%s), trying next",
                        info["video_id"], "HD" if u == info["hd_url"] else "SD", e)
    raise ApiError(503, "could not download the TikTok video: " + " | ".join(errors),
                   "tt.download")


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


def record(con, content_id, url, video_id, author, original, mode, status, note=""):
    now = iso(now_utc())
    con.execute("""INSERT INTO tiktok_sources(content_id,url,video_id,author,original_caption,
        caption_mode,status,note,added_at_utc,updated_at_utc) VALUES(?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(content_id) DO UPDATE SET status=excluded.status, note=excluded.note,
        updated_at_utc=excluded.updated_at_utc""",
        (content_id, url, video_id, author, original, mode, status, note[:400], now, now))
