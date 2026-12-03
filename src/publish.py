"""Hourly: publish everything that is due on live platforms (Instagram), hand off
any Facebook post the planner did not finish, verify anything left IN_DOUBT, and
retry what deserves retrying.

SCHEDULING FIX version:
- FAIR: every account gets its turn (round-robin), so one busy or broken account
  can no longer push other accounts' posts out of the run.
- PARALLEL: several accounts publish at the same time (PUBLISH_WORKERS, default 4;
  set it to 1 to get the old one-by-one behaviour). One account is never posted to
  twice at the same moment.
- TIME BUDGET: stops starting new posts after PUBLISH_BUDGET_MIN (default 33) so
  GitHub's 45-minute limit can never kill a run in the middle of a post.
- daily_cap is counted per LOCAL day of the account, using the same timezone as
  the planner.
- a Facebook post whose hand-off failed is re-SCHEDULED for its real time (not
  posted live hours early); a Facebook post the planner never reached is handed off.
- the platform's upload id is saved the moment it exists, so IN_DOUBT can be checked.
TIKTOK LINKS update: the video file comes from Drive or from a TikTok link
  (lib/sources.py decides). Everything after the download is identical.
"""
import os, sys
from collections import Counter, OrderedDict
from datetime import timedelta
from .lib import db, media as mediautil, sheets, staging, schedule as sch, sources, tiktok_source
from .lib.captions import for_platform
from .lib.util import (LOG, ApiError, dry_run, iso, now_utc, parse_iso, run_id,
                       setup_logging)
from .publishers import get as get_publisher

MAX_PER_RUN = int(os.environ.get("MAX_PER_RUN") or "40")
PER_ACCOUNT = int(os.environ.get("PER_ACCOUNT_PER_RUN") or "2")
WORKERS = int(os.environ.get("PUBLISH_WORKERS") or "4")
BUDGET_MIN = float(os.environ.get("PUBLISH_BUDGET_MIN") or "33")
IN_DOUBT_GIVE_UP_H = 6


class _Job(dict):
    """Saves the platform's upload id to the ledger the moment it exists."""
    def __init__(self, data, con):
        super().__init__(data)
        self._con = con

    def __setitem__(self, k, v):
        super().__setitem__(k, v)
        if k == "_external_ref" and v:
            db.set_external_ref(self._con, self["job_id"], v)


def fair_pick(jobs, per_account, limit):
    """Round-robin across accounts: everyone's oldest job first, then second..."""
    by_acct = OrderedDict()
    for j in jobs:
        lst = by_acct.setdefault(j["account_key"], [])
        if len(lst) < per_account:
            lst.append(j)
    picked, rnd = [], 0
    while len(picked) < limit:
        added = False
        for lst in by_acct.values():
            if rnd < len(lst) and len(picked) < limit:
                picked.append(lst[rnd])
                added = True
        if not added:
            break
        rnd += 1
    groups = OrderedDict()
    for j in picked:
        groups.setdefault(j["account_key"], []).append(j)
    return groups


def main() -> int:
    setup_logging()
    rid = run_id()
    cfg = sheets.load_config()
    con = db.connect()
    db.start_run(con, "publish", rid)
    deadline = sch.Deadline(BUDGET_MIN)
    accounts = {a["account_key"]: a for a in cfg["accounts"]}
    cats = {c["category_code"]: c for c in cfg["categories"]}

    db.recover_stale(con, rid)
    verify_in_doubt(con, accounts, rid)

    due = db.due_jobs(con, 2000)
    sched_platforms = sorted({sch.norm(s.get("platform")) for s in cfg["platform_specs"]
                              if sch.mode_of(s) == "scheduled"})
    hand = db.pending_handoffs(con, sched_platforms, 15) if sched_platforms else []
    seen, queue = set(), []
    for j in due + hand:                       # due posts first, then hand-offs
        if j["job_id"] not in seen:
            seen.add(j["job_id"])
            queue.append(j)
    groups = fair_pick(queue, PER_ACCOUNT, MAX_PER_RUN)
    LOG.info("%s job(s) due, %s Facebook hand-off(s) pending, %s account(s) this run",
             len(due), len(hand), len(groups))

    def work(account_key, jobs):
        wcon = db.connect()
        c = Counter()
        try:
            breaker = 0
            for job in jobs:
                if deadline.passed():
                    LOG.warning("time budget reached - %s left for the next run", account_key)
                    c["left"] += 1
                    continue
                if breaker >= 3:
                    LOG.warning("circuit breaker open for %s - skipping rest this run",
                                account_key)
                    continue
                r = publish_one(wcon, cfg, accounts, cats, job, rid)
                c[r] += 1
                breaker = breaker + 1 if r == "fail" else 0
        finally:
            wcon.close()
        return c

    res = sch.run_parallel(groups, work, WORKERS)
    tot = Counter()
    for c in res.values():
        tot.update(c)
    summary = (f"publish: {tot['ok']} ok, {tot['fail']} failed, {tot['skip']} skipped, "
               f"{tot['left']} left for next run")
    LOG.info(summary)
    tiktok_source.export_status(con)          # data/export/tiktok/<category>.csv
    db.end_run(con, rid, "ok" if tot["fail"] == 0 else "partial", summary)
    con.close()
    return 0


def publish_one(con, cfg, accounts, cats, job, rid) -> str:
    acct = accounts.get(job["account_key"])
    if not acct:
        db.skip(con, job["job_id"], rid, "account row no longer in Cockpit")
        return "skip"
    why = [w for w in sch.account_problems(acct)]
    if why:
        db.skip(con, job["job_id"], rid, "account not usable: " + "; ".join(why))
        return "skip"
    platform = sch.norm(job["platform"])
    spec = sch.spec_for(cfg, platform)
    mode = sch.mode_of(spec)
    if mode == "off":
        db.skip(con, job["job_id"], rid, "platform disabled")
        return "skip"

    cat = cats.get(job.get("category_code")) or {}
    tz = sch.effective_tz(acct, cat)[0] or sch.zone("UTC")
    slot = parse_iso(job["slot_at_utc"])
    cap = sch.to_int(acct.get("daily_cap"), 0) or 999
    start, end = sch.local_day_bounds(tz, slot.astimezone(tz).date())
    if db.published_for_day(con, job["account_key"], start, end, job["job_id"]) >= cap:
        db.skip(con, job["job_id"], rid,
                f"daily_cap {cap} already reached for {slot.astimezone(tz):%Y-%m-%d}")
        return "skip"

    publish_at = None
    if mode == "scheduled" and slot > now_utc() + timedelta(minutes=15):
        publish_at = slot                      # hand to Facebook for the exact time

    item = dict(con.execute("SELECT * FROM content WHERE content_id=?",
                            (job["content_id"],)).fetchone())
    if dry_run():
        LOG.info("[DRY] would %s %s -> %s", "schedule" if publish_at else "publish",
                 item["filename"], job["account_key"])
        return "dry"
    if not db.claim(con, job["job_id"], rid):
        LOG.info("job %s already claimed elsewhere", job["job_id"])
        return "dry"

    job = _Job(job, con)
    job["attempts"] = con.execute("SELECT attempts FROM jobs WHERE job_id=?",
                                  (job["job_id"],)).fetchone()[0]
    path = stage_key = None
    try:
        path = sources.download(con, item, tag=str(job["job_id"]))
        meta = mediautil.probe(path) if item["content_type"] == "video" else {}
        why = mediautil.fits(spec, meta, path.stat().st_size, item["content_type"])
        if why:
            db.skip(con, job["job_id"], rid, f"media unsuitable: {why}")
            return "skip"
        text = for_platform(platform, item, spec)
        pub = get_publisher(platform)
        kwargs = {"publish_at": publish_at}
        if platform == "instagram":            # the only platform needing a URL
            stage_key = staging.key_for(job["job_id"], item["content_id"], path.suffix)
            kwargs["staged_url"] = staging.put(path, stage_key)
        res = pub.publish(job, item, acct, text, path, spec, **kwargs)
        db.mark_published(con, job["job_id"], res.post_id, rid)
        LOG.info("OK %s -> %s (%s)", item["filename"], job["account_key"], res.detail)
        return "ok"
    except ApiError as e:
        if e.klass == "TRANSIENT" and e.status is None and job.get("_external_ref"):
            db.mark_in_doubt(con, job["job_id"], rid, str(e))
        else:
            db.mark_failed(con, job, e.klass, str(e), rid)
        LOG.error("FAIL %s -> %s: %s", item["filename"], job["account_key"], e)
        return "fail"
    except Exception as e:                     # never let one job kill the run
        db.mark_failed(con, job, "UNKNOWN", repr(e), rid)
        LOG.exception("unexpected error on job %s", job["job_id"])
        return "fail"
    finally:
        if stage_key:
            staging.delete(stage_key)
        if path and path.exists():
            path.unlink(missing_ok=True)


def verify_in_doubt(con, accounts, rid):
    for job in db.in_doubt_jobs(con):
        acct = accounts.get(job["account_key"])
        if not acct:
            db.skip(con, job["job_id"], rid, "account gone")
            continue
        pub = get_publisher(sch.norm(job["platform"]))
        try:
            found = pub.verify(job, acct)
        except Exception as e:
            age_h = (now_utc() - parse_iso(job["updated_at_utc"])).total_seconds() / 3600
            if age_h >= IN_DOUBT_GIVE_UP_H:
                db.to_review(con, job["job_id"], rid, "UNKNOWN",
                             f"could not confirm whether it posted ({e}) - check the "
                             f"account and mark it yourself")
            else:
                LOG.warning("verify failed for job %s (%s) - will ask again next run",
                            job["job_id"], e)
            continue
        if found:
            LOG.info("IN_DOUBT job %s was actually published (%s)", job["job_id"], found)
            db.mark_published(con, job["job_id"], found, rid)
        else:
            LOG.info("IN_DOUBT job %s not found on platform - queueing retry",
                     job["job_id"])
            db.mark_failed(con, job, "TRANSIENT", "verified not published", rid)


if __name__ == "__main__":
    sys.exit(main())
