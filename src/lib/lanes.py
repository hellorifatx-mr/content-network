"""Frequency lanes for photos, carousels and stories (NEW FILE, Page 24).

Cockpit, categories tab (accounts tab may override the same columns per account):
  photo_rate / carousel_rate / story_rate     3/day   3/week   10/month   (blank = off)
  photo_hours / carousel_hours / story_hours  11   or   10,20   (account's local time)
  photo_days / carousel_days / story_days     mon,wed,fri        (weekly rates only)
  stories       instagram,facebook            which platforms get stories
  story_source  folder | posts | folder_then_posts
  asset_order   name | oldest | newest | random
Each type runs in its OWN hidden lane per account (<account_key>__photo, __carousel,
__story) with its own counter, so it never uses or blocks a video slot.
"""
import calendar, re
from datetime import date, datetime, timedelta, timezone
from .util import LOG, iso, now_utc, idem_key
from . import schedule as sch

SUFFIX = {"photo": "__photo", "carousel": "__carousel", "story": "__story"}
TYPES = ("photo", "carousel", "story")
MAX_DAY = 10
DAYS = {"mon": 0, "tue": 1, "wed": 2, "thu": 3, "fri": 4, "sat": 5, "sun": 6}
_PERIOD = {"day": "day", "d": "day", "daily": "day", "week": "week", "w": "week",
           "weekly": "week", "month": "month", "m": "month", "monthly": "month"}


# ------------------------------------------------------------------ parsing
def parse_rate(text):
    """'3/week' -> (3, 'week'). '2' -> (2, 'day'). Blank / 0 / garbage -> None."""
    s = str(text or "").strip().lower()
    if not s:
        return None
    m = re.match(r"^(\d+)\s*(?:/|per|a|each)?\s*([a-z]*)$", s.replace(" ", ""))
    if not m:
        return None
    n = int(m.group(1))
    period = _PERIOD.get(m.group(2) or "day")
    if n <= 0 or not period:
        return None
    n = min(n, {"day": MAX_DAY, "week": 70, "month": 300}[period])
    return n, period


def parse_days(text):
    out = []
    for tok in re.split(r"[,;/\s]+", str(text or "").lower()):
        d = DAYS.get(tok[:3]) if tok else None
        if d is not None and d not in out:
            out.append(d)
    return sorted(out)


def default_times(count):
    """Evenly between 09:00 and 21:00, always at :30 so they never share a minute
    with your videos (which sit on the hour)."""
    out = []
    for i in range(count):
        t = 540 + (i + 0.5) * 720 / count
        hh = max(9, min(20, int((t - 30) / 60 + 0.5)))
        if (hh, 30) not in out:
            out.append((hh, 30))
    return out


# ------------------------------------------------------------------ calendar
def period_bounds(period, d, tz):
    """UTC [start, end) of the local day / Monday-to-Sunday week / month holding d."""
    if period == "day":
        return sch.local_day_bounds(tz, d)
    if period == "week":
        mon = d - timedelta(days=d.weekday())
        return sch.local_day_bounds(tz, mon)[0], sch.local_day_bounds(tz, mon + timedelta(days=7))[0]
    first = d.replace(day=1)
    nxt = (first + timedelta(days=32)).replace(day=1)
    return sch.local_day_bounds(tz, first)[0], sch.local_day_bounds(tz, nxt)[0]


def _post_days(n, period, d, days):
    """Which local dates of d's period carry the n posts (list of dates, may repeat)."""
    if period == "week":
        mon = d - timedelta(days=d.weekday())
        if days:
            picked = [days[i % len(days)] for i in range(n)] if n >= len(days) else days[:n]
            return sorted(mon + timedelta(days=x) for x in picked)
        return [mon + timedelta(days=(i * 7) // n) for i in range(n)]
    first = d.replace(day=1)
    dim = calendar.monthrange(d.year, d.month)[1]
    return [first + timedelta(days=(i * dim) // n) for i in range(n)]


def slots_for_day(lane, d, tz):
    """[(k, utc_datetime)] for the local date d. k = index of the post inside that day."""
    n, period = lane["_rate"]
    hours, _bad = sch.parse_hours(lane.get("_hours"))
    days = parse_days(lane.get("_days")) if period == "week" else []
    if period == "day":
        times = hours[:n] if hours else default_times(n)
        if hours and len(hours) < n:
            LOG.warning("%s: rate is %s/day but only %s time(s) are listed - only %s "
                        "post(s) per day will be planned", lane["account_key"], n,
                        len(hours), len(hours))
    else:
        mine = [x for x in _post_days(n, period, d, days) if x == d]
        if not mine:
            return []
        c = len(mine)
        times = (hours[:c] if len(hours) >= c else
                 [hours[i % len(hours)] for i in range(c)] if hours else default_times(c))
    return [(k, sch.slots_for(times[k:k + 1], d, tz)[0]) for k in range(len(times))]


# ------------------------------------------------------------------ expand
def _cat_platforms(cat):
    return {sch.norm(p) for p in (cat.get("platforms") or "").split(",") if p.strip()}


def story_source(cat):
    s = sch.norm(cat.get("story_source"))
    if s in ("folder", "posts", "folder_then_posts"):
        return s
    return "folder" if parse_rate(cat.get("story_rate")) else "posts"


def ensure_story_specs(cfg):
    specs = cfg.setdefault("platform_specs", [])
    for sp in ("instagram_story", "facebook_story"):
        row = next((s for s in specs if sch.norm(s.get("platform")) == sp), None)
        if row is None:
            specs.append({"platform": sp, "mode": "live"})
        elif sch.mode_of(row) == "scheduled":
            row["mode"] = "live"


def expand(cfg):
    """Builds cfg['lane_accounts']: the hidden photo / carousel / story lanes.
    Categories without any *_rate value get nothing - the system behaves as before."""
    if cfg.get("_lanes_expanded"):
        return cfg
    cfg["_lanes_expanded"] = True
    cfg["lane_accounts"] = []
    from . import stories
    for cat in cfg.get("categories", []):
        code = sch.norm(cat.get("category_code"))
        has_any = any(str(cat.get(f"{t}_rate") or "").strip() for t in TYPES) or any(
            str(a.get(f"{t}_rate") or "").strip() for a in cfg.get("accounts", [])
            if sch.norm(a.get("category_code")) == code for t in TYPES)
        if not has_any:
            continue
        plats = _cat_platforms(cat)
        story_plats = stories.wanted(cat)
        src = story_source(cat)
        for a in cfg.get("accounts", []):
            if sch.norm(a.get("category_code")) != code:
                continue
            base = sch.norm(a.get("platform"))
            key = a.get("account_key", "")
            if base not in ("facebook", "instagram") or key.endswith(tuple(SUFFIX.values())):
                continue
            for t in TYPES:
                raw = str(a.get(f"{t}_rate") or "").strip() or str(cat.get(f"{t}_rate") or "").strip()
                if not raw:
                    continue
                rate = parse_rate(raw)
                if not rate:
                    LOG.warning("%s: %s_rate '%s' is not valid (use 3/day, 3/week or "
                                "10/month) - ignored", key, t, raw)
                    continue
                if t in ("photo", "carousel") and base not in plats:
                    continue
                if t == "story":
                    if f"{base}_story" not in story_plats:
                        continue
                    if src == "posts":
                        continue                  # Page 23 mirror lane handles this
                lane = dict(a)
                lane.update(
                    account_key=key + SUFFIX[t],
                    platform=base + ("_story" if t == "story" else ""),
                    _lane_type=t, _base_account=key, _rate=rate,
                    _hours=str(a.get(f"{t}_hours") or "").strip() or str(cat.get(f"{t}_hours") or "").strip(),
                    _days=str(a.get(f"{t}_days") or "").strip() or str(cat.get(f"{t}_days") or "").strip())
                cfg["lane_accounts"].append(lane)
        if str(cat.get("story_rate") or "").strip() and not story_plats:
            LOG.warning("%s: story_rate is set but the 'stories' column is empty "
                        "(write instagram, facebook or both) - no stories planned", code)
    if cfg["lane_accounts"]:
        ensure_story_specs(cfg)
        LOG.info("lanes: %s photo/carousel/story lane(s) active", len(cfg["lane_accounts"]))
    return cfg


def lane_keys_for(base_key, cfg):
    """Keys of the hidden lanes that exist for one account (used by reset)."""
    expand(cfg)
    return [a["account_key"] for a in cfg.get("lane_accounts", [])
            if a.get("_base_account") == base_key]


def all_lane_accounts(cfg):
    expand(cfg)
    return {a["account_key"]: a for a in cfg.get("lane_accounts", [])}


# ------------------------------------------------------------------ picking
_LIVE_TT = ("(substr(content_id,1,7)!='tiktok_' OR EXISTS (SELECT 1 FROM tiktok_sources ts "
            "WHERE ts.content_id=content.content_id AND COALESCE(ts.in_file,1)=1))")
_KIND = {
    "photo": ("content_type='image' AND content_id NOT IN "
              "(SELECT content_id FROM asset_items WHERE kind IN ('story','carousel','video'))"),
    "carousel": "content_type='carousel'",
    "story": "content_id IN (SELECT content_id FROM asset_items WHERE kind='story')",
}
_ORDER = {"name": ("lower(COALESCE((SELECT a.name FROM asset_items a WHERE "
                   "a.content_id=content.content_id), filename)) ASC, first_seen_at ASC"),
          "oldest": "first_seen_at ASC, filename ASC",
          "newest": "first_seen_at DESC, filename ASC",
          "random": "RANDOM()"}


def _order_sql(order):
    o = sch.norm(order) or "name"
    o = {"old": "oldest", "older": "oldest", "new": "newest", "newer": "newest",
         "latest": "newest", "rand": "random", "a-z": "name", "alphabetical": "name"}.get(o, o)
    return _ORDER.get(o, _ORDER["name"])


def pick(con, code, ltype, order, limit, recycle_days=0, exclude=(), replay_key=None):
    """Items for one lane type. Normal: items that have no job anywhere yet (or whose
    recycle time has come). Replay: items this account has not posted yet."""
    if int(limit) <= 0:
        return []
    ex = list(exclude)
    ex_sql = f"AND content_id NOT IN ({','.join('?' * len(ex))}) " if ex else ""
    params = [code]
    if replay_key:
        from . import replay
        rp = replay.active(con, replay_key)
        if not rp:
            return []
        used = ("(NOT EXISTS (SELECT 1 FROM jobs j WHERE j.content_id=content.content_id "
                "AND j.account_key=?) AND (EXISTS (SELECT 1 FROM jobs j2 WHERE "
                "j2.content_id=content.content_id AND j2.created_at_utc<?) OR EXISTS "
                "(SELECT 1 FROM jobs_archive a WHERE a.content_id=content.content_id "
                "AND a.created_at_utc<?)))")
        params += [replay_key, rp["started_utc"], rp["started_utc"]]
    else:
        fresh = ("(times_used = 0 AND NOT EXISTS (SELECT 1 FROM jobs j WHERE "
                 "j.content_id = content.content_id))")
        used = fresh
        if recycle_days and int(recycle_days) > 0:
            used = f"({fresh} OR (times_used > 0 AND last_used_at < ?))"
            params.append(iso(now_utc() - timedelta(days=int(recycle_days))))
    q = (f"SELECT * FROM content WHERE category_code=? AND state='READY' AND "
         f"{_KIND[ltype]} AND {used} AND {_LIVE_TT} {ex_sql}ORDER BY {_order_sql(order)} LIMIT ?")
    return [dict(r) for r in con.execute(q, [*params, *ex, int(limit)]).fetchall()]


def pick_mirror(con, code, base_key, lane_key, limit, exclude=()):
    """story_source = folder_then_posts and the Stories folder is empty: reuse the
    newest post of this account that has no story yet (video or photo)."""
    if int(limit) <= 0:
        return []
    ex = list(exclude)
    ex_sql = f"AND c.content_id NOT IN ({','.join('?' * len(ex))}) " if ex else ""
    q = (f"SELECT c.* FROM content c JOIN jobs j ON j.content_id=c.content_id "
         f"WHERE c.category_code=? AND c.state='READY' AND j.account_key=? "
         f"AND j.state IN ('SCHEDULED','PUBLISHED') AND c.content_type IN ('video','image') "
         f"AND NOT EXISTS (SELECT 1 FROM jobs s WHERE s.content_id=c.content_id AND "
         f"s.account_key=?) {ex_sql}ORDER BY j.slot_at_utc DESC LIMIT ?")
    return [dict(r) for r in con.execute(q, [code, base_key, lane_key, *ex, int(limit)]).fetchall()]


# ------------------------------------------------------------------ planning
def plan_category(con, cfg, cat, now, rid, stats, handoffs):
    """Creates jobs for the hidden lanes of one category. Never touches video lanes."""
    from . import db, replay, sheets
    code = cat["category_code"]
    if not sheets.truthy(cat.get("enabled")):
        return
    members = [a for a in cfg.get("lane_accounts", [])
               if sch.norm(a.get("category_code")) == sch.norm(code)]
    if not members:
        return
    order = cat.get("asset_order") or "name"
    recycle = cat.get("recycle_after_days", 0)
    by_type = {}
    for a in members:
        why = sch.account_problems(a)
        if why:
            LOG.warning("%s: lane %s NOT USED: %s", code, a["account_key"], "; ".join(why))
            stats["excluded"] += 1
            continue
        tz, _label, warn = sch.effective_tz(a, cat)
        if warn:
            LOG.warning("%s: %s", code, warn)
        if tz is None:
            stats["excluded"] += 1
            continue
        spec = sch.spec_for(cfg, a["platform"])
        if sch.mode_of(spec) == "off":
            continue
        by_type.setdefault(a["_lane_type"], []).append((a, tz, spec))

    for ltype, items in by_type.items():
        key_content, need, planned = {}, [], {}
        replaying = {a["account_key"] for a, _t, _s in items
                     if replay.active(con, a["account_key"])}
        for a, tz, spec in items:
            key, (n, period) = a["account_key"], a["_rate"]
            today = now.astimezone(tz).date()
            for d in (today, today + timedelta(days=1)):
                pstart, pend = period_bounds(period, d, tz)
                existing = db.jobs_between(con, key, pstart, pend)
                have = {j["slot_at_utc"]: j["content_id"] for j in existing}
                for k, s in slots_for_day(a, d, tz):
                    kk = (ltype, d.isoformat(), k) + ((key,) if key in replaying else ())
                    if iso(s) in have:
                        key_content.setdefault(kk, have[iso(s)])
                        continue
                    left = n - len(existing) - planned.get((key, pstart), 0)
                    if s < now + sch.LEAD or left <= 0:
                        continue
                    planned[(key, pstart)] = planned.get((key, pstart), 0) + 1
                    need.append((a, kk, s, spec))
        if not need:
            continue
        # replaying accounts (after an account reset) use their own order
        for a, tz, spec in items:
            if a["account_key"] not in replaying:
                continue
            mine = sorted([(s, kk) for ln, kk, s, _sp in need
                           if ln is a and kk not in key_content])
            pool = pick(con, code, ltype, order, len(mine), replay_key=a["account_key"])
            for (s, kk), item in zip(mine, pool):
                key_content[kk] = item["content_id"]
            if len(pool) < len(mine):
                replay.finish(con, a["account_key"])
                replaying.discard(a["account_key"])
                for i, (ln, kk, s, sp) in enumerate(need):
                    if ln is a and kk not in key_content:
                        need[i] = (ln, kk[:3], s, sp)
        new_keys = sorted({kk for _, kk, _, _ in need if kk not in key_content and len(kk) == 3})
        pool = pick(con, code, ltype, order, len(new_keys), recycle)
        for kk, item in zip(new_keys, pool):
            key_content[kk] = item["content_id"]
        short = [kk for kk in new_keys if kk not in key_content]
        if short and ltype == "story" and story_source(cat) == "folder_then_posts":
            base_key = next((a["_base_account"] for a, _k, _s, _sp in need), "")
            lane_key = next((a["account_key"] for a, _k, _s, _sp in need), "")
            more = pick_mirror(con, code, base_key, lane_key, len(short),
                               exclude=list(key_content.values()))
            for kk, item in zip(short, more):
                key_content[kk] = item["content_id"]
        missing = [kk for kk in new_keys if kk not in key_content]
        if missing:
            LOG.warning("%s: NOT ENOUGH %s CONTENT - %s slot(s) have nothing to post "
                        "(drop more files into the %s folder)", code, ltype.upper(),
                        len(missing), {"photo": "Singles", "carousel": "Carousels",
                                       "story": "Stories"}[ltype])
            stats["no_content"] += len(missing)
        for a, kk, s, spec in sorted(need, key=lambda x: x[2]):
            cid = key_content.get(kk)
            if not cid:
                continue
            jid = db.create_job(con, idem_key(cid, a["account_key"], s.strftime("%Y-%m-%d")),
                                cid, a["account_key"], a["platform"], iso(s), rid)
            if not jid:
                used = [v for v in key_content.values() if v]
                extra = pick(con, code, ltype, order, 1, recycle, exclude=used)
                if not extra:
                    stats["blocked"] += 1
                    continue
                cid = extra[0]["content_id"]
                jid = db.create_job(con, idem_key(cid, a["account_key"], s.strftime("%Y-%m-%d")),
                                    cid, a["account_key"], a["platform"], iso(s), rid)
                if not jid:
                    stats["blocked"] += 1
                    continue
            stats["created"] += 1
            stats["lane_jobs"] += 1
            tz = sch.effective_tz(a, cat)[0]
            LOG.info("%s: planned %s at %s local", code, a["account_key"],
                     s.astimezone(tz).strftime("%a %d %b %H:%M"))
            if sch.mode_of(spec) == "scheduled":
                handoffs.append((jid, cid, a, spec, s))
