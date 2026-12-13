"""Stories (NEW FILE, Page 23) - switched on per category, no new account rows.

Cockpit, categories tab, two optional columns:
  stories      : instagram  |  facebook  |  instagram,facebook   (blank = no stories)
  story_hours  : e.g. 14,21  (blank = the same hours as the normal posts)
For every usable Instagram / Facebook account of that category the system adds a
hidden "story lane" with the key  <account_key>__story  - same page / IG id, same
timezone. It gets its own jobs, its own daily count and its own status column, so
it can never block or double-post the normal Reels / posts.
Stories are always posted LIVE by the hourly publish run (Meta has no API to
schedule stories).

Page 24: this file now only handles story_source = posts (the story repeats the post
of the same slot). Stories with their own rate (story_rate, Stories folder) are built
by lib/lanes.py. prepare_media() is shared by both.
"""
import pathlib, shutil, subprocess
from .util import LOG
from . import schedule as sch

SUFFIX = "__story"
STORY_PLATFORMS = {"instagram": "instagram_story", "facebook": "facebook_story"}


def wanted(cat) -> list:
    raw = (cat.get("stories") or "").replace(";", ",")
    out = []
    for p in raw.split(","):
        p = sch.norm(p).replace("_story", "").replace(" story", "")
        if p in STORY_PLATFORMS and STORY_PLATFORMS[p] not in out:
            out.append(STORY_PLATFORMS[p])
    return out


def mirror_enabled(cat) -> bool:
    """True when this category wants stories that repeat its normal posts."""
    from . import lanes
    return bool(wanted(cat)) and lanes.story_source(cat) == "posts"


def expand(cfg):
    """Adds the hidden story lanes + their platform rules to the loaded Cockpit.
    Safe to call more than once. Categories without a 'stories' value: no change."""
    if cfg.get("_stories_expanded"):
        return cfg
    cfg["_stories_expanded"] = True
    specs = cfg.setdefault("platform_specs", [])
    for sp in STORY_PLATFORMS.values():
        row = next((s for s in specs if sch.norm(s.get("platform")) == sp), None)
        if row is None:
            specs.append({"platform": sp, "mode": "live"})
        elif sch.mode_of(row) == "scheduled":
            row["mode"] = "live"                 # stories cannot be scheduled
    extra = []
    for cat in cfg.get("categories", []):
        plats = wanted(cat)
        if not plats or not mirror_enabled(cat):
            continue
        code = sch.norm(cat.get("category_code"))
        hours = (cat.get("story_hours") or "").strip()
        before = len(extra)
        for a in cfg.get("accounts", []):
            if sch.norm(a.get("category_code")) != code:
                continue
            base = sch.norm(a.get("platform"))
            sp = STORY_PLATFORMS.get(base)
            if sp not in plats or str(a.get("account_key", "")).endswith(SUFFIX):
                continue
            v = dict(a)
            v["account_key"] = f"{a['account_key']}{SUFFIX}"
            v["platform"] = sp
            v["_story_of"] = a["account_key"]
            if hours:
                n = len(sch.parse_hours(hours)[0])
                v["post_hours"], v["posts_per_day"], v["daily_cap"] = hours, n, n
            extra.append(v)
        if len(extra) > before:
            lst = [p.strip() for p in (cat.get("platforms") or "").split(",") if p.strip()]
            for sp in plats:
                if sp not in [sch.norm(x) for x in lst]:
                    lst.append(sp)
            cat["platforms"] = ",".join(lst)
    have = {a.get("account_key") for a in cfg.get("accounts", [])}
    cfg["accounts"] = cfg.get("accounts", []) + [v for v in extra
                                                  if v["account_key"] not in have]
    if extra:
        LOG.info("stories: %s story lane(s) added", len(extra))
    return cfg


def is_story(platform) -> bool:
    return str(platform or "").endswith("_story")


def base_platform(platform) -> str:
    return str(platform or "").replace("_story", "")


def prepare_media(path, content_type):
    """Make a file story-safe: videos max 59 s, Drive images on a 9:16 canvas.
    Never raises - on any problem the file is used as it is."""
    p = pathlib.Path(path)
    try:
        if content_type == "video":
            if not shutil.which("ffprobe") or not shutil.which("ffmpeg"):
                return p
            d = float(subprocess.run(
                ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of",
                 "default=nw=1:nk=1", str(p)], capture_output=True, text=True,
                timeout=60).stdout.strip() or 0)
            if d <= 59.5:
                return p
            out = p.with_name(p.stem + "-story.mp4")
            r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(p), "-t", "59",
                                "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
                                "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart",
                                str(out)], capture_output=True, text=True, timeout=900)
            if r.returncode == 0 and out.exists():
                p.unlink(missing_ok=True)
                out.replace(p)
                LOG.info("story video cut from %.0fs to 59s", d)
            return p
        if p.is_file() and p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"):
            from .tiktok_photos import prepare
            from PIL import Image
            with Image.open(p) as im:
                w, h = im.size
            if abs(w / h - 9 / 16) < 0.02:
                return p
            tmp = p.with_name(p.stem + "-story")
            out = prepare([p], "instagram_story", tmp)[0]
            final = p.with_suffix(".jpg")
            if final != p:
                p.unlink(missing_ok=True)
            out.replace(final)
            shutil.rmtree(tmp, ignore_errors=True)
            return final
    except Exception as e:
        LOG.warning("story preparation skipped (%s) - using the file as it is", e)
    return p
