"""YouTube Shorts (Page 24 rewrite).

- one login per channel, from the token vault (Cockpit tab 'tokens'); the old
  YOUTUBE_TOKENS_JSON secret still works for channels that have no vault row
- WRONG-CHANNEL GUARD: before uploading, asks YouTube which channel the login belongs
  to and refuses to upload if it is not the channel id in the account row
- Shorts gate (vertical or square, up to 180 s) is checked before this file is called
- uploaded early as private with publishAt = the slot, YouTube releases it
- daily budget per Google project (flow.budget_*): at the limit the post WAITS for
  tomorrow instead of failing; Google's own "quota exceeded" does the same
- crash safe: a marker is saved before the upload starts, the real id right after;
  verify() looks at the channel's newest uploads before any retry
"""
import pathlib, re, os
from google.oauth2.credentials import Credentials
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload
from ..lib import flow, vault
from ..lib.util import LOG, ApiError, iso, now_utc, parse_iso
from .base import PublishResult

PENDING = "yt-upload-pending"


def _client(project):
    return vault.google_client(project)


def _service(account):
    refresh = vault.youtube_refresh_token(account)
    if not refresh:
        raise flow.Defer(now_utc() + __import__("datetime").timedelta(hours=6),
                         "YouTube login missing (NEEDS LOGIN) - use the Connect page",
                         give_up_after_h=48)
    project = vault.youtube_project(account)
    cid, secret = _client(project)
    if not cid or not secret:
        raise ApiError(401, f"no Google OAuth client id/secret for project '{project}'",
                       "yt.client")
    creds = Credentials(None, refresh_token=refresh,
                        token_uri="https://oauth2.googleapis.com/token",
                        client_id=cid, client_secret=secret)
    return build("youtube", "v3", credentials=creds, cache_discovery=False), project


def _my_channel(yt):
    """The channel this login uploads to, or None if the login cannot tell us."""
    try:
        r = yt.channels().list(part="id,snippet", mine=True).execute()
    except HttpError as e:
        if getattr(e.resp, "status", 0) in (401, 403):
            return None
        raise
    items = r.get("items") or []
    return items[0]["id"] if items else ""


def clean_title(text, fallback="Short"):
    t = re.sub(r"[<>]", "", str(text or "")).replace("\r", " ")
    t = re.sub(r"\s+", " ", t.split("\n")[0]).strip()
    return (t[:100].rstrip() or fallback)


def _err(e):
    st = getattr(getattr(e, "resp", None), "status", None)
    body = ""
    try:
        body = e.content.decode("utf-8", "ignore") if hasattr(e, "content") else str(e)
    except Exception:
        body = str(e)
    return st, body


def publish(job, content, account, text, media: pathlib.Path, spec, publish_at=None):
    if content["content_type"] != "video":
        raise flow.Skip("YouTube only gets videos (Shorts)")
    yt, project = _service(account)
    want = str(account.get("platform_id") or "").strip()
    have = _my_channel(yt)
    if have is not None and want and have != want:
        raise ApiError(403, f"WRONG CHANNEL: this login belongs to channel {have or '(none)'} "
                            f"but the account row says {want}", "yt.wrongchannel")
    if have is None:
        LOG.warning("youtube %s: login has no read permission - channel not verified "
                    "(reconnect it on the Connect page)", account.get("account_key"))
    con = getattr(job, "_con", None)
    if con is not None:
        flow.budget_reserve(con, project)          # may raise Defer until tomorrow
    status = {"selfDeclaredMadeForKids": False}
    if publish_at:
        status.update({"privacyStatus": "private", "publishAt": iso(publish_at)})
    else:
        status["privacyStatus"] = "public"
    body = {"snippet": {"title": clean_title(text.get("title") or content.get("title")
                                             or account.get("brand_name")),
                        "description": (text.get("description", "") or "")[:5000],
                        "categoryId": "22"},
            "status": status}
    job["_external_ref"] = PENDING                  # saved to the ledger before the upload
    try:
        req = yt.videos().insert(part="snippet,status", body=body,
                                 media_body=MediaFileUpload(str(media), chunksize=8 * 1024 * 1024,
                                                            resumable=True))
        resp = None
        while resp is None:
            _, resp = req.next_chunk()
    except HttpError as e:
        st, raw = _err(e)
        low = raw.lower()
        if st == 403 and ("quotaexceeded" in low or "uploadlimitexceeded" in low
                          or "dailylimitexceeded" in low):
            if con is not None:
                flow.budget_mark_full(con, project)
            raise flow.Defer(flow.next_pt_midnight(),
                             "YouTube says the daily upload limit is reached - waiting "
                             "for tomorrow")
        if st in (401,) or "invalid_grant" in low:
            raise flow.Defer(now_utc() + __import__("datetime").timedelta(hours=6),
                             "YouTube login expired (NEEDS LOGIN) - reconnect on the "
                             "Connect page", give_up_after_h=48)
        raise ApiError(st or 400, raw[:500], "yt.insert")
    except (OSError, ConnectionError) as e:        # network died mid-upload: IN_DOUBT path
        raise ApiError(None, str(e), "yt.insert.network")
    vid = resp["id"]
    job["_external_ref"] = vid
    return PublishResult(vid, "scheduled" if publish_at else "public", bool(publish_at))


def verify(job, account):
    """IN_DOUBT recovery. Returns the video id if it is on the channel, None if not."""
    ref = job.get("external_ref")
    if not ref:
        return None
    yt, _ = _service(account)
    if ref != PENDING:
        r = yt.videos().list(part="id", id=ref).execute()
        return ref if r.get("items") else None
    title = clean_title(job.get("_title"))
    since = job.get("claimed_at_utc") or job.get("created_at_utc") or ""
    ch = yt.channels().list(part="contentDetails", mine=True).execute()
    pl = ((ch.get("items") or [{}])[0].get("contentDetails", {})
          .get("relatedPlaylists", {}).get("uploads"))
    if not pl:
        raise ApiError(403, "cannot read the channel's uploads (login lacks read access)",
                       "yt.verify")
    items = yt.playlistItems().list(part="snippet", playlistId=pl, maxResults=15).execute()
    for it in items.get("items", []):
        sn = it["snippet"]
        if clean_title(sn.get("title")) == title and (not since or
                                                      sn.get("publishedAt", "")[:19] + "Z" >= since):
            return sn["resourceId"]["videoId"]
    return None
