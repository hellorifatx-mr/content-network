"""Content reset support (NEW FILE, Page 23). Used by src/reset.py and plan.py.

Tables (created automatically, nothing else changes):
  jobs_archive   : old jobs moved out of the way by a reset (kept, so a reset can
                   be undone and history is never lost)
  resets         : one row per reset - what was done, when, and if it was undone
  account_replay : accounts that are re-posting their category's library
"""
from .util import LOG, iso, now_utc

JOB_COLS = ["job_id", "idempotency_key", "content_id", "account_key", "platform",
            "slot_at_utc", "state", "attempts", "next_attempt_utc", "claimed_by_run",
            "claimed_at_utc", "external_ref", "platform_post_id", "published_at_utc",
            "last_error", "last_error_class", "created_at_utc", "updated_at_utc"]

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs_archive (
  job_id INTEGER, idempotency_key TEXT, content_id TEXT, account_key TEXT, platform TEXT,
  slot_at_utc TEXT, state TEXT, attempts INTEGER, next_attempt_utc TEXT,
  claimed_by_run TEXT, claimed_at_utc TEXT, external_ref TEXT, platform_post_id TEXT,
  published_at_utc TEXT, last_error TEXT, last_error_class TEXT, created_at_utc TEXT,
  updated_at_utc TEXT, reset_id TEXT NOT NULL, archived_at_utc TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS ix_jarch_content ON jobs_archive(content_id);
CREATE INDEX IF NOT EXISTS ix_jarch_reset ON jobs_archive(reset_id);
CREATE TABLE IF NOT EXISTS resets (
  reset_id TEXT PRIMARY KEY, at_utc TEXT NOT NULL, category_code TEXT NOT NULL,
  account_key TEXT, jobs_archived INTEGER, content_reset INTEGER,
  undone_at_utc TEXT, note TEXT);
CREATE TABLE IF NOT EXISTS account_replay (
  account_key TEXT PRIMARY KEY, category_code TEXT NOT NULL, started_utc TEXT NOT NULL,
  reset_id TEXT);
"""

_ORDER_ALIASES = {"old": "oldest", "older": "oldest", "new": "newest", "newer": "newest",
                  "latest": "newest", "rand": "random"}


def ensure(con):
    con.executescript(SCHEMA)


def active(con, account_key):
    ensure(con)
    r = con.execute("SELECT * FROM account_replay WHERE account_key=?",
                    (account_key,)).fetchone()
    return dict(r) if r else None


def finish(con, account_key):
    con.execute("DELETE FROM account_replay WHERE account_key=?", (account_key,))
    LOG.info("replay finished for %s - it now follows the normal posting order",
             account_key)


def pick(con, category, account_key, order, types, source, limit, exclude=()):
    """Content of this category that THIS account has not posted (yet), from the
    library that existed when the reset was made, in the category's pick_order."""
    if int(limit) <= 0:
        return []
    rp = active(con, account_key)
    if not rp:
        return []
    o = _ORDER_ALIASES.get(str(order or "oldest").strip().lower(),
                           str(order or "oldest").strip().lower())
    order_sql = {"oldest": "first_seen_at ASC, filename ASC",
                 "newest": "first_seen_at DESC, filename ASC",
                 "random": "RANDOM()"}.get(o, "first_seen_at ASC, filename ASC")
    src = str(source or "both").strip().lower()
    where_src = ("AND (substr(content_id,1,7)!='tiktok_' OR EXISTS (SELECT 1 FROM "
                 "tiktok_sources ts WHERE ts.content_id=content.content_id AND "
                 "COALESCE(ts.in_file,1)=1)) ")
    if src == "tiktok":
        where_src += "AND substr(content_id,1,7)='tiktok_' "
        pos = ("(SELECT ts.position FROM tiktok_sources ts "
               "WHERE ts.content_id=content.content_id)")
        order_sql = {"oldest": f"{pos} DESC, first_seen_at ASC",
                     "newest": f"{pos} ASC, first_seen_at DESC",
                     "random": "RANDOM()"}.get(o, f"{pos} DESC")
    elif src == "drive":
        where_src += "AND substr(content_id,1,7)!='tiktok_' "
    ex = list(exclude)
    ex_sql = f"AND content_id NOT IN ({','.join('?' * len(ex))}) " if ex else ""
    marks = ",".join("?" * len(types))
    q = (f"""SELECT * FROM content WHERE category_code=? AND state='READY'
        AND content_type IN ({marks}) {where_src} {ex_sql}
        AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.content_id=content.content_id
                        AND j.account_key=?)
        AND (EXISTS (SELECT 1 FROM jobs j2 WHERE j2.content_id=content.content_id
                     AND j2.created_at_utc<?)
             OR EXISTS (SELECT 1 FROM jobs_archive a WHERE a.content_id=content.content_id
                        AND a.created_at_utc<?))
        ORDER BY {order_sql} LIMIT ?""")
    params = [category, *types, *ex, account_key, rp["started_utc"], rp["started_utc"],
              int(limit)]
    return [dict(r) for r in con.execute(q, params).fetchall()]


def archive_jobs(con, where_sql, params, reset_id):
    """Moves matching jobs into jobs_archive. Returns how many moved.
    (call replay.ensure() first - not inside a transaction)"""
    cols = ",".join(JOB_COLS)
    now = iso(now_utc())
    n = con.execute(f"SELECT COUNT(*) FROM jobs WHERE {where_sql}", params).fetchone()[0]
    if n:
        con.execute(f"INSERT INTO jobs_archive({cols},reset_id,archived_at_utc) "
                    f"SELECT {cols},?,? FROM jobs WHERE {where_sql}",
                    [reset_id, now, *params])
        con.execute(f"DELETE FROM jobs WHERE {where_sql}", params)
    return n


def recount_usage(con, content_ids):
    """times_used = how many PUBLISHED jobs the item still has."""
    for cid in content_ids:
        con.execute("""UPDATE content SET times_used=(SELECT COUNT(*) FROM jobs
            WHERE jobs.content_id=content.content_id AND jobs.state='PUBLISHED'),
            last_used_at=(SELECT MAX(COALESCE(published_at_utc, slot_at_utc)) FROM jobs
            WHERE jobs.content_id=content.content_id AND jobs.state='PUBLISHED')
            WHERE content_id=?""", (cid,))
