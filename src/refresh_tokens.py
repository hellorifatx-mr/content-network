"""Logins (Page 24 rewrite of the weekly 'tokens' job). Runs daily and on demand.

For every row of the 'tokens' tab in your Cockpit:
  - a pasted auth_code is swapped for a long-term login (YouTube or Pinterest)
  - Pinterest logins with less than 5 days left are renewed (the renewal also gives a
    new long-term key, which is stored straight back into the tab)
  - YouTube logins are checked; a revoked one is marked NEEDS_LOGIN
One bad row never stops the others. The old single-account Pinterest secrets are still
renewed if no vault row exists. The Meta token is checked as before.
  python -m src.refresh_tokens            python -m src.refresh_tokens --force
"""
import base64, json, os, sys
from datetime import datetime, timedelta, timezone
from .lib import vault
from .lib.util import LOG, ApiError, env, http, iso, now_utc, setup_logging

PIN_TOKEN = "https://api.pinterest.com/v5/oauth/token"
G_TOKEN = "https://oauth2.googleapis.com/token"
RENEW_DAYS = 5


def _pin_basic():
    return base64.b64encode(
        f"{env('PINTEREST_APP_ID')}:{env('PINTEREST_APP_SECRET')}".encode()).decode()


def pinterest_exchange(code):
    r = http("POST", PIN_TOKEN, headers={"Authorization": f"Basic {_pin_basic()}",
                                          "Content-Type": "application/x-www-form-urlencoded"},
             data={"grant_type": "authorization_code", "code": code,
                   "redirect_uri": env("CONNECT_REDIRECT_URI"), "continuous_refresh": "true"},
             where="pin.exchange")
    return r.json()


def pinterest_refresh(refresh_token):
    r = http("POST", PIN_TOKEN, headers={"Authorization": f"Basic {_pin_basic()}",
                                          "Content-Type": "application/x-www-form-urlencoded"},
             data={"grant_type": "refresh_token", "refresh_token": refresh_token,
                   "continuous_refresh": "true"}, where="pin.refresh")
    return r.json()


def pinterest_identity(access):
    base = ("https://api-sandbox.pinterest.com/v5"
            if os.environ.get("PINTEREST_TIER", "standard").lower() == "trial"
            else "https://api.pinterest.com/v5")
    try:
        j = http("GET", f"{base}/user_account", headers={"Authorization": f"Bearer {access}"},
                 where="pin.identity").json()
        return j.get("username") or j.get("id") or ""
    except ApiError as e:
        return f"(could not read: {str(e)[:60]})"


def youtube_exchange(code, project):
    cid, secret = vault.google_client(project)
    r = http("POST", G_TOKEN, data={"code": code, "client_id": cid, "client_secret": secret,
                                    "redirect_uri": env("CONNECT_REDIRECT_URI"),
                                    "grant_type": "authorization_code"}, where="yt.exchange")
    return r.json()


def youtube_access(refresh, project):
    cid, secret = vault.google_client(project)
    r = http("POST", G_TOKEN, data={"refresh_token": refresh, "client_id": cid,
                                    "client_secret": secret, "grant_type": "refresh_token"},
             where="yt.refresh")
    return r.json().get("access_token")


def youtube_identity(access):
    j = http("GET", "https://www.googleapis.com/youtube/v3/channels",
             params={"part": "id,snippet", "mine": "true"},
             headers={"Authorization": f"Bearer {access}"}, where="yt.identity").json()
    it = (j.get("items") or [{}])[0]
    return it.get("id", ""), (it.get("snippet") or {}).get("title", "")


def _days_left(ts):
    try:
        d = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return (d - now_utc()).total_seconds() / 86400
    except (ValueError, TypeError):
        return -1


def handle_row(row, force=False):
    """Returns a short human line about what happened to this row."""
    key, plat = row["token_key"], (row.get("platform") or "").lower()
    code = (row.get("auth_code") or "").strip()
    project = (row.get("project") or "default").strip() or "default"
    if plat == "youtube":
        if code:
            j = youtube_exchange(code, project)
            if not j.get("refresh_token"):
                raise ApiError(400, "Google gave no long-term key. Remove the app from "
                                    "myaccount.google.com/permissions and connect again.",
                               "yt.exchange")
            cid, title = youtube_identity(j["access_token"])
            vault.update(key, refresh_token=j["refresh_token"], access_token="",
                         auth_code="", status="connected", info=f"{title} ({cid})",
                         note="connected")
            return f"{key}: YouTube connected as {title} ({cid})"
        if row.get("refresh_token") and (row.get("status") or "").lower() == "connected":
            try:
                youtube_access(row["refresh_token"], project)
                return f"{key}: YouTube login ok"
            except ApiError as e:
                vault.update(key, status="NEEDS_LOGIN", note=f"login rejected: {str(e)[:120]}")
                return f"{key}: YouTube login REJECTED -> NEEDS_LOGIN"
        return f"{key}: nothing to do"
    if plat == "pinterest":
        if code:
            j = pinterest_exchange(code)
            exp = iso(now_utc() + timedelta(seconds=int(j.get("expires_in") or 2592000)))
            who = pinterest_identity(j["access_token"])
            vault.update(key, refresh_token=j.get("refresh_token", ""),
                         access_token=j["access_token"], expires_at=exp, auth_code="",
                         status="connected", info=who, note="connected")
            return f"{key}: Pinterest connected as {who}"
        if row.get("refresh_token") and (force or _days_left(row.get("expires_at")) < RENEW_DAYS):
            try:
                j = pinterest_refresh(row["refresh_token"])
            except ApiError as e:
                vault.update(key, status="NEEDS_LOGIN", note=f"renewal failed: {str(e)[:120]}")
                return f"{key}: Pinterest renewal FAILED -> NEEDS_LOGIN"
            exp = iso(now_utc() + timedelta(seconds=int(j.get("expires_in") or 2592000)))
            vault.update(key, access_token=j["access_token"], expires_at=exp,
                         refresh_token=j.get("refresh_token") or row["refresh_token"],
                         status="connected", note="renewed")
            return f"{key}: Pinterest renewed, valid until {exp}"
        return f"{key}: Pinterest login ok ({_days_left(row.get('expires_at')):.0f} days left)"
    return f"{key}: unknown platform '{plat}' (use youtube or pinterest)"


def meta_check():
    tok = env("META_SYSTEM_TOKEN")
    j = http("GET", "https://graph.facebook.com/v21.0/debug_token",
             params={"input_token": tok, "access_token": tok},
             where="meta.debug").json().get("data", {})
    LOG.info("meta token valid=%s expires_at=%s", j.get("is_valid"), j.get("expires_at"))
    if not j.get("is_valid"):
        raise ApiError(401, json.dumps(j), "meta.debug")


def legacy_pinterest():
    """Old single-account setup: only runs when the secrets exist."""
    if not (os.environ.get("PINTEREST_APP_ID") and os.environ.get("PINTEREST_REFRESH_TOKEN")):
        return
    try:
        j = pinterest_refresh(os.environ["PINTEREST_REFRESH_TOKEN"])
        with open("new_tokens.txt", "w") as fh:
            fh.write(f"PINTEREST_ACCESS_TOKEN={j.get('access_token')}\n"
                     f"PINTEREST_REFRESH_TOKEN={j.get('refresh_token') or os.environ['PINTEREST_REFRESH_TOKEN']}\n")
        LOG.info("legacy Pinterest login renewed (move it to the 'tokens' tab when you can)")
    except ApiError as e:
        LOG.warning("legacy Pinterest renewal failed (ignored): %s", str(e)[:150])


def main(argv=None) -> int:
    setup_logging()
    force = "--force" in (argv if argv is not None else sys.argv[1:])
    rc = 0
    try:
        if os.environ.get("META_SYSTEM_TOKEN"):
            meta_check()
    except ApiError as e:
        LOG.error("META TOKEN PROBLEM: %s", e)
        rc = 1
    rows = vault.reload()
    if not rows:
        LOG.info("vault: no rows in the 'tokens' tab yet")
    lines = []
    for key, row in rows.items():
        try:
            lines.append(handle_row(row, force))
        except Exception as e:                      # one bad row never stops the rest
            lines.append(f"{key}: ERROR {str(e)[:160]}")
            try:
                vault.update(key, note=f"error: {str(e)[:150]}")
            except Exception:
                pass
    if not any((r.get("platform") or "").lower() == "pinterest" for r in rows.values()):
        legacy_pinterest()
    for ln in lines:
        LOG.info(ln)
    summ = os.environ.get("GITHUB_STEP_SUMMARY")
    if summ:
        with open(summ, "a", encoding="utf-8") as fh:
            fh.write(chr(10).join(["```"] + (lines or ["no logins in the tokens tab"]) + ["```"]) + chr(10))
    return rc


if __name__ == "__main__":
    sys.exit(main())
