"""Caption resolution.

Priority (first one that has a caption wins):
  1. captions/<category_code>.csv  in the GitHub repo      <- NEW
  2. _meta.csv inside the Drive category folder              (still works)
  3. the filename rule
  4. the category's default_caption

CHANGED in this update: added load_repo_captions(), merge_meta(), build_index()
and lookup(). from_filename(), parse_meta_csv(), resolve(), truncate() and
for_platform() are UNCHANGED.
"""
import csv, io, pathlib, re, unicodedata
from .util import LOG

REPO_CAPTIONS_DIR = pathlib.Path("captions")

_TRAILING_JUNK = re.compile(
    r"[\s._-]*(\(\d+\)|\[[^\]]{1,20}\]|\((?:4k|hd|1080p|720p|final|copy|v\d)\)"
    r"|copy|final|edited|export)\s*$", re.I)
_CODEY = re.compile(r"^(img|vid|video|mov|dsc|dji|gopro|screenshot|photo|clip|q|c)?"
                    r"[\W_]*\d{3,}[\W_]*\d*$", re.I)


def from_filename(filename: str) -> str | None:
    stem = pathlib.Path(filename).stem
    prev = None
    while prev != stem:
        prev = stem
        stem = _TRAILING_JUNK.sub("", stem).strip()
    if _CODEY.match(stem.replace(" ", "")):
        return None                                  # IMG_4821 -> no caption
    text = re.sub(r"[_]+", " ", stem)
    text = re.sub(r"(?<=\w)-(?=\w)", " ", text)      # hyphen between words -> space
    text = re.sub(r"\s{2,}", " ", text).strip()
    if not text or (text.isascii() and len(text) < 3):
        return None
    if text.islower():                               # only title-case if all-lower
        text = " ".join(w if w in {"a", "an", "the", "of", "in", "on", "and", "to",
                                   "at", "for", "is"} else w.capitalize()
                        for w in text.split())
        text = text[0].upper() + text[1:]
    return text


def parse_meta_csv(text: str) -> dict:
    out = {}
    for row in csv.DictReader(io.StringIO(text)):
        keys = {(k or "").strip().lower(): (v or "").strip()
                for k, v in row.items() if k}
        fn = keys.get("filename", "")
        if not fn:
            continue
        if fn in out:
            LOG.warning("captions csv: duplicate row for %s (first wins)", fn)
            continue
        out[fn] = {"caption": keys.get("caption", ""), "title": keys.get("title", ""),
                   "hashtags": keys.get("hashtags", ""), "link": keys.get("link", "")}
    return out


# ------------------------------------------------------------------ NEW
def load_repo_captions(category_code: str) -> dict:
    """Read captions/<category_code>.csv from the repo. Missing file = {}."""
    path = REPO_CAPTIONS_DIR / f"{category_code}.csv"
    if not path.exists():
        return {}
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        # Excel "CSV (Comma delimited)" saves in Windows-1252, which destroys
        # emoji and Bengali. Read it anyway, but warn loudly.
        text = raw.decode("cp1252", errors="replace")
        LOG.warning("%s is not UTF-8 - re-save it as 'CSV UTF-8' or edit it on "
                    "github.com, otherwise emoji/Bengali text will be broken", path)
    rows = parse_meta_csv(text)
    LOG.info("%s: %s caption rows from repo file %s", category_code, len(rows), path)
    return rows


def merge_meta(repo_rows: dict, drive_rows: dict) -> dict:
    """Repo file wins over Drive _meta.csv, row by row."""
    out = dict(drive_rows or {})
    out.update(repo_rows or {})
    return out


def _norm(s: str) -> str:
    return unicodedata.normalize("NFC", s or "").strip().lower()


def build_index(meta: dict) -> dict:
    """normalised key -> real key, so 'Sunset.JPG ' still matches 'sunset.jpg'."""
    return {_norm(k): k for k in meta}


def lookup(meta: dict, index: dict, key: str):
    """Return (row, matched_key) or (None, None). Exact match first, then a
    forgiving match that ignores case, extra spaces and unicode form."""
    if key in meta:
        return meta[key], key
    real = index.get(_norm(key))
    if real is not None:
        return meta[real], real
    return None, None
# ---------------------------------------------------------------- /NEW


def resolve(filename, meta_row, cat) -> dict:
    """Returns caption/title/hashtags/link/source, or source='none' if unusable."""
    meta_row = meta_row or {}
    caption, source = meta_row.get("caption", ""), "csv"
    if not caption:
        caption, source = from_filename(filename) or "", "filename"
    if not caption:
        caption, source = cat.get("default_caption", ""), "default"
    if not caption:
        source = "none"
    title = meta_row.get("title") or caption[:100]
    tags = meta_row.get("hashtags") or cat.get("default_hashtags", "")
    link = meta_row.get("link") or cat.get("default_link", "")
    return {"caption": caption, "title": title, "hashtags": tags,
            "link": link, "caption_source": source}


def truncate(text: str, limit: int) -> str:
    if limit <= 0 or len(text) <= limit:
        return text
    cut = text[:limit]
    return (cut.rsplit(" ", 1)[0] if " " in cut[-20:] else cut).rstrip()


NL = chr(10)


def for_platform(platform, c, spec) -> dict:
    """Compose the exact text each platform wants."""
    cap_max = int(spec.get("caption_max") or 2200)
    ttl_max = int(spec.get("title_max") or 100)
    caption, tags = c.get("caption", ""), (c.get("hashtags") or "").strip()
    if platform in ("facebook", "instagram", "tiktok"):
        body = (caption + NL + NL + tags).strip() if tags else caption
        return {"caption": truncate(body, cap_max),
                "title": truncate(c.get("title", ""), ttl_max)}
    if platform == "pinterest":
        return {"title": truncate(c.get("title") or caption, ttl_max),
                "description": truncate(caption, cap_max),
                "link": c.get("link", "")}
    if platform == "youtube":
        desc = (caption + NL + NL + tags).strip()
        return {"title": truncate(c.get("title") or caption, ttl_max),
                "description": truncate(desc, cap_max)}
    return {"caption": truncate(caption, cap_max)}
