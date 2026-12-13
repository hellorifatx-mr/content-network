"""Shared scheduling rules (NEW FILE).

One place that answers: which accounts are usable, which timezone and hours an
account really uses, what the slot times are, and where a local day starts and ends.
plan.py, publish.py and tools/diagnose.py all use this, so they can never disagree.
"""
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from .util import LOG

KNOWN_PLATFORMS = {"facebook", "instagram", "pinterest", "tiktok", "youtube",
                   "instagram_story", "facebook_story"}          # stories: Page 23
LEAD = timedelta(minutes=15)       # Facebook needs >= 10 min ahead; we keep 15


def norm(v) -> str:
    """'  Active ' -> 'active'. Every Cockpit text value is compared this way."""
    return str(v if v is not None else "").strip().lower()


def to_int(v, default):
    try:
        return int(float(str(v).strip()))
    except (TypeError, ValueError):
        return default


# ------------------------------------------------------------------ timezones
def _offset_zone(text):
    """Accepts 'UTC+6', 'GMT+6', 'UTC+05:30', 'UTC-4'. Returns tzinfo or None."""
    t = text.strip().upper().replace(" ", "")
    for pre in ("UTC", "GMT"):
        if t.startswith(pre):
            t = t[len(pre):]
            break
    else:
        return None
    if t == "":
        return timezone.utc
    if t[0] not in "+-":
        return None
    sign = 1 if t[0] == "+" else -1
    body = t[1:].replace(":", "")
    if not body.isdigit() or len(body) not in (1, 2, 3, 4):
        return None
    if len(body) <= 2:
        h, m = int(body), 0
    else:
        h, m = int(body[:-2]), int(body[-2:])
    if h > 14 or m > 59:
        return None
    return timezone(sign * timedelta(hours=h, minutes=m))


def zone(name):
    """'Asia/Dhaka' / 'UTC+6' -> tzinfo. Anything invalid -> None (never crashes)."""
    n = str(name or "").strip()
    if not n:
        return None
    try:
        return ZoneInfo(n)
    except Exception:
        return _offset_zone(n)


def category_tz(cat):
    """(tzinfo, error_text). Blank timezone = UTC, exactly like the old code."""
    raw = (cat.get("timezone") or "").strip() or "UTC"
    tz = zone(raw)
    if tz is None:
        return None, (f"timezone '{raw}' is not valid - use a name like Asia/Dhaka, "
                      f"America/New_York or Europe/London")
    return tz, ""


def effective_tz(account, cat):
    """Account 'timezone' column (optional) wins over the category timezone.
    Returns (tzinfo, label, warning)."""
    ctz, cerr = category_tz(cat)
    raw = (account.get("timezone") or "").strip()
    if raw:
        tz = zone(raw)
        if tz is not None:
            return tz, raw, ""
        warn = (f"account {account.get('account_key')}: timezone '{raw}' is not valid - "
                f"using the category timezone instead")
        return ctz, (cat.get("timezone") or "UTC"), warn
    return ctz, (cat.get("timezone") or "UTC"), cerr


# ------------------------------------------------------------------ hours
def parse_hours(text):
    """'13,16,18,20' / '13:00, 16:30' / '13 16 18' / '13;16' -> ([(13,0),(16,30)...], bad)."""
    s = str(text or "")
    for sep in (";", "|", "/", " "):
        s = s.replace(sep, ",")
    out, bad = [], []
    for tok in s.split(","):
        tok = tok.strip()
        if not tok:
            continue
        hh, mm = tok, "0"
        if ":" in tok:
            hh, mm = tok.split(":", 1)
        elif "." in tok:
            hh, mm = tok.split(".", 1)
        h, m = to_int(hh, -1), to_int(mm or "0", -1)
        if 0 <= h <= 23 and 0 <= m <= 59:
            if (h, m) not in out:
                out.append((h, m))
        else:
            bad.append(tok)
    return sorted(out), bad


def posts_per_day(account, cat):
    """Category posts_per_day, optional account override, never above daily_cap."""
    n = to_int(account.get("posts_per_day"), -1)
    if n < 0:
        n = to_int(cat.get("posts_per_day"), 0)
    cap = to_int(account.get("daily_cap"), 0)
    if cap > 0:
        n = min(n, cap)
    return max(0, n)


def effective_hours(account, cat):
    """Returns (hours, warnings). hours = list of (h, m), already cut to posts_per_day."""
    warns = []
    n = posts_per_day(account, cat)
    if n <= 0:
        return [], warns
    src = account.get("post_hours") or cat.get("post_hours") or ""
    hours, bad = parse_hours(src)
    if bad:
        warns.append(f"post_hours '{src}': ignored invalid value(s) {bad}")
    if not hours:
        a = to_int(cat.get("window_start"), 8)
        b = to_int(cat.get("window_end"), 21)
        step = max(1, (b - a) // max(1, n))
        hours = [((a + i * step) % 24, 0) for i in range(n)]
    if len(hours) < n:
        warns.append(f"posts_per_day is {n} but only {len(hours)} posting time(s) "
                     f"are listed - only {len(hours)} post(s) per day will be planned")
    return hours[:n], warns


def slots_for(hours, local_date, tz):
    """Local wall-clock times -> UTC datetimes (DST handled by zoneinfo)."""
    out = []
    for h, m in hours:
        local = datetime(local_date.year, local_date.month, local_date.day, h, m, tzinfo=tz)
        out.append(local.astimezone(timezone.utc))
    return out


def local_day_bounds(tz, local_date):
    """UTC [start, end) of one local calendar day."""
    start = datetime(local_date.year, local_date.month, local_date.day, tzinfo=tz)
    nxt = local_date + timedelta(days=1)
    end = datetime(nxt.year, nxt.month, nxt.day, tzinfo=tz)
    return start.astimezone(timezone.utc), end.astimezone(timezone.utc)


# ------------------------------------------------------------------ accounts
def account_problems(a) -> list:
    """Empty list = usable. Otherwise human reasons why this account is ignored."""
    why = []
    if norm(a.get("status")) != "active":
        why.append(f"status is '{a.get('status')}' (must be active)")
    if norm(a.get("api_status")) != "connected":
        why.append(f"api_status is '{a.get('api_status')}' (must be connected)")
    if not str(a.get("platform_id") or "").strip():
        why.append("platform_id is empty")
    if norm(a.get("platform")) not in KNOWN_PLATFORMS:
        why.append(f"platform '{a.get('platform')}' is not a known platform")
    return why


def spec_for(cfg, platform) -> dict:
    p = norm(platform)
    for s in cfg.get("platform_specs", []):
        if norm(s.get("platform")) == p:
            return s
    return {}


def mode_of(spec) -> str:
    return norm(spec.get("mode")) or "live"


# ------------------------------------------------------------------ workers
def run_parallel(groups: dict, fn, workers: int):
    """Run fn(key, items) once per group, `workers` groups at a time.
    One group = one account, so a single account is never published to twice at once."""
    results = {}
    if not groups:
        return results
    workers = max(1, min(int(workers), len(groups)))
    if workers == 1:
        for k, items in groups.items():
            results[k] = fn(k, items)
        return results
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futs = {k: pool.submit(fn, k, items) for k, items in groups.items()}
        for k, f in futs.items():
            try:
                results[k] = f.result()
            except Exception as e:              # a worker crash never kills the run
                LOG.exception("worker for %s crashed: %s", k, e)
                results[k] = {"fail": len(groups[k])}
    return results


class Deadline:
    """Stop starting new uploads after `minutes`, so the run is never killed mid-post."""
    def __init__(self, minutes):
        self.end = time.monotonic() + float(minutes) * 60

    def passed(self) -> bool:
        return time.monotonic() >= self.end
