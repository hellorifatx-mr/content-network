"""Choose content, create jobs, and hand scheduled platforms (Facebook) their
future timestamps. This is the only place that decides WHAT and WHEN.

SCHEDULING FIX version:
- plans TODAY's remaining slots and TOMORROW, per account, in that account's
  timezone, so a missed/cancelled plan run or a newly added account heals itself.
  Safe to run many times a day: it only fills slots that have no job yet.
- an account may override timezone / post_hours / posts_per_day in the Cockpit
  'accounts' tab (optional columns; blank = use the category values).
- one bad timezone or bad row skips only that category, never the whole plan.
- 'Active', ' connected ', 'Facebook' are accepted (case/space-insensitive), and
  every account that is NOT used is logged with the exact reason.
- Facebook hand-offs run in parallel (one worker per account) inside a time budget;
  anything left over is handed off by the next hourly publish run.
TIKTOK LINKS update: videos can come from Google Drive OR from TikTok links
  (optional category column content_source = drive | tiktok | both; blank = both).
Page 23:
- an account that was RESET on its own (src/reset.py) re-posts its category's
  library in its own order, while the other accounts continue with new content
- optional story lanes (category columns 'stories' / 'story_hours', lib/stories.py)
- carousel posts (a folder of images) are handed to Facebook like single posts
Page 24:
- photo / carousel / story lanes with their own rates (lib/lanes.py), planned after the
  normal video lanes of every category - video planning is untouched
- YouTube Shorts are scheduled like Facebook Reels (hand-off at plan time); posts that
  cannot go to a platform are SKIPPED with a reason, posts that must wait are DEFERRED
"""
import os, sys
from collections import Counter, OrderedDict
from datetime import timedelta
from .lib import db, media as mediautil, sheets, schedule as sch, sources, tiktok_source
from .lib import replay, stories, lanes, flow, assets
from .lib.captions import for_platform
from .lib.util import (LOG, ApiError, idem_key, iso, now_utc, run_id,
                       setup_logging, dry_run)
from .publishers import get as get_publisher

WORKERS = int(os.environ.get("PLAN_WORKERS") or "4")
BUDGET_MIN = float(os.environ.get("PLAN_BUDGET_MIN") or "45")


class Lane:
    def __init__(self, account, platform, spec, tz, tz_label, hours):
        self.account, self.platform, self.spec = account, platform, spec
        self.key = account["account_key"]
        self.mode = sch.mode_of(spec)
        self.tz, self.tz_label, self.hours = tz, tz_label, hours


def build_lanes(cfg, cat, stats=None, log=True):
    """Every usable (account, platform) for one category, with its own tz + hours."""
    stats = stats if stats is not None else Counter()
    code = cat["category_code"]
    wanted = [sch.norm(p) for p in (cat.get("platforms") or "").split(",") if p.strip()]
    lanes = []
    for a in cfg["accounts"]:
        if sch.norm(a.get("category_code")) != sch.norm(code):
            continue
        p = sch.norm(a.get("platform"))
        if p not in wanted:
            if log and sch.norm(a.get("status")) == "active":
                LOG.warning("%s: account %s (%s) NOT USED: '%s' is not in this "
                            "category's platforms column (%s)", code, a.get("account_key"),
                            a.get("platform"), p, cat.get("platforms"))
            stats["excluded"] += 1
            continue
        spec = sch.spec_for(cfg, p)
        if sch.mode_of(spec) == "off":
            continue
        why = sch.account_problems(a)
        if why:
            if log:
                LOG.warning("%s: account %s NOT USED: %s", code, a.get("account_key"),
                            "; ".join(why))
            stats["excluded"] += 1
            continue
        tz, label, warn = sch.effective_tz(a, cat)
        if warn and log:
            LOG.warning("%s: %s", code, warn)
        if tz is None:
            stats["excluded"] += 1
            continue
        hours, hwarn = sch.effective_hours(a, cat)
        for w in hwarn:
            if log:
                LOG.warning("%s/%s: %s", code, a.get("account_key"), w)
        if not hours:
            continue
        lanes.append(Lane(a, p, spec, tz, label, hours))
    return lanes


def plan_category(con, cfg, cat, now, rid, stats, handoffs):
    code = cat["category_code"]
    if not sheets.truthy(cat.get("enabled")):
        LOG.info("%s: disabled, skipping", code)
        return
    ctz, err = sch.category_tz(cat)
    if err:
        LOG.error("%s: SKIPPED - %s", code, err)
        stats["bad_category"] += 1
        return
    lanes = build_lanes(cfg, cat, stats)
    if not lanes:
        LOG.warning("%s: no usable accounts - nothing planned", code)
        return

    # 1) which slots (per lane, per local day) still need a job?
    key_content = {}          # (local_date, slot_index) -> content_id already used
    need = []                 # (lane, key, slot_utc)
    replaying = {lane.key for lane in lanes if replay.active(con, lane.key)}
    for lane in lanes:
        today = now.astimezone(lane.tz).date()
        for d in (today, today + timedelta(days=1)):
            slots = sch.slots_for(lane.hours, d, lane.tz)
            start, end = sch.local_day_bounds(lane.tz, d)
            existing = db.jobs_between(con, lane.key, start, end)
            have = {j["slot_at_utc"]: j["content_id"] for j in existing}
            free = max(0, len(lane.hours) - len(existing))
            for idx, s in enumerate(slots):
                k = (d.isoformat(), idx)
                if lane.key in replaying:          # own order, never shared
                    k = (d.isoformat(), idx, lane.key)
                if iso(s) in have:
                    key_content.setdefault(k, have[iso(s)])
                    continue
                if s < now + sch.LEAD or free <= 0:
                    continue
                free -= 1
                need.append((lane, k, s))
    if not need:
        LOG.info("%s: all slots for today/tomorrow already planned", code)
        return

    types = [t.strip().lower() for t in (cat.get("content_types") or "video,image").split(",")
             if t.strip()]
    src = sch.norm(cat.get("content_source")) or "both"     # drive | tiktok | both

    # 1b) reset accounts re-post the library first (one item per slot, in order)
    for lane in lanes:
        if lane.key not in replaying:
            continue
        mine = sorted([(s, k) for ln, k, s in need if ln is lane and k not in key_content])
        pool = replay.pick(con, code, lane.key, cat.get("pick_order", "oldest"), types, src,
                           len(mine))
        for (s, k), item in zip(mine, pool):
            key_content[k] = item["content_id"]
        if len(pool) < len(mine):                  # library done: back to normal order
            replay.finish(con, lane.key)
            replaying.discard(lane.key)
            for i, (ln, k, s) in enumerate(need):
                if ln is lane and k not in key_content:
                    need[i] = (ln, k[:2], s)
        LOG.info("%s: %s re-posting the library (%s slot(s) filled this run)", code,
                 lane.key, min(len(pool), len(mine)))

    # 2) content: same item for the same slot on every platform (FB + IG pair)
    new_keys = sorted({k for _, k, _ in need if k not in key_content and len(k) == 2})
    pool = db.pick_content(con, code, cat.get("pick_order", "oldest"), len(new_keys),
                           types, cat.get("recycle_after_days", 0), source=src)
    for k, item in zip(new_keys, pool):
        key_content[k] = item["content_id"]
    if len(pool) < len(new_keys):
        LOG.warning("%s: NOT ENOUGH CONTENT - %s new item(s) needed, %s available",
                    code, len(new_keys), len(pool))
        stats["no_content"] += len(new_keys) - len(pool)

    # 3) create the jobs
    for lane, k, s in sorted(need, key=lambda x: x[2]):
        cid = key_content.get(k)
        if not cid:
            continue
        jid = db.create_job(con, idem_key(cid, lane.key, s.strftime("%Y-%m-%d")), cid,
                            lane.key, lane.platform, iso(s), rid)
        if not jid:                       # this account already had this item
            if lane.key in replaying:
                used = [v for v in key_content.values() if v]
                extra = replay.pick(con, code, lane.key, cat.get("pick_order", "oldest"),
                                    types, src, 1, exclude=used)
            else:
                extra = db.pick_content(con, code, cat.get("pick_order", "oldest"), 1,
                                        types, cat.get("recycle_after_days", 0), source=src)
            if not extra:
                stats["blocked"] += 1
                continue
            cid = extra[0]["content_id"]
            jid = db.create_job(con, idem_key(cid, lane.key, s.strftime("%Y-%m-%d")), cid,
                                lane.key, lane.platform, iso(s), rid)
            if not jid:
                stats["blocked"] += 1
                continue
        stats["created"] += 1
        LOG.info("%s: planned %s at %s local (%s)", code, lane.key,
                 s.astimezone(lane.tz).strftime("%a %d %b %H:%M"), lane.tz_label)
        if lane.mode == "scheduled":
            handoffs.append((jid, cid, lane.account, lane.spec, s))


def main() -> int:
    setup_logging()
    rid = run_id()
    cfg = lanes.expand(stories.expand(sheets.load_config()))   # + story / photo / carousel lanes
    con = db.connect()
    db.start_run(con, "plan", rid)
    deadline = sch.Deadline(BUDGET_MIN)
    now = now_utc()
    stats, handoffs = Counter(), []

    for cat in cfg["categories"]:
        try:
            plan_category(con, cfg, cat, now, rid, stats, handoffs)
        except Exception as e:                     # one bad row never stops the rest
            LOG.exception("%s: planning failed (%s) - other categories continue",
                          cat.get("category_code"), e)
            stats["bad_category"] += 1
        try:                                       # Page 24: photo / carousel / story lanes
            lanes.plan_category(con, cfg, cat, now, rid, stats, handoffs)
        except Exception as e:
            LOG.exception("%s: photo/carousel/story planning failed (%s) - videos are "
                          "not affected", cat.get("category_code"), e)
            stats["bad_category"] += 1

    # hand Facebook its exact times - one worker per account, in parallel
    groups = OrderedDict()
    for h in handoffs:
        groups.setdefault(h[2]["account_key"], []).append(h)

    def work(account_key, items):
        wcon = db.connect()
        done = 0
        try:
            for jid, cid, account, spec, slot in items:
                if deadline.passed():
                    LOG.warning("plan time budget reached - the hourly run will hand off "
                                "the rest")
                    break
                if slot < now_utc() + timedelta(minutes=11):
                    continue                       # too close: publish run posts it live
                item = dict(wcon.execute("SELECT * FROM content WHERE content_id=?",
                                         (cid,)).fetchone())
                if handoff(wcon, jid, item, account, spec, slot, rid):
                    done += 1
        finally:
            wcon.close()
        return {"ok": done}

    res = sch.run_parallel(groups, work, WORKERS)
    stats["handed_off"] = sum(r.get("ok", 0) for r in res.values())

    summary = (f"plan: {stats['created']} jobs created, {stats['handed_off']} handed to "
               f"platform schedulers, {stats['blocked']} duplicates blocked, "
               f"{stats['excluded']} accounts not used, {stats['bad_category']} categories "
               f"skipped, {stats['no_content']} slots without content")
    LOG.info(summary)
    tiktok_source.export_status(con)          # data/export/tiktok/<category>.csv
    assets.export_status(con)                 # data/export/assets/<category>.csv
    db.end_run(con, rid, "ok" if not stats["bad_category"] else "partial", summary)
    con.close()
    return 0


class _Job(dict):
    """Saves the platform's upload id to the ledger the moment the publisher
    receives it - before the irreversible step - so a crash can be verified."""
    def __init__(self, data, con):
        super().__init__(data)
        self._con = con

    def __setitem__(self, k, v):
        super().__setitem__(k, v)
        if k == "_external_ref" and v:
            db.set_external_ref(self._con, self["job_id"], v)


def handoff(con, job_id, item, account, spec, slot, rid) -> bool:
    """Upload now, tell the platform to publish at `slot`."""
    job = _Job({"job_id": job_id, "attempts": 1}, con)
    platform = sch.norm(account.get("platform"))
    if dry_run():
        LOG.info("[DRY] would schedule %s -> %s at %s",
                 item["filename"], account["account_key"], iso(slot))
        return False
    if not db.claim(con, job_id, rid):
        return False
    attempts = con.execute("SELECT attempts FROM jobs WHERE job_id=?",
                           (job_id,)).fetchone()[0]
    job["attempts"] = attempts
    path = None
    try:
        if item.get("state") == "REMOVED":
            db.skip(con, job_id, rid, "file removed from Drive")
            return False
        flow.preflight(con, platform, account)          # cheap checks before any download
        path = sources.download(con, item, tag=str(job_id))
        meta = mediautil.probe(path) if item["content_type"] == "video" else {}
        why = mediautil.fits(spec, meta, sources.size(path), item["content_type"])
        if why:
            db.skip(con, job_id, rid, f"media unsuitable: {why}")
            return False
        flow.gate(platform, item["content_type"], meta)  # Shorts / video Pin rules
        text = for_platform(platform, item, spec)
        pub = get_publisher(platform)
        res = pub.publish(job, item, account, text, path, spec, publish_at=slot)
        db.mark_published(con, job_id, res.post_id, rid)
        LOG.info("scheduled %s on %s (%s)", item["filename"],
                 account["account_key"], res.detail)
        return True
    except flow.Skip as e:
        db.skip(con, job_id, rid, str(e))
        LOG.info("handoff skipped %s: %s", account["account_key"], e)
        return False
    except flow.Defer as e:
        r = db.handle_defer(con, job_id, iso(slot), e, rid)
        LOG.warning("handoff %s %s: %s", r, account["account_key"], e)
        return False
    except ApiError as e:
        db.mark_failed(con, {"job_id": job_id, "attempts": attempts}, e.klass, str(e), rid)
        LOG.error("handoff failed %s: %s", account["account_key"], e)
        return False
    except Exception as e:
        db.mark_failed(con, {"job_id": job_id, "attempts": attempts}, "UNKNOWN", repr(e), rid)
        LOG.exception("handoff crashed %s", account["account_key"])
        return False
    finally:
        sources.cleanup(path)


if __name__ == "__main__":
    sys.exit(main())
