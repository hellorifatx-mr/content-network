"""READ-ONLY health check for scheduling + publishing (Facebook + Instagram focus).

Posts nothing, changes nothing, commits nothing. Prints a report and saves it to
diagnose.txt. Run it from Actions -> diagnose -> Run workflow.
  DIAG_DAYS = how many past local days to check per account (default 7)
  DIAG_LIVE = true also asks Facebook/Instagram about each account (default false)
"""
import os, sys
from collections import Counter, defaultdict
from datetime import timedelta
from ..lib import db, sheets, schedule as sch
from ..lib.util import LOG, ApiError, env, http, iso, now_utc, parse_iso, setup_logging

GRAPH = "https://graph.facebook.com/v21.0"
NL = chr(10)
OUT = []


def say(line=""):
    OUT.append(str(line))
    print(line)


def head(title):
    say()
    say("=" * 78)
    say(title)
    say("=" * 78)


def main() -> int:
    setup_logging()
    days = sch.to_int(os.environ.get("DIAG_DAYS"), 7)
    live = sch.norm(os.environ.get("DIAG_LIVE")) == "true"
    cfg = sheets.load_config()
    con = db.connect()
    now = now_utc()
    cats = {c["category_code"]: c for c in cfg["categories"]}
    causes = []

    say(f"DIAGNOSE  {now:%Y-%m-%d %H:%M} UTC   (last {days} local days, live={live})")

    # ------------------------------------------------------------ 1. config
    head("1. COCKPIT CHECK - is every account actually being used?")
    for c in cfg["categories"]:
        code = c["category_code"]
        tz, err = sch.category_tz(c)
        hours, bad = sch.parse_hours(c.get("post_hours"))
        flag = "" if sheets.truthy(c.get("enabled")) else "  [DISABLED]"
        say(f"category {code}{flag}: timezone={c.get('timezone') or 'UTC'} "
            f"posts_per_day={c.get('posts_per_day')} post_hours='{c.get('post_hours')}' "
            f"platforms='{c.get('platforms')}'")
        if err:
            say(f"   !! {err}  -> this category plans NOTHING")
            causes.append(f"{code}: invalid timezone (category is skipped)")
        if bad:
            say(f"   !! post_hours has invalid values {bad}")
        n = sch.to_int(c.get("posts_per_day"), 0)
        if hours and len(hours) < n:
            say(f"   !! posts_per_day={n} but only {len(hours)} hour(s) listed")
            causes.append(f"{code}: fewer post_hours than posts_per_day")
    say()
    for a in cfg["accounts"]:
        p = sch.norm(a.get("platform"))
        if p not in ("facebook", "instagram"):
            continue
        key = a.get("account_key")
        cat = cats.get(a.get("category_code")) or next(
            (c for k, c in cats.items() if sch.norm(k) == sch.norm(a.get("category_code"))), None)
        why = sch.account_problems(a)
        if not cat:
            why.append(f"category_code '{a.get('category_code')}' does not exist in categories")
        else:
            wanted = [sch.norm(x) for x in (cat.get("platforms") or "").split(",")]
            if p not in wanted:
                why.append(f"'{p}' is not in category platforms '{cat.get('platforms')}'")
            if not sheets.truthy(cat.get("enabled")):
                why.append("its category is disabled")
        tz, label, warn = sch.effective_tz(a, cat or {})
        hours, hw = sch.effective_hours(a, cat or {})
        cap = sch.to_int(a.get("daily_cap"), 0)
        ppd = sch.to_int((cat or {}).get("posts_per_day"), 0)
        times = ",".join(f"{h:02d}:{m:02d}" for h, m in hours)
        status = "USED" if not why else "NOT USED"
        say(f"{status:<8} {key:<28} {p:<9} tz={label:<18} times={times or '-'} "
            f"cap={cap or '-'}")
        for w in why:
            say(f"           !! {w}")
            causes.append(f"{key}: not used - {w}")
        if warn:
            say(f"           !! {warn}")
        for w in hw:
            say(f"           !! {w}")
        if cap and ppd and cap < ppd:
            say(f"           !! daily_cap {cap} is lower than posts_per_day {ppd}")
            causes.append(f"{key}: daily_cap {cap} < posts_per_day {ppd}")

    # ------------------------------------------------------------ 2. per day
    head("2. PER ACCOUNT, PER LOCAL DAY  (planned / published / failed / skipped / waiting)")
    say("published times are LOCAL hh:mm when the post went out "
        "(Facebook = the scheduled time)")
    for a in cfg["accounts"]:
        p = sch.norm(a.get("platform"))
        if p not in ("facebook", "instagram"):
            continue
        key = a["account_key"]
        cat = cats.get(a.get("category_code")) or {}
        tz = sch.effective_tz(a, cat)[0] or sch.zone("UTC")
        expected = len(sch.effective_hours(a, cat)[0])
        say()
        say(f"{key} ({p}) expected {expected}/day")
        short_days = 0
        for back in range(days - 1, -1, -1):
            d = now.astimezone(tz).date() - timedelta(days=back)
            start, end = sch.local_day_bounds(tz, d)
            rows = db.jobs_between(con, key, start, end)
            full = [dict(r) for r in con.execute(
                """SELECT state, slot_at_utc, published_at_utc, last_error_class FROM jobs
                   WHERE account_key=? AND slot_at_utc>=? AND slot_at_utc<?""",
                (key, iso(start), iso(end))).fetchall()]
            st = Counter(r["state"] for r in full)
            times = []
            for r in full:
                if r["state"] == "PUBLISHED":
                    t = r["slot_at_utc"] if p == "facebook" else (r["published_at_utc"]
                                                                 or r["slot_at_utc"])
                    times.append(parse_iso(t).astimezone(tz).strftime("%H:%M"))
            waiting = st["SCHEDULED"] + st["RETRY_WAIT"] + st["IN_DOUBT"] + st["PUBLISHING"]
            mark = ""
            if back > 0 and st["PUBLISHED"] < expected:
                mark = "   <-- SHORT"
                short_days += 1
            say(f"   {d}  plan {len(rows)}  pub {st['PUBLISHED']}  fail "
                f"{st['MANUAL_REVIEW']}  skip {st['SKIPPED']}  wait {waiting}  "
                f"[{' '.join(sorted(times))}]{mark}")
        if short_days:
            causes.append(f"{key}: short on {short_days} of the last {days - 1} full days")

    # ------------------------------------------------------------ 3. errors
    head("3. WHAT WENT WRONG  (failed / skipped / retrying jobs, grouped)")
    since = iso(now - timedelta(days=days))
    grp = defaultdict(list)
    for r in con.execute(
            """SELECT j.job_id, j.account_key, j.platform, j.state, j.last_error_class,
                      COALESCE(j.last_error,'') err, j.slot_at_utc, c.filename
               FROM jobs j JOIN content c USING(content_id)
               WHERE j.slot_at_utc>=? AND j.state IN
                     ('MANUAL_REVIEW','SKIPPED','RETRY_WAIT','IN_DOUBT')
               ORDER BY j.slot_at_utc DESC""", (since,)).fetchall():
        grp[(r["account_key"], r["state"], r["last_error_class"] or "",
             r["err"][:150])].append(r)
    if not grp:
        say("none")
    for (key, state, klass, err), rows in sorted(grp.items(), key=lambda x: -len(x[1])):
        say(f"{len(rows):>3} x {key} {state} [{klass}] {err}")
        say(f"        e.g. job #{rows[0]['job_id']} {rows[0]['filename']} "
            f"slot {rows[0]['slot_at_utc']}")
        if len(rows) >= 2 and state in ("MANUAL_REVIEW", "SKIPPED"):
            causes.append(f"{key}: {len(rows)} x {state} [{klass}] {err[:90]}")

    # ------------------------------------------------------------ 4. stuck
    head("4. STUCK / LATE JOBS")
    late = con.execute("""SELECT account_key, COUNT(*) n, MIN(slot_at_utc) oldest FROM jobs
        WHERE state='SCHEDULED' AND slot_at_utc<? GROUP BY account_key ORDER BY n DESC""",
        (iso(now - timedelta(hours=2)),)).fetchall()
    for r in late:
        say(f"{r['account_key']}: {r['n']} post(s) more than 2h late, oldest slot {r['oldest']}")
        causes.append(f"{r['account_key']}: {r['n']} overdue posts not published yet "
                      f"(publish runs too slow / cancelled / budget)")
    for state in ("PUBLISHING", "IN_DOUBT"):
        n = con.execute("SELECT COUNT(*) FROM jobs WHERE state=?", (state,)).fetchone()[0]
        say(f"{state}: {n}")
    if not late:
        say("no overdue posts")

    # ------------------------------------------------------------ 5. stall bug
    head("5. CONTENT THAT THE OLD PLANNER KEPT RE-PICKING (the 'lost slot' bug)")
    stuck = con.execute("""SELECT c.category_code, COUNT(*) n FROM content c
        WHERE c.state='READY' AND c.times_used=0
          AND EXISTS (SELECT 1 FROM jobs j WHERE j.content_id=c.content_id)
          AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.content_id=c.content_id AND j.state IN
              ('SCHEDULED','RETRY_WAIT','PUBLISHING','IN_DOUBT','PUBLISHED'))
        GROUP BY c.category_code ORDER BY n DESC""").fetchall()
    if not stuck:
        say("none")
    for r in stuck:
        say(f"{r['category_code']}: {r['n']} item(s) have a job but were never published")
        causes.append(f"{r['category_code']}: {r['n']} items blocked the old planner "
                      f"(fixed by the new db.py)")

    # ------------------------------------------------------------ 6. runs
    head("6. WORKFLOW RUNS (last 3 days)")
    runs = con.execute("""SELECT kind, started_utc, ended_utc, status, summary FROM runs
        WHERE started_utc>=? ORDER BY started_utc""",
        (iso(now - timedelta(days=3)),)).fetchall()
    killed, longest, hours_seen = 0, 0, set()
    plans = []
    for r in runs:
        if r["kind"] == "publish":
            hours_seen.add(r["started_utc"][:13])
        if r["kind"] == "plan":
            plans.append(r["started_utc"])
        if not r["ended_utc"]:
            killed += 1
            say(f"KILLED / NEVER FINISHED: {r['kind']} started {r['started_utc']}")
            continue
        mins = (parse_iso(r["ended_utc"]) - parse_iso(r["started_utc"])).total_seconds() / 60
        longest = max(longest, mins)
        if r["kind"] != "publish" or mins > 20 or r["status"] != "ok":
            say(f"{r['kind']:<8} {r['started_utc']}  {mins:5.1f} min  {r['status']}  "
                f"{(r['summary'] or '')[:110]}")
    exp_hours = 72
    say(f"publish runs seen in 72h: {len(hours_seen)} of ~{exp_hours} hours; "
        f"longest run {longest:.0f} min; killed runs {killed}; plan runs {len(plans)}")
    if killed:
        causes.append(f"{killed} run(s) were killed before finishing (timeout)")
    if len(hours_seen) < exp_hours - 6 and runs:
        causes.append(f"only {len(hours_seen)} hourly publish runs in 72h "
                      f"(GitHub skipped/cancelled some)")
    if len(plans) < 3 and runs:
        causes.append(f"only {len(plans)} plan run(s) in 3 days - a missed plan = a "
                      f"missed day")

    # ------------------------------------------------------------ 7. runway
    head("7. CONTENT RUNWAY (fresh items never planned)")
    for r in con.execute("""SELECT category_code, COUNT(*) n FROM content c WHERE state='READY'
        AND times_used=0 AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.content_id=c.content_id)
        GROUP BY category_code ORDER BY n""").fetchall():
        c = cats.get(r["category_code"]) or {}
        ppd = max(1, sch.to_int(c.get("posts_per_day"), 1))
        say(f"{r['category_code']:<22} {r['n']:>5} items  (~{r['n'] // ppd} days)")
        if r["n"] < ppd * 3:
            causes.append(f"{r['category_code']}: almost out of content ({r['n']} items)")

    # ------------------------------------------------------------ 8. live
    if live:
        head("8. LIVE CHECK (asks Facebook / Instagram, posts nothing)")
        tok = env("META_SYSTEM_TOKEN")
        for a in cfg["accounts"]:
            p, key, pid = sch.norm(a.get("platform")), a.get("account_key"), a.get("platform_id")
            if p not in ("facebook", "instagram") or not pid:
                continue
            try:
                if p == "facebook":
                    j = http("GET", f"{GRAPH}/{pid}", params={"fields": "name,access_token",
                             "access_token": tok}, where="diag.fb", tries=1).json()
                    ok = "page token OK" if j.get("access_token") else "NO PAGE TOKEN"
                    say(f"{key}: Page '{j.get('name')}' - {ok}")
                    if not j.get("access_token"):
                        causes.append(f"{key}: system user has no token for this Page")
                    ptok = j.get("access_token") or tok
                    for r in con.execute("""SELECT platform_post_id, slot_at_utc FROM jobs
                            WHERE account_key=? AND state='PUBLISHED' AND platform_post_id
                            IS NOT NULL ORDER BY slot_at_utc DESC LIMIT 3""", (key,)):
                        try:
                            v = http("GET", f"{GRAPH}/{r['platform_post_id']}",
                                     params={"fields": "status", "access_token": ptok},
                                     where="diag.fb.post", tries=1).json()
                            say(f"     post {r['platform_post_id']} slot {r['slot_at_utc']}: "
                                f"{str(v.get('status', v))[:150]}")
                        except ApiError as e:
                            say(f"     post {r['platform_post_id']}: {str(e)[:150]}")
                else:
                    j = http("GET", f"{GRAPH}/{pid}", params={"fields": "username",
                             "access_token": tok}, where="diag.ig", tries=1).json()
                    q = http("GET", f"{GRAPH}/{pid}/content_publishing_limit",
                             params={"fields": "quota_usage,config", "access_token": tok},
                             where="diag.ig.quota", tries=1).json()
                    say(f"{key}: @{j.get('username')} quota {q.get('data')}")
            except ApiError as e:
                say(f"{key}: ERROR {str(e)[:200]}")
                causes.append(f"{key}: live check failed - {str(e)[:120]}")

    # ------------------------------------------------------------ summary
    head("LIKELY CAUSES (send this whole report if you want a second pair of eyes)")
    if not causes:
        say("nothing obvious - every account looks healthy")
    for c in dict.fromkeys(causes):
        say(f" - {c}")

    with open("diagnose.txt", "w", encoding="utf-8") as fh:
        fh.write(NL.join(OUT) + NL)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
