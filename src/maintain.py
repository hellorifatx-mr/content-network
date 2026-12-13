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
from .lib.util import LOG, iso, now_utc, setup_logging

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


def run():
    p = db.DB_PATH
    before = p.stat().st_size / 1e6 if p.exists() else 0
    con = db.connect()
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


def backup():
    """Consistent copy of the ledger -> gzip -> R2 key backup/state-YYYYMMDD.db.gz"""
    from .lib import staging
    p = db.DB_PATH
    if not p.exists():
        print("no ledger to back up")
        return 0
    key = f"backup/state-{now_utc():%Y%m%d}.db.gz"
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
            day = o["Key"].rsplit("-", 1)[-1][:8]
            if day.isdigit() and day < old:
                cli.delete_object(Bucket=staging.BUCKET, Key=o["Key"])
    print(f"backup saved as {key} ({size_mb:.1f} MB compressed)")
    return 0


def main(argv=None) -> int:
    setup_logging()
    a = (argv if argv is not None else sys.argv[1:]) or ["run"]
    if a[0] == "backup":
        return backup()
    return run()


if __name__ == "__main__":
    sys.exit(main())
