"""The ledger. Every state transition in the system goes through this file.

SCHEDULING FIX version. Same tables, same columns, no migration needed.
Changed: pick_content() never re-picks content that already has a job.
Added:   jobs_between(), published_for_day(), pending_handoffs(), to_review().
TIKTOK LINKS update: pick_content(..., source="drive"|"tiktok"|"both").
v2: TikTok-only categories follow the links file order (top newest, bottom oldest);
    pick_order also accepts older/newer; links removed from the file are not picked.
Page 24: new table asset_items + extra indexes (speed), pick_content() leaves photo /
    carousel / story assets to their own lanes, defer() for "try again later".
"""
import pathlib, sqlite3
from .util import LOG, iso, now_utc, parse_iso, backoff_seconds, MAX_ATTEMPTS, redact
from datetime import timedelta

DB_PATH = pathlib.Path("data/state.db")

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA foreign_keys=ON;
CREATE TABLE IF NOT EXISTS content (
  content_id TEXT PRIMARY KEY, category_code TEXT NOT NULL, filename TEXT NOT NULL,
  content_type TEXT NOT NULL, mime TEXT, size_bytes INTEGER, duration_s REAL,
  width INTEGER, height INTEGER, md5 TEXT, caption TEXT, title TEXT, hashtags TEXT,
  link TEXT, caption_source TEXT, state TEXT NOT NULL, duplicate_of TEXT,
  times_used INTEGER NOT NULL DEFAULT 0, last_used_at TEXT,
  first_seen_at TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_content_pick ON content(category_code,state,first_seen_at);
CREATE INDEX IF NOT EXISTS ix_content_md5 ON content(category_code,md5);
CREATE TABLE IF NOT EXISTS jobs (
  job_id INTEGER PRIMARY KEY AUTOINCREMENT, idempotency_key TEXT NOT NULL UNIQUE,
  content_id TEXT NOT NULL REFERENCES content(content_id), account_key TEXT NOT NULL,
  platform TEXT NOT NULL, slot_at_utc TEXT NOT NULL, state TEXT NOT NULL,
  attempts INTEGER NOT NULL DEFAULT 0, next_attempt_utc TEXT, claimed_by_run TEXT,
  claimed_at_utc TEXT, external_ref TEXT, platform_post_id TEXT, published_at_utc TEXT,
  last_error TEXT, last_error_class TEXT, created_at_utc TEXT NOT NULL,
  updated_at_utc TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_jobs_due ON jobs(state,slot_at_utc);
CREATE INDEX IF NOT EXISTS ix_jobs_acct ON jobs(account_key,published_at_utc);
CREATE INDEX IF NOT EXISTS ix_jobs_acct_slot ON jobs(account_key,slot_at_utc);
CREATE INDEX IF NOT EXISTS ix_jobs_content ON jobs(content_id);
CREATE UNIQUE INDEX IF NOT EXISTS ux_jobs_content_account ON jobs(content_id,account_key);
CREATE TABLE IF NOT EXISTS job_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT, job_id INTEGER NOT NULL, at_utc TEXT NOT NULL,
  from_state TEXT, to_state TEXT NOT NULL, run_id TEXT, detail TEXT);
CREATE TABLE IF NOT EXISTS runs (
  run_id TEXT PRIMARY KEY, kind TEXT NOT NULL, started_utc TEXT NOT NULL,
  ended_utc TEXT, status TEXT, summary TEXT);
CREATE TABLE IF NOT EXISTS asset_items (
  content_id TEXT PRIMARY KEY, category_code TEXT NOT NULL, kind TEXT NOT NULL,
  name TEXT NOT NULL, folder TEXT, n_files INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL, note TEXT, files_json TEXT, newest_utc TEXT, seen_utc TEXT);
CREATE INDEX IF NOT EXISTS ix_asset_cat ON asset_items(category_code, kind, status);
CREATE INDEX IF NOT EXISTS ix_content_cat_type ON content(category_code, content_type, state);
CREATE INDEX IF NOT EXISTS ix_events_job ON job_events(job_id);
CREATE INDEX IF NOT EXISTS ix_events_at ON job_events(at_utc);
CREATE INDEX IF NOT EXISTS ix_jobs_acct_state ON jobs(account_key, state, slot_at_utc);
CREATE INDEX IF NOT EXISTS ix_jobs_created ON jobs(created_at_utc);
CREATE INDEX IF NOT EXISTS ix_runs_kind ON runs(kind, started_utc);
"""

TERMINAL = ("PUBLISHED", "MANUAL_REVIEW", "SKIPPED", "CANCELLED")


def connect() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=60, isolation_level=None,
                          check_same_thread=False)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA busy_timeout=60000")
    con.executescript(SCHEMA)
    from . import tiktok_source                  # TikTok link tables (no-op if present)
    tiktok_source.ensure_table(con)
    return con


def start_run(con, kind, rid):
    con.execute("INSERT OR REPLACE INTO runs(run_id,kind,started_utc) VALUES(?,?,?)",
                (rid, kind, iso(now_utc())))


def end_run(con, rid, status, summary=""):
    con.execute("UPDATE runs SET ended_utc=?,status=?,summary=? WHERE run_id=?",
                (iso(now_utc()), status, summary[:2000], rid))


def upsert_content(con, row: dict):
    now = iso(now_utc())
    cur = con.execute("SELECT content_id FROM content WHERE content_id=?",
                      (row["content_id"],))
    if cur.fetchone():
        con.execute("""UPDATE content SET filename=?,caption=?,title=?,hashtags=?,link=?,
            caption_source=?,state=?,duplicate_of=?,mime=?,size_bytes=?,md5=?,
            content_type=?,updated_at=? WHERE content_id=?""",
            (row["filename"], row["caption"], row["title"], row["hashtags"], row["link"],
             row["caption_source"], row["state"], row.get("duplicate_of"), row.get("mime"),
             row.get("size_bytes"), row.get("md5"), row["content_type"], now,
             row["content_id"]))
        return "updated"
    con.execute("""INSERT INTO content(content_id,category_code,filename,content_type,mime,
        size_bytes,md5,caption,title,hashtags,link,caption_source,state,duplicate_of,
        first_seen_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (row["content_id"], row["category_code"], row["filename"], row["content_type"],
         row.get("mime"), row.get("size_bytes"), row.get("md5"), row["caption"],
         row["title"], row["hashtags"], row["link"], row["caption_source"], row["state"],
         row.get("duplicate_of"), now, now))
    return "inserted"


def pick_content(con, category, order, limit, allow_types, recycle_days=0,
                 source="both"):
    """FIX: an item that already has ANY job is never picked again as 'new'.
    The old version only looked at times_used, so items that were planned but not
    yet published (or that failed everywhere) were picked again every day, the new
    jobs were blocked as duplicates, and those slots were silently lost."""
    if int(limit) <= 0:
        return []
    o = str(order or "oldest").strip().lower()
    o = {"old": "oldest", "older": "oldest", "new": "newest", "newer": "newest",
         "latest": "newest", "rand": "random"}.get(o, o)
    order_sql = {"oldest": "first_seen_at ASC, filename ASC",
                 "newest": "first_seen_at DESC, filename ASC",
                 "random": "RANDOM()"}.get(o, "first_seen_at ASC, filename ASC")
    types = ",".join("?" * len(allow_types))
    fresh = ("(times_used = 0 AND NOT EXISTS "
             "(SELECT 1 FROM jobs j WHERE j.content_id = content.content_id))")
    used = fresh
    params = [category, *allow_types]
    if recycle_days and int(recycle_days) > 0:
        cutoff = iso(now_utc() - timedelta(days=int(recycle_days)))
        used = f"({fresh} OR (times_used > 0 AND last_used_at < ?))"
        params.append(cutoff)
    src = str(source or "both").strip().lower()
    # TikTok items are only picked while their link is still in the links file
    live_tt = ("(substr(content_id,1,7)!='tiktok_' OR EXISTS (SELECT 1 FROM tiktok_sources "
               "ts WHERE ts.content_id=content.content_id AND COALESCE(ts.in_file,1)=1))")
    where_src = (f"AND {live_tt} AND content_id NOT IN (SELECT content_id FROM asset_items "
                 f"WHERE kind IN ('single','carousel','story')) ")
    if src == "tiktok":
        where_src += "AND substr(content_id,1,7)='tiktok_' "
        # links-file order: top = newest, bottom = oldest
        pos = ("(SELECT ts.position FROM tiktok_sources ts "
               "WHERE ts.content_id=content.content_id)")
        order_sql = {"oldest": f"{pos} DESC, first_seen_at ASC",
                     "newest": f"{pos} ASC, first_seen_at DESC",
                     "random": "RANDOM()"}.get(o, f"{pos} DESC")
    elif src == "drive":
        where_src += "AND substr(content_id,1,7)!='tiktok_' "
    q = (f"SELECT * FROM content WHERE category_code=? AND state='READY' "
         f"AND content_type IN ({types}) AND {used} {where_src}"
         f"ORDER BY {order_sql} LIMIT ?")
    params.append(int(limit))
    return [dict(r) for r in con.execute(q, params).fetchall()]


def create_job(con, key, content_id, account_key, platform, slot_at_utc, rid):
    """Returns job_id, or None if this job already exists (duplicate blocked)."""
    now = iso(now_utc())
    try:
        cur = con.execute("""INSERT INTO jobs(idempotency_key,content_id,account_key,
            platform,slot_at_utc,state,created_at_utc,updated_at_utc)
            VALUES(?,?,?,?,?,'SCHEDULED',?,?)""",
            (key, content_id, account_key, platform, slot_at_utc, now, now))
        jid = cur.lastrowid
        _event(con, jid, None, "SCHEDULED", rid, "created by planner")
        return jid
    except sqlite3.IntegrityError as e:
        LOG.debug("duplicate job blocked (%s/%s): %s", content_id, account_key, e)
        return None


def jobs_between(con, account_key, start_utc, end_utc):
    """Every non-cancelled job of one account whose slot is inside [start, end)."""
    return [dict(r) for r in con.execute(
        """SELECT job_id, content_id, slot_at_utc, state FROM jobs
           WHERE account_key=? AND slot_at_utc>=? AND slot_at_utc<? AND state!='CANCELLED'
           ORDER BY slot_at_utc""", (account_key, iso(start_utc), iso(end_utc))).fetchall()]


def due_jobs(con, limit=200):
    now = iso(now_utc())
    return [dict(r) for r in con.execute(
        """SELECT j.*, c.category_code FROM jobs j JOIN content c USING(content_id)
           WHERE (j.state='SCHEDULED' AND j.slot_at_utc<=?)
              OR (j.state='RETRY_WAIT' AND COALESCE(j.next_attempt_utc,'')<=?)
           ORDER BY j.slot_at_utc ASC LIMIT ?""", (now, now, limit)).fetchall()]


def pending_handoffs(con, platforms, lead_minutes=15, limit=500):
    """Future SCHEDULED jobs on scheduled-mode platforms that the planner did not
    manage to hand to the platform yet (planner killed, timed out, or skipped)."""
    if not platforms:
        return []
    marks = ",".join("?" * len(platforms))
    soon = iso(now_utc() + timedelta(minutes=lead_minutes))
    return [dict(r) for r in con.execute(
        f"""SELECT j.*, c.category_code FROM jobs j JOIN content c USING(content_id)
            WHERE j.state='SCHEDULED' AND j.slot_at_utc>? AND j.platform IN ({marks})
            ORDER BY j.slot_at_utc ASC LIMIT ?""",
        (soon, *platforms, limit)).fetchall()]


def in_doubt_jobs(con, limit=50):
    return [dict(r) for r in con.execute(
        "SELECT * FROM jobs WHERE state='IN_DOUBT' ORDER BY job_id LIMIT ?",
        (limit,)).fetchall()]


def claim(con, job_id, rid) -> bool:
    """Atomic claim. False means somebody else already took it - do not publish."""
    now = iso(now_utc())
    cur = con.execute("""UPDATE jobs SET state='PUBLISHING',claimed_by_run=?,
        claimed_at_utc=?,attempts=attempts+1,updated_at_utc=?
        WHERE job_id=? AND state IN ('SCHEDULED','RETRY_WAIT')""",
        (rid, now, now, job_id))
    if cur.rowcount == 1:
        _event(con, job_id, None, "PUBLISHING", rid, "claimed")
        return True
    return False


def set_external_ref(con, job_id, ref):
    """Persisted BEFORE the irreversible publish call. This is what makes
    IN_DOUBT verification possible."""
    con.execute("UPDATE jobs SET external_ref=?,updated_at_utc=? WHERE job_id=?",
                (str(ref), iso(now_utc()), job_id))


def mark_published(con, job_id, post_id, rid):
    now = iso(now_utc())
    con.execute("""UPDATE jobs SET state='PUBLISHED',platform_post_id=?,published_at_utc=?,
        last_error=NULL,updated_at_utc=? WHERE job_id=?""", (str(post_id), now, now, job_id))
    con.execute("""UPDATE content SET times_used=times_used+1,last_used_at=?
        WHERE content_id=(SELECT content_id FROM jobs WHERE job_id=?)""", (now, job_id))
    _event(con, job_id, "PUBLISHING", "PUBLISHED", rid, str(post_id))


def defer(con, job_id, until, reason, rid, future_slot=False):
    """Not now - try again at `until` (UTC datetime). No retry is used up.
    A post whose time is still in the future goes back to SCHEDULED (hand-off retried
    by the hourly run); otherwise it waits in RETRY_WAIT."""
    now = iso(now_utc())
    state = "SCHEDULED" if future_slot else "RETRY_WAIT"
    con.execute("""UPDATE jobs SET state=?,next_attempt_utc=?,last_error=?,
        last_error_class='DEFERRED',attempts=MAX(0,attempts-1),updated_at_utc=?
        WHERE job_id=?""", (state, iso(until), redact(str(reason))[:400], now, job_id))
    _event(con, job_id, "PUBLISHING", state, rid, "deferred: " + str(reason)[:300])


def handle_defer(con, job_id, slot_iso, exc, rid):
    """Applies a flow.Defer: wait until exc.until, or give up (skip) when the post is
    already more than exc.give_up_after_h hours past its own time."""
    slot = parse_iso(slot_iso)
    g = getattr(exc, "give_up_after_h", None)
    if g and now_utc() > slot + timedelta(hours=g):
        skip(con, job_id, rid, f"gave up waiting ({g} h): {exc}")
        return "skip"
    defer(con, job_id, exc.until, str(exc), rid,
          future_slot=slot > now_utc() + timedelta(minutes=15))
    return "defer"


def mark_in_doubt(con, job_id, rid, detail=""):
    now = iso(now_utc())
    con.execute("UPDATE jobs SET state='IN_DOUBT',updated_at_utc=? WHERE job_id=?",
                (now, job_id))
    _event(con, job_id, "PUBLISHING", "IN_DOUBT", rid, detail[:500])


def mark_failed(con, job, klass, message, rid):
    """Decides retry vs manual review, based on the error class only."""
    now = iso(now_utc())
    attempts = job["attempts"]
    limit = MAX_ATTEMPTS.get(klass, 2)
    if attempts < limit:
        nxt = iso(now_utc() + timedelta(seconds=backoff_seconds(attempts, klass)))
        con.execute("""UPDATE jobs SET state='RETRY_WAIT',next_attempt_utc=?,last_error=?,
            last_error_class=?,updated_at_utc=? WHERE job_id=?""",
            (nxt, redact(message)[:900], klass, now, job["job_id"]))
        _event(con, job["job_id"], "PUBLISHING", "RETRY_WAIT", rid,
               f"{klass}: retry #{attempts + 1} at {nxt}")
        return "RETRY_WAIT"
    con.execute("""UPDATE jobs SET state='MANUAL_REVIEW',last_error=?,last_error_class=?,
        updated_at_utc=? WHERE job_id=?""", (redact(message)[:900], klass, now, job["job_id"]))
    _event(con, job["job_id"], "PUBLISHING", "MANUAL_REVIEW", rid, klass)
    return "MANUAL_REVIEW"


def to_review(con, job_id, rid, klass, message):
    """Straight to MANUAL_REVIEW (used when we cannot safely tell if it posted)."""
    con.execute("""UPDATE jobs SET state='MANUAL_REVIEW',last_error=?,last_error_class=?,
        updated_at_utc=? WHERE job_id=?""", (redact(message)[:900], klass, iso(now_utc()), job_id))
    _event(con, job_id, None, "MANUAL_REVIEW", rid, f"{klass}: {redact(message)[:300]}")


def skip(con, job_id, rid, why):
    con.execute("UPDATE jobs SET state='SKIPPED',last_error=?,updated_at_utc=? WHERE job_id=?",
                (redact(why)[:400], iso(now_utc()), job_id))
    _event(con, job_id, None, "SKIPPED", rid, redact(why)[:400])


def recover_stale(con, rid, minutes=30):
    """A killed runner leaves jobs in PUBLISHING. Never assume they failed."""
    cutoff = iso(now_utc() - timedelta(minutes=minutes))
    rows = con.execute("SELECT job_id FROM jobs WHERE state='PUBLISHING' AND claimed_at_utc<?",
                       (cutoff,)).fetchall()
    for r in rows:
        mark_in_doubt(con, r["job_id"], rid, "stale claim recovered")
    if rows:
        LOG.warning("recovered %s stale PUBLISHING jobs -> IN_DOUBT", len(rows))
    return len(rows)


def published_today(con, account_key) -> int:
    """Kept for older scripts. New code uses published_for_day()."""
    today = now_utc().strftime("%Y-%m-%d")
    return con.execute("""SELECT COUNT(*) FROM jobs WHERE account_key=?
        AND state='PUBLISHED' AND substr(published_at_utc,1,10)=?""",
        (account_key, today)).fetchone()[0]


def published_for_day(con, account_key, start_utc, end_utc, exclude_job=None) -> int:
    """FIX: the daily cap is counted per LOCAL day of the account (by the day each
    post belongs to), not per UTC day. Late posts can no longer eat tomorrow's cap."""
    return con.execute("""SELECT COUNT(*) FROM jobs WHERE account_key=? AND state='PUBLISHED'
        AND slot_at_utc>=? AND slot_at_utc<? AND job_id!=?""",
        (account_key, iso(start_utc), iso(end_utc), exclude_job or -1)).fetchone()[0]


def published_for_day_multi(con, keys, start_utc, end_utc, exclude_job=None) -> int:
    """Posts of ALL types (video + photo + carousel + story lanes) one account made in a
    local day. Used for the optional daily_cap_total."""
    marks = ",".join("?" * len(keys))
    return con.execute(f"""SELECT COUNT(*) FROM jobs WHERE account_key IN ({marks})
        AND state='PUBLISHED' AND slot_at_utc>=? AND slot_at_utc<? AND job_id!=?""",
        (*keys, iso(start_utc), iso(end_utc), exclude_job or -1)).fetchone()[0]


def _event(con, job_id, frm, to, rid, detail=""):
    con.execute("""INSERT INTO job_events(job_id,at_utc,from_state,to_state,run_id,detail)
        VALUES(?,?,?,?,?,?)""", (job_id, iso(now_utc()), frm, to, rid, redact(detail)))
