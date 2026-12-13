"""Keeps the system fast for years (NEW FILE, Page 24).

  python -m src.maintain run      weekly: archive old logs, compact + re-index the ledger
  python -m src.maintain backup   daily: compressed copy of the ledger to R2 (30 days kept)

What 'run' does:
  - job_events and runs older than KEEP_DAYS (60) are moved into small monthly files
    data/archive/events-YYYY-MM.csv.gz / runs-YYYY-MM.csv.gz and removed from the ledger
  - the ledger is compacted (VACUUM) and the planner's statistics refreshed
  - which post went to which account (the jobs table) is NEVER removed: it is what
    stops anything being posted twice.
"""
import csv, gzip, io, os, pathlib, sqlite3, sys, tempfile
from datetime import timedelta
from .lib import db
from .lib.util import LOG, iso, now_utc, redact, setup_logging

KEEP_DAYS = int(os.environ.get("KEEP_LOG_DAYS") or "60")
ARCHIVE = pathlib.Path("data/archive")
BACKUP_KEEP_DAYS = 30


def _archive(con, table, time_col, cutoff):
    cur = con.execute(f"SELECT * FROM {table} WHERE {time_col}<? ORDER BY {time_col}", (cutoff,))
    cols = [d[0] for d in cur.description]
    by_month = {}
    for r in cur.fetchall():
        by_month.setdefault(str(r[time_col])[:7], []).append(list(r))
    ARCHIVE.mkdir(parents=True, exist_ok=True)
    n = 0
    for month, rows in by_month.items():
        path = ARCHIVE / f"{table}-{month}.csv.gz"
        new = not path.exists()
        buf = io.StringIO()
        w = csv.writer(buf)
        if new:
            w.writerow(cols)
        w.writerows(rows)
        with gzip.open(path, "ab") as fh:              # appended members read as one file
            fh.write(buf.getvalue().encode("utf-8"))
        n += len(rows)
    if n:
        con.execute(f"DELETE FROM {table} WHERE {time_col}<?", (cutoff,))
    return n


_SCRUB_WORDS = ("token", "secret", "password", "bearer", "authorization", "api_key",
                "apikey", "signature", "EAA", "ya29.", "AIza", "key=", "-----BEGIN")


def scrub_old_errors(con) -> int:
    """The repo is public. Hide token-looking text in error messages saved BEFORE the
    redaction was added (jobs.last_error, jobs_archive.last_error, job_events.detail)."""
    total = 0
    have = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    for table, col in (("jobs", "last_error"), ("jobs_archive", "last_error"),
                       ("job_events", "detail")):
        if table not in have:
            continue
        like = " OR ".join(f"{col} LIKE ?" for _ in _SCRUB_WORDS)
        rows = con.execute(f"SELECT rowid, {col} FROM {table} WHERE {col} IS NOT NULL AND ({like})",
                           [f"%{w}%" for w in _SCRUB_WORDS]).fetchall()
        for rid, text in rows:
            new = redact(text)
            if new != text:
                con.execute(f"UPDATE {table} SET {col}=? WHERE rowid=?", (new, rid))
                total += 1
    return total


def run():
    p = db.DB_PATH
    before = p.stat().st_size / 1e6 if p.exists() else 0
    con = db.connect()
    cleaned = scrub_old_errors(con)
    if cleaned:
        print(f"maintain: hid token-like text in {cleaned} saved error message(s)")
    cutoff = iso(now_utc() - timedelta(days=KEEP_DAYS))
    ev = _archive(con, "job_events", "at_utc", cutoff)
    rn = _archive(con, "runs", "started_utc", cutoff)
    con.execute("PRAGMA wal_checkpoint(TRUNCATE)")
    con.execute("ANALYZE")
    con.close()
    c2 = sqlite3.connect(p, isolation_level=None)
    c2.execute("VACUUM")
    c2.close()
    after = p.stat().st_size / 1e6
    msg = (f"maintain: archived {ev} event rows and {rn} run rows older than {KEEP_DAYS} days; "
           f"ledger {before:.1f} MB -> {after:.1f} MB")
    print(msg)
    return 0


def _private_folder() -> str:
    """The R2 bucket can be public (Instagram needs that for the media). So the backups sit
    in a folder name nobody can guess: 32 letters made from your R2 secret key."""
    import hashlib, hmac
    secret = os.environ.get("R2_SECRET_ACCESS_KEY", "")
    if not secret:
        raise SystemExit("FATAL: R2_SECRET_ACCESS_KEY is needed to name the private backup folder")
    return hmac.new(secret.encode(), b"ledger-backup-folder-v1", hashlib.sha256).hexdigest()[:32]


def backup():
    """Consistent copy of the ledger -> gzip -> R2 key backup/state-YYYYMMDD.db.gz"""
    from .lib import staging
    p = db.DB_PATH
    if not p.exists():
        print("no ledger to back up")
        return 0
    key = f"backup/{_private_folder()}/state-{now_utc():%Y%m%d}.db.gz"
    with tempfile.TemporaryDirectory() as td:
        tmp = pathlib.Path(td) / "copy.db"
        src, dst = sqlite3.connect(p), sqlite3.connect(tmp)
        src.backup(dst)
        src.close()
        dst.close()
        gz = pathlib.Path(td) / "copy.db.gz"
        with open(tmp, "rb") as a, gzip.open(gz, "wb", compresslevel=6) as b:
            b.write(a.read())
        size_mb = gz.stat().st_size / 1e6
        cli = staging._client()
        cli.upload_file(str(gz), staging.BUCKET, key)
        old = (now_utc() - timedelta(days=BACKUP_KEEP_DAYS)).strftime("%Y%m%d")
        for o in cli.list_objects_v2(Bucket=staging.BUCKET, Prefix="backup/").get("Contents", []):
            if o["Key"].startswith("backup/state-"):      # old, guessable name: remove it now
                cli.delete_object(Bucket=staging.BUCKET, Key=o["Key"])
                continue
            day = o["Key"].rsplit("-", 1)[-1][:8]
            if day.isdigit() and day < old:
                cli.delete_object(Bucket=staging.BUCKET, Key=o["Key"])
    print(f"backup saved as backup/<private folder>/state-{now_utc():%Y%m%d}.db.gz "
          f"({size_mb:.1f} MB compressed)")   # folder name is not printed: logs are public
    return 0


def main(argv=None) -> int:
    setup_logging()
    a = (argv if argv is not None else sys.argv[1:]) or ["run"]
    if a[0] == "backup":
        return backup()
    return run()


if __name__ == "__main__":
    sys.exit(main())
