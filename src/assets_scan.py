"""Scan the asset library (NEW FILE, Page 24). Runs as a step of the nightly scan
workflow, after the normal Drive scan. Creates no jobs and posts nothing.
No ASSETS_ROOT_ID secret = does nothing."""
import sys
from .lib import assets, db, lanes, sheets, stories
from .lib.util import LOG, run_id, setup_logging


def main() -> int:
    setup_logging()
    rid = run_id()
    cfg = sheets.load_config()
    con = db.connect()
    db.start_run(con, "assets", rid)
    try:
        st = assets.scan(con, cfg)
        assets.export_status(con)
        summary = (f"assets: {st['items']} items seen, {st['new']} new, {st['waiting']} waiting "
                   f"or needing attention, {st['dupe']} duplicates, {st['removed']} removed, "
                   f"{st['folders_created']} folders created")
        LOG.info(summary)
        db.end_run(con, rid, "ok", summary)
    except Exception as e:
        LOG.exception("asset scan failed: %s", e)
        db.end_run(con, rid, "failed", repr(e))
        return 0                       # never fail the nightly scan because of this step
    finally:
        con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
