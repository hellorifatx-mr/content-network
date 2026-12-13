"""Pinterest video Pins (Page 24 rewrite). Several Pinterest accounts.

- one login per Pinterest account, from the token vault; the old single
  PINTEREST_ACCESS_TOKEN secret still works for accounts without a vault row
- one account row per BOARD (platform_id = board id; optional board_section_id)
- PINTEREST_TIER variable: trial = Pinterest's test area (Pins invisible to others),
  standard = real Pins
- the upload id is saved BEFORE the Pin is created; if Pinterest is still processing
  the video, the next hourly run continues with the same upload (no second upload)
- Pinterest has no scheduling: posted live by the hourly run at the slot
"""
import base64, mimetypes, os, pathlib, time
from datetime import timedelta
from ..lib import flow, vault
from ..lib.media import cover_frame
from ..lib.util import LOG, ApiError, http, now_utc
from .base import PublishResult


def _base() -> str:
    return ("https://api-sandbox.pinterest.com/v5"
            if os.environ.get("PINTEREST_TIER", "standard").lower() == "trial"
            else "https://api.pinterest.com/v5")


def _headers(account):
    tok, _exp = vault.pinterest_token(account)
    if not tok:
        raise flow.Defer(now_utc() + timedelta(hours=6),
                         "Pinterest login missing (NEEDS LOGIN) - use the Connect page",
                         give_up_after_h=48)
    return {"Authorization": f"Bearer {tok}"}


def _b64(path: pathlib.Path):
    return (base64.b64encode(path.read_bytes()).decode(),
            mimetypes.guess_type(str(path))[0] or "image/jpeg")


def _upload_video(media, headers):
    reg = http("POST", f"{_base()}/media", json={"media_type": "video"},
               headers=headers, where="pin.media.register").json()
    media_id, url, params = reg["media_id"], reg["upload_url"], reg["upload_parameters"]
    with open(media, "rb") as fh:
        http("POST", url, data={k: v for k, v in params.items()},
             files={"file": fh}, where="pin.media.upload", tries=2)
    return media_id


def _wait(media_id, headers, polls=25, gap=6):
    for _ in range(polls):
        time.sleep(gap)
        st = http("GET", f"{_base()}/media/{media_id}", headers=headers,
                  where="pin.media.status").json().get("status")
        if st == "succeeded":
            return
        if st == "failed":
            raise ApiError(400, f"media {media_id} failed processing", "pin.media")
    raise ApiError(504, f"Pinterest is still processing media {media_id} - the next run "
                        f"continues with the same upload", "pin.media.timeout")


def publish(job, content, account, text, media: pathlib.Path, spec, publish_at=None):
    if content["content_type"] != "video":
        raise flow.Skip("Pinterest only gets video Pins in this system")
    headers = _headers(account)
    board_id = account["platform_id"]
    ref = str(job.get("external_ref") or "")
    media_id = ref[6:] if ref.startswith("media:") else None
    if not media_id:
        media_id = _upload_video(media, headers)
        job["_external_ref"] = "media:" + media_id          # saved before anything else
    _wait(media_id, headers)
    cover = cover_frame(media, 1.0)
    if not cover:
        raise ApiError(400, "could not build cover image", "pin.cover")
    cdata, cctype = _b64(cover)
    cover.unlink(missing_ok=True)
    body = {"board_id": board_id, "title": (text.get("title", "") or "")[:100],
            "description": (text.get("description", "") or "")[:800],
            "media_source": {"source_type": "video_id", "media_id": media_id,
                             "cover_image_content_type": cctype, "cover_image_data": cdata}}
    if account.get("board_section_id"):
        body["board_section_id"] = account["board_section_id"]
    if text.get("link"):
        body["link"] = text["link"]
    try:
        r = http("POST", f"{_base()}/pins", json=body, headers=headers, where="pin.create")
    except ApiError as e:
        if e.status == 401:
            raise flow.Defer(now_utc() + timedelta(hours=6),
                             "Pinterest login expired (NEEDS LOGIN) - run 'tokens' or "
                             "reconnect", give_up_after_h=48)
        raise
    pid = r.json()["id"]
    job["_external_ref"] = "pin:" + pid
    return PublishResult(pid, "pin created")


def verify(job, account):
    """IN_DOUBT recovery: returns the Pin id if the Pin exists, else None."""
    ref = str(job.get("external_ref") or "")
    hdr = _headers(account)
    if ref.startswith("pin:"):
        try:
            http("GET", f"{_base()}/pins/{ref[4:]}", headers=hdr, where="pin.verify")
            return ref[4:]
        except ApiError:
            return None
    want = (job.get("_title") or "")[:40]
    if not want:
        return None
    r = http("GET", f"{_base()}/boards/{account['platform_id']}/pins",
             params={"page_size": 25}, headers=hdr, where="pin.verify.list").json()
    since = job.get("claimed_at_utc") or ""
    for p in r.get("items", []):
        if want in (p.get("title") or "") and (not since or
                                               (p.get("created_at") or "")[:19] + "Z" >= since):
            return p["id"]
    return None
