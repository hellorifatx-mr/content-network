"""Content reset (NEW FILE, Page 23). Run it from GitHub: Actions -> reset.

  CATEGORY reset : every account of ONE category starts that category's content
                   again from the beginning (pick_order). Other categories: untouched.
  ACCOUNT reset  : only ONE account (e.g. a replaced Instagram) re-posts the whole
                   library of its category, from the beginning. The other accounts of
                   the category (e.g. the Facebook page) keep going with new content.
                   When the account has caught up it joins the normal order again.

Safety rules (always):
  - preview first: nothing changes unless mode = reset AND confirm = RESET
  - only jobs whose time is already in the PAST are reset; anything planned for the
    future (incl. Facebook posts already scheduled at Facebook) is kept, so nothing
    is posted twice today or tomorrow
  - old jobs are moved to jobs_archive, never deleted -> undo with the reset id

  python -m src.reset --category 08-x                      (preview)
  python -m src.reset --category 08-x --apply              (category reset)
  python -m src.reset --category 08-x --account ig_new --apply
  python -m src.reset --category 08-x --only-failed --apply (retry failed/skipped only)
  python -m src.reset --undo R20261207-1530 --apply
  python -m src.reset --list
"""
import argparse, os, sys
from collections import Counter
import json, pathlib
from .lib import db, lanes, replay, stories, tiktok_source
from .lib.util import LOG, iso, now_utc, setup_logging

TERMINAL = ("PUBLISHED", "MANUAL_REVIEW", "SKIPPED", "CANCELLED")
FAILED_ONLY = ("MANUAL_REVIEW", "SKIPPED", "CANCELLED")

_report = []


def say(msg=""):
    print(msg, flush=True)
    _report.append(msg)


def _summary_file():
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(chr(10).join(["```"] + _report + ["```"]) + chr(10))


def _category(con, code):
    r = con.execute("SELECT category_code FROM content WHERE lower(category_code)=lower(?) "
                    "LIMIT 1", (code.strip(),)).fetchone()
    return r[0] if r else None


def do_list(con):
    replay.ensure(con)
    say("Last resets:")
    for r in con.execute("SELECT * FROM resets ORDER BY at_utc DESC LIMIT 30").fetchall():
        say(f"  {r['reset_id']}  {r['at_utc']}  category={r['category_code']}  "
            f"account={r['account_key'] or '-'}  jobs={r['jobs_archived']}  "
            f"{'UNDONE ' + r['undone_at_utc'] if r['undone_at_utc'] else ''}")
    say("Accounts re-posting their library now:")
    for r in con.execute("SELECT * FROM account_replay").fetchall():
        left = len(replay.pick(con, r["category_code"], r["account_key"], "oldest",
                               ["video", "image", "carousel"], "both", 100000))
        say(f"  {r['account_key']} ({r['category_code']}) since {r['started_utc']}: "
            f"about {left} item(s) still to re-post")


def do_reset(con, code_in, account, apply, only_failed):
    code = _category(con, code_in)
    if not code:
        known = [r[0] for r in con.execute(
            "SELECT DISTINCT category_code FROM content ORDER BY 1").fetchall()]
        say(f"ERROR: no content found for category '{code_in}'.")
        say("Known categories: " + ", ".join(known))
        return 2
    replay.ensure(con)
    now = iso(now_utc())
    states = FAILED_ONLY if only_failed else TERMINAL
    marks = ",".join("?" * len(states))
    where = (f"state IN ({marks}) AND slot_at_utc<? AND content_id IN "
             f"(SELECT content_id FROM content WHERE category_code=?)")
    params = [*states, now, code]
    keys, lane_exists = [], set()
    if account:
        keys = [account.strip()]
        if not keys[0].endswith(tuple(lanes.SUFFIX.values())):
            keys += [keys[0] + sfx for sfx in lanes.SUFFIX.values()]   # its hidden lanes too
        where += f" AND account_key IN ({','.join('?' * len(keys))})"
        params += keys
        try:                                         # which hidden lanes really exist now
            cfg = json.loads(pathlib.Path("config/snapshot.json").read_text(encoding="utf-8"))
            cfg = lanes.expand(stories.expand(cfg))
            lane_exists = {a["account_key"] for a in cfg.get("accounts", []) + cfg.get("lane_accounts", [])}
        except Exception:
            lane_exists = set()

    rows = con.execute(f"SELECT account_key, state, content_id FROM jobs WHERE {where}",
                       params).fetchall()
    by = Counter((r["account_key"], r["state"]) for r in rows)
    items = sorted({r["content_id"] for r in rows})
    kept = con.execute("""SELECT COUNT(*) FROM jobs WHERE slot_at_utc>=? AND content_id IN
        (SELECT content_id FROM content WHERE category_code=?)""" +
        (f" AND account_key IN ({','.join('?' * len(keys))})" if keys else ""),
        [now, code, *keys]).fetchone()[0]
    total = con.execute("SELECT COUNT(*) FROM content WHERE category_code=? AND "
                        "state='READY'", (code,)).fetchone()[0]

    kind = ("FAILED/SKIPPED-ONLY reset" if only_failed else
            "ACCOUNT reset" if account else "CATEGORY reset")
    say(f"{kind} for category {code}" + (f", account {keys[0]}" if account else ""))
    say(f"  ready items in this category : {total}")
    say(f"  past jobs to reset           : {len(rows)}")
    for (ak, st), n in sorted(by.items()):
        say(f"      {ak:<32} {st:<14} {n}")
    say(f"  items that become postable   : {len(items)}"
        + ("" if account else " (for every account of the category)"))
    say(f"  future jobs KEPT as planned  : {kept}")
    if account and not rows:
        say("  (this account has no past jobs - fine for a brand-new account: it will "
            "simply re-post the library)")
    if not apply:
        say("")
        say("PREVIEW ONLY - nothing was changed. Run again with mode = reset and "
            "confirm = RESET to do it.")
        return 0

    rid = "R" + now_utc().strftime("%Y%m%d-%H%M%S")
    n_ = 1
    while con.execute("SELECT 1 FROM resets WHERE reset_id=?", (rid,)).fetchone():
        n_ += 1                                   # two resets in the same second
        rid = "R" + now_utc().strftime("%Y%m%d-%H%M%S") + f"-{n_}"
    con.execute("BEGIN IMMEDIATE")
    try:
        n = replay.archive_jobs(con, where, params, rid)
        replay.recount_usage(con, items)
        if account and not only_failed:
            for k in keys:
                if k != keys[0] and k not in lane_exists:
                    continue                        # this account has no such lane
                con.execute("""INSERT OR REPLACE INTO account_replay(account_key,
                    category_code,started_utc,reset_id) VALUES(?,?,?,?)""",
                    (k, code, now, rid))
        elif not account and not only_failed:
            con.execute("DELETE FROM account_replay WHERE category_code=?", (code,))
        con.execute("""INSERT INTO resets(reset_id,at_utc,category_code,account_key,
            jobs_archived,content_reset,note) VALUES(?,?,?,?,?,?,?)""",
            (rid, now, code, keys[0] if keys else None, n, len(items), kind))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    say("")
    say(f"DONE. Reset id: {rid}  ({n} job(s) archived, {len(items)} item(s) postable "
        f"again). The next plan run uses them. Undo: mode = undo, reset_id = {rid}")
    return 0


def do_undo(con, rid, apply):
    replay.ensure(con)
    r = con.execute("SELECT * FROM resets WHERE reset_id=?", (rid,)).fetchone()
    if not r:
        say(f"ERROR: no reset with id {rid}. Use mode = list to see them.")
        return 2
    if r["undone_at_utc"]:
        say(f"{rid} was already undone at {r['undone_at_utc']}.")
        return 0
    rows = con.execute("SELECT * FROM jobs_archive WHERE reset_id=?", (rid,)).fetchall()
    clash = {x["job_id"] for x in rows if con.execute(
        "SELECT 1 FROM jobs WHERE content_id=? AND account_key=?",
        (x["content_id"], x["account_key"])).fetchone()}
    say(f"UNDO {rid}: {len(rows)} archived job(s) back, {len(clash)} cannot come back "
        f"because that item was already planned again for that account (kept as is).")
    if not apply:
        say("PREVIEW ONLY - run again with confirm = RESET to undo.")
        return 0
    cols = ",".join(replay.JOB_COLS)
    con.execute("BEGIN IMMEDIATE")
    try:
        for x in rows:
            if x["job_id"] in clash:
                continue
            con.execute(f"INSERT OR IGNORE INTO jobs({cols}) VALUES"
                        f"({','.join('?' * len(replay.JOB_COLS))})",
                        [x[c] for c in replay.JOB_COLS])
        con.execute("DELETE FROM jobs_archive WHERE reset_id=? AND job_id IN "
                    "(SELECT job_id FROM jobs)", (rid,))
        con.execute("DELETE FROM account_replay WHERE reset_id=?", (rid,))
        replay.recount_usage(con, sorted({x["content_id"] for x in rows}))
        con.execute("UPDATE resets SET undone_at_utc=? WHERE reset_id=?",
                    (iso(now_utc()), rid))
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    say("DONE - reset undone.")
    return 0


def main(argv=None) -> int:
    setup_logging()
    ap = argparse.ArgumentParser()
    ap.add_argument("--category", default="")
    ap.add_argument("--account", default="")
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--only-failed", action="store_true")
    ap.add_argument("--undo", default="")
    ap.add_argument("--list", action="store_true")
    a = ap.parse_args(argv)
    con = db.connect()
    try:
        if a.list:
            do_list(con)
            rc = 0
        elif a.undo:
            rc = do_undo(con, a.undo.strip(), a.apply)
        elif a.category.strip():
            rc = do_reset(con, a.category, a.account.strip(), a.apply, a.only_failed)
        else:
            say("ERROR: type a category_code (or use mode = list / undo).")
            rc = 2
        if a.apply and rc == 0:
            tiktok_source.export_status(con)   # status files show QUEUED again
    finally:
        _summary_file()
        con.close()
    return rc


if __name__ == "__main__":
    sys.exit(main())
