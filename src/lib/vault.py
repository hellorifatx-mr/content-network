"""Token vault (NEW FILE, Page 24): the 'tokens' tab of your Cockpit sheet.

One row per login (a YouTube channel, a Pinterest account). Columns (first row =
header, any order, extra columns are fine):
  token_key  platform  auth_code  status  expires_at  updated_at
  refresh_token  access_token  project  info  note
An account row in the 'accounts' tab points at its login with token_ref, e.g.
  YOUTUBE:mychannel      PINTEREST:mypinterest
The vault is NEVER copied into the repo or into config/snapshot.json.
Old-style logins (YOUTUBE_TOKENS_JSON / PINTEREST_ACCESS_TOKEN secrets) still work
when the vault has no row for an account.
"""
import json, os, threading, time
from datetime import datetime, timezone
from .util import LOG, iso, now_utc

TAB = "tokens"
HEADER = ["token_key", "platform", "auth_code", "status", "expires_at", "updated_at",
          "refresh_token", "access_token", "project", "info", "note"]
_lock = threading.Lock()
_cache = {"rows": None, "header": None, "at": 0.0}
TTL_S = 600


def _api():
    from .gauth import sheets
    return sheets().spreadsheets().values()


def _sheet_id():
    return os.environ.get("SHEET_ID", "")


def _col(n):
    s = ""
    n += 1
    while n:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def reload():
    """Read the tab again. Never raises: a missing tab = empty vault."""
    with _lock:
        try:
            res = _api().get(spreadsheetId=_sheet_id(), range=f"{TAB}!A1:Z500").execute()
            values = res.get("values", [])
        except Exception as e:
            LOG.warning("vault: could not read the '%s' tab (%s) - logins from "
                        "secrets only", TAB, str(e)[:120])
            values = []
        header = [str(h).strip().lower() for h in (values[0] if values else [])]
        rows = {}
        for i, raw in enumerate(values[1:], start=2):
            raw = list(raw) + [""] * (len(header) - len(raw))
            d = {header[j]: str(raw[j]).strip() for j in range(len(header))}
            if d.get("token_key"):
                d["_row"] = i
                rows[d["token_key"]] = d
        _cache.update(rows=rows, header=header, at=time.time())
        return rows


def rows():
    if _cache["rows"] is None or time.time() - _cache["at"] > TTL_S:
        return reload()
    return _cache["rows"]


def header():
    rows()
    return _cache["header"] or []


def google_client(project):
    """(client_id, client_secret) of the Google Cloud project a YouTube login belongs to.
    'default' uses GOOGLE_OAUTH_CLIENT_ID / _SECRET; another project name NAME uses
    GOOGLE_OAUTH_CLIENT_ID_NAME / GOOGLE_OAUTH_CLIENT_SECRET_NAME."""
    import re
    p = (project or "default").strip()
    if p.lower() in ("", "default"):
        return os.environ.get("GOOGLE_OAUTH_CLIENT_ID", ""), os.environ.get("GOOGLE_OAUTH_CLIENT_SECRET", "")
    suffix = re.sub(r"[^A-Z0-9]", "_", p.upper())
    return (os.environ.get(f"GOOGLE_OAUTH_CLIENT_ID_{suffix}", ""),
            os.environ.get(f"GOOGLE_OAUTH_CLIENT_SECRET_{suffix}", ""))


def key_of(account) -> str:
    ref = str(account.get("token_ref") or "").strip()
    if ":" in ref:
        ref = ref.split(":", 1)[1].strip()
    return ref or str(account.get("account_key") or "")


def get(account):
    return rows().get(key_of(account))


def update(token_key, **fields):
    """Write fields into the row of token_key (the row must already exist)."""
    row = rows().get(token_key)
    hdr = header()
    if not row:
        raise KeyError(f"no vault row '{token_key}'")
    fields["updated_at"] = iso(now_utc())
    data = []
    for k, v in fields.items():
        if k in hdr:
            data.append({"range": f"{TAB}!{_col(hdr.index(k))}{row['_row']}",
                         "values": [[str(v)]]})
            row[k] = str(v)
    if data:
        _api().batchUpdate(spreadsheetId=_sheet_id(),
                           body={"valueInputOption": "RAW", "data": data}).execute()


# ------------------------------------------------------------------ readiness
def _future(ts, margin_s=0):
    try:
        d = datetime.strptime(ts, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
        return (d - now_utc()).total_seconds() > margin_s
    except (ValueError, TypeError):
        return False


def _legacy_youtube(account):
    raw = os.environ.get("YOUTUBE_TOKENS_JSON", "")
    if not raw:
        return None
    try:
        store = json.loads(raw)
    except ValueError:
        return None
    return store.get(key_of(account)) or store.get(account.get("account_key"))


def youtube_refresh_token(account):
    row = get(account)
    if row and row.get("refresh_token") and row.get("status", "").lower() in ("connected", ""):
        return row["refresh_token"]
    leg = _legacy_youtube(account)
    return (leg or {}).get("refresh_token")


def youtube_ready(account) -> bool:
    return bool(youtube_refresh_token(account))


def youtube_project(account) -> str:
    row = get(account) or {}
    return (row.get("project") or "default").strip() or "default"


def pinterest_token(account):
    row = get(account)
    if row and row.get("access_token") and row.get("status", "").lower() in ("connected", ""):
        return row["access_token"], row.get("expires_at", "")
    tok = os.environ.get("PINTEREST_ACCESS_TOKEN", "")
    return (tok, "") if tok else (None, "")


def pinterest_ready(account):
    """(ok, why). A token that has expired is NOT ready."""
    tok, exp = pinterest_token(account)
    if not tok:
        return False, "no login stored for this Pinterest account"
    if exp and not _future(exp):
        return False, "the stored login has expired - run 'tokens' or connect again"
    return True, ""
