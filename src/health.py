"""Health check (NEW FILE, Page 24). Posts NOTHING. One table for every account row:
is the login valid, can we reach the page / Instagram account / channel / board, is it
the RIGHT channel, how many days are left on each login, plus today's YouTube budget,
the Pinterest tier, the ledger size and whether runs are getting slower.
Output: the run summary page and data/export/health.csv (+ pinterest_boards.csv)."""
import csv, io, os, pathlib, statistics, sys
from datetime import datetime, timedelta, timezone
from .lib import db, flow, lanes, schedule as sch, sheets, vault
from .lib.util import LOG, ApiError, http, iso, now_utc, setup_logging

OUT = pathlib.Path("data/export")
GRAPH = "https://graph.facebook.com/v21.0"
SIZE_WARN_MB, SIZE_FAIL_MB = 60, 85


def _show(text):
    """The repo is public: page names, @usernames and board names are left out of the report.
    Set the variable HEALTH_SHOW_NAMES to true (Settings > Variables) to see them again."""
    if os.environ.get("HEALTH_SHOW_NAMES", "").strip().lower() == "true":
        return f"({text})" if text else ""
    return ""


def check_facebook(a):
    from .publishers import facebook
    tok = facebook.page_token(a["platform_id"])
    j = http("GET", f"{GRAPH}/{a['platform_id']}", params={"fields": "name", "access_token": tok},
             where="health.fb").json()
    return "OK", f"page OK {_show(j.get('name'))}".strip()


def check_instagram(a):
    j = http("GET", f"{GRAPH}/{a['platform_id']}",
             params={"fields": "username", "access_token": os.environ["META_SYSTEM_TOKEN"]},
             where="health.ig").json()
    return "OK", f"account OK {_show('@' + str(j.get('username')))}".strip()


def check_youtube(a):
    if not vault.youtube_ready(a):
        return "PROBLEM", "NEEDS LOGIN: no login stored for this channel"
    from .publishers import youtube
    yt, project = youtube._service(a)
    have = youtube._my_channel(yt)
    want = str(a.get("platform_id") or "").strip()
    used = flow.budget_used(db_con, project) if db_con is not None else 0
    if have is None:
        return "WARN", "login works but cannot read the channel (reconnect with the Connect page)"
    if want and have != want:
        return "PROBLEM", f"WRONG CHANNEL: login is channel {have}, row says {want}"
    return "OK", f"channel {have}; today's upload budget {used}/{flow.YT_DAILY_LIMIT} (project {project})"


def check_pinterest(a, boards_out):
    ok, why = vault.pinterest_ready(a)
    if not ok:
        return "PROBLEM", f"NEEDS LOGIN: {why}"
    from .publishers import pinterest
    hdr = pinterest._headers(a)
    j = http("GET", f"{pinterest._base()}/boards", params={"page_size": 100}, headers=hdr,
             where="health.pin").json()
    items = j.get("items", [])
    for b in items:
        boards_out.append([vault.key_of(a), b.get("id"), _show(b.get("name")) or "(hidden)"])
    ids = {b.get("id") for b in items}
    tier = os.environ.get("PINTEREST_TIER", "standard")
    if str(a["platform_id"]) not in ids:
        return "PROBLEM", f"board id {a['platform_id']} not found in this Pinterest account"
    return "OK", f"board found; tier={tier}" + (" (Pins are NOT visible to others)" if tier == "trial" else "")


def _ledger_breakdown(con):
    """What is inside the ledger and how fast it grows (read-only, never stops the report)."""
    out = []
    try:
        owner = {r[0]: r[1] for r in con.execute("SELECT name, tbl_name FROM sqlite_master")}
        size = {}
        for name, b in con.execute("SELECT name, SUM(pgsize) FROM dbstat GROUP BY name"):
            t = owner.get(name, name)
            size[t] = size.get(t, 0) + (b or 0)
        tables = [r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'")]
        counts = {t: con.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in tables}
        for t in sorted(tables, key=lambda x: -size.get(x, 0))[:8]:
            out.append([f"system:ledger-table:{t}", "", "", "OK",
                        f"{counts[t]:,} rows, {size.get(t, 0) / 1e6:.1f} MB (with its indexes)"])
        since = iso(now_utc() - timedelta(days=7))
        n7 = con.execute("SELECT COUNT(*) FROM jobs WHERE created_at_utc>=?", (since,)).fetchone()[0]
        per_day = n7 / 7
        per_job = size.get("jobs", 0) / max(1, counts.get("jobs", 1))
        out.append(["system:ledger-growth", "", "", "OK",
                    f"about {per_day:,.0f} new posts a day; those alone add roughly "
                    f"{per_day * 365 * per_job / 1e6:.0f} MB a year (before gzip). Old logs are archived "
                    f"by 'maintain'."])
    except Exception as e:                                   # never break the health report
        out.append(["system:ledger-table:?", "", "", "OK", f"breakdown not available ({type(e).__name__})"])
    return out


db_con = None


def main() -> int:
    global db_con
    setup_logging()
    cfg = lanes.expand(sheets.load_config())
    db_con = con = db.connect()
    rows, boards = [], []
    for a in cfg["accounts"]:
        plat = sch.norm(a.get("platform"))
        if sch.norm(a.get("status")) != "active":
            continue
        try:
            if not str(a.get("platform_id") or "").strip():
                st, det = "PROBLEM", "platform_id is empty"
            elif plat == "facebook":
                st, det = check_facebook(a)
            elif plat == "instagram":
                st, det = check_instagram(a)
            elif plat == "youtube":
                st, det = check_youtube(a)
            elif plat == "pinterest":
                st, det = check_pinterest(a, boards)
            else:
                st, det = "SKIP", f"no check for {plat}"
        except ApiError as e:
            st, det = "PROBLEM", f"{str(e)[:160]}"
        except flow.Defer as e:
            st, det = "PROBLEM", str(e)
        except Exception as e:
            st, det = "PROBLEM", f"{type(e).__name__}: {str(e)[:160]}"
        rows.append([a["account_key"], plat, a.get("category_code", ""), st, det])
    # logins
    for key, r in vault.rows().items():
        exp = r.get("expires_at", "")
        left = ""
        if exp:
            try:
                d = datetime.strptime(exp, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
                left = f"{(d - now_utc()).total_seconds() / 86400:.0f} days left"
            except ValueError:
                pass
        status = (r.get("status") or "").lower()
        rows.append([f"login:{key}", r.get("platform", ""), "", "OK" if status == "connected" else "PROBLEM",
                     f"status={status or '-'} {left} {_show(r.get('info', ''))}".strip()])
    # system
    p = db.DB_PATH
    mb = p.stat().st_size / 1e6 if p.exists() else 0
    rows.append(["system:ledger-size", "", "", "OK" if mb < SIZE_WARN_MB else
                 ("WARN" if mb < SIZE_FAIL_MB else "PROBLEM"),
                 f"{mb:.1f} MB (GitHub refuses files over 100 MB). " +
                 ("" if mb < SIZE_WARN_MB else "Run 'maintain' and consider 'migrate_ledger'.")])
    rows.extend(_ledger_breakdown(con))
    for kind in ("publish", "plan", "scan"):
        d = []
        for r in con.execute("SELECT started_utc, ended_utc FROM runs WHERE kind=? AND "
                             "ended_utc IS NOT NULL ORDER BY started_utc DESC LIMIT 60", (kind,)):
            try:
                d.append((datetime.strptime(r[1], "%Y-%m-%dT%H:%M:%SZ") -
                          datetime.strptime(r[0], "%Y-%m-%dT%H:%M:%SZ")).total_seconds())
            except ValueError:
                pass
        if len(d) >= 12:
            recent, older = statistics.mean(d[:5]), statistics.median(d[5:])
            slow = recent > 2 * older and recent > 120
            rows.append([f"system:{kind}-speed", "", "", "WARN" if slow else "OK",
                         f"last 5 runs {recent:.0f}s vs usual {older:.0f}s"])
    rows.append(["system:pinterest-tier", "pinterest", "", "OK",
                 os.environ.get("PINTEREST_TIER", "standard") or "standard"])
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["item", "platform", "category", "status", "detail"])
    w.writerows(rows)
    OUT.mkdir(parents=True, exist_ok=True)
    (OUT / "health.csv").write_text(buf.getvalue(), encoding="utf-8-sig")
    if boards:
        b = io.StringIO()
        bw = csv.writer(b)
        bw.writerow(["pinterest_login", "board_id", "board_name"])
        bw.writerows(boards)
        (OUT / "pinterest_boards.csv").write_text(b.getvalue(), encoding="utf-8-sig")
    bad = [r for r in rows if r[3] in ("PROBLEM", "WARN")]
    lines = [f"{r[3]:<8} {r[0]:<34} {r[1]:<10} {r[4]}" for r in rows]
    print(chr(10).join(lines))
    print(f"{len(bad)} item(s) need attention" if bad else "everything looks fine")
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as fh:
            fh.write(chr(10).join(["```"] + lines + ["```"]) + chr(10))
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
