"""Flow control shared by every publisher and the planner (NEW FILE, Page 24).

Skip   - this post can never go to this platform (wrong shape, file removed...).
         The job is closed as SKIPPED with a plain reason. Other platforms are unaffected.
Defer  - not now, try again later (YouTube daily budget used up, a login that needs
         attention...). The job goes back to waiting; nothing is lost and no retry is burnt.

preflight() runs BEFORE a file is downloaded, so waiting costs nothing.
gate()     runs AFTER the file is known, and decides if the platform can accept it.
"""
import os
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from .util import LOG, iso, now_utc

YT_DAILY_LIMIT = int(os.environ.get("YT_DAILY_LIMIT") or "90")   # Google allows 100 per project
PT = ZoneInfo("America/Los_Angeles")


class Skip(Exception):
    """Close this job as SKIPPED. str(e) is the reason shown to you."""


class Defer(Exception):
    """Try again later. until = UTC datetime. give_up_after_h: stop waiting this many
    hours after the post's own time (then it is skipped with the reason)."""
    def __init__(self, until, reason, give_up_after_h=None):
        super().__init__(reason)
        self.until, self.give_up_after_h = until, give_up_after_h


# ------------------------------------------------------------------ YouTube budget
BUDGET_SCHEMA = """
CREATE TABLE IF NOT EXISTS yt_budget (
  project TEXT NOT NULL, day_pt TEXT NOT NULL, used INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(project, day_pt));
"""


def pt_day(now=None):
    return (now or now_utc()).astimezone(PT).strftime("%Y-%m-%d")


def next_pt_midnight(now=None):
    n = (now or now_utc()).astimezone(PT)
    nxt = datetime(n.year, n.month, n.day, tzinfo=PT) + timedelta(days=1, minutes=5)
    return nxt.astimezone(timezone.utc)


def budget_used(con, project="default"):
    con.executescript(BUDGET_SCHEMA)
    r = con.execute("SELECT used FROM yt_budget WHERE project=? AND day_pt=?",
                    (project, pt_day())).fetchone()
    return int(r[0]) if r else 0


def budget_reserve(con, project="default"):
    """Counts one upload. Raises Defer until tomorrow (Pacific) when the day is full."""
    con.executescript(BUDGET_SCHEMA)
    if budget_used(con, project) >= YT_DAILY_LIMIT:
        raise Defer(next_pt_midnight(), f"YouTube daily upload budget for project "
                    f"'{project}' is used up ({YT_DAILY_LIMIT}/day) - waiting for tomorrow")
    con.execute("""INSERT INTO yt_budget(project,day_pt,used) VALUES(?,?,1)
        ON CONFLICT(project,day_pt) DO UPDATE SET used=used+1""", (project, pt_day()))


def budget_mark_full(con, project="default"):
    """Google said 'quota exceeded' - stop trying today whatever our own count says."""
    con.executescript(BUDGET_SCHEMA)
    con.execute("""INSERT INTO yt_budget(project,day_pt,used) VALUES(?,?,?)
        ON CONFLICT(project,day_pt) DO UPDATE SET used=MAX(used,?)""",
                (project, pt_day(), YT_DAILY_LIMIT, YT_DAILY_LIMIT))


# ------------------------------------------------------------------ preflight
def preflight(con, platform, account):
    """Cheap checks before downloading anything. May raise Defer."""
    p = str(platform or "")
    if p == "youtube":
        from . import vault
        if not vault.youtube_ready(account):
            raise Defer(now_utc() + timedelta(hours=6),
                        "YouTube login for this channel is missing or not connected "
                        "(NEEDS LOGIN) - use the Connect page", give_up_after_h=48)
        proj = vault.youtube_project(account)
        if budget_used(con, proj) >= YT_DAILY_LIMIT:
            raise Defer(next_pt_midnight(), f"YouTube daily upload budget for project "
                        f"'{proj}' is used up - waiting for tomorrow", give_up_after_h=72)
    elif p == "pinterest":
        from . import vault
        ok, why = vault.pinterest_ready(account)
        if not ok:
            raise Defer(now_utc() + timedelta(hours=6),
                        f"Pinterest login needs attention (NEEDS LOGIN): {why}",
                        give_up_after_h=48)


# ------------------------------------------------------------------ gate
YT_SHORT_MAX_S = 180
PIN_MIN_S, PIN_MAX_S = 4, 15 * 60


def gate(platform, content_type, meta):
    """meta = {duration_s, width, height}. Raises Skip with a plain reason, else returns."""
    p = str(platform or "")
    if p == "youtube":
        if content_type != "video":
            raise Skip("YouTube only gets videos (Shorts)")
        w, h, d = meta.get("width") or 0, meta.get("height") or 0, meta.get("duration_s") or 0
        if w and h and w > h:
            raise Skip(f"not a Short: video is horizontal ({w}x{h}); Shorts must be "
                       f"vertical or square")
        if d and d > YT_SHORT_MAX_S + 0.5:
            raise Skip(f"not a Short: {d:.0f} s is longer than {YT_SHORT_MAX_S} s")
    elif p == "pinterest":
        if content_type != "video":
            raise Skip("Pinterest only gets video Pins in this system")
        d = meta.get("duration_s") or 0
        if d and d < PIN_MIN_S:
            raise Skip(f"video Pin too short: {d:.1f} s (minimum {PIN_MIN_S} s)")
        if d and d > PIN_MAX_S:
            raise Skip(f"video Pin too long: {d:.0f} s (maximum 15 min)")
