"""Facebook Pages: Reels (3-phase upload) + photos. Supports native scheduling.

Page 23: ALBUM posts (2+ photos in one post, carousel content). The photos are
uploaded unpublished, then attached to one Page post - scheduled at the slot
time exactly like Reels. Reels and single photos are unchanged.
Page 24: a carousel that contains videos posts only its photos here (Facebook's API
cannot mix photos and videos in one post).
"""
import json, pathlib, time
from ..lib.util import LOG, ApiError, http, env
from ..lib.flow import Skip
from .base import PublishResult

IMG_SUFFIX = {".jpg", ".jpeg", ".png", ".webp", ".gif"}

GRAPH = "https://graph.facebook.com/v21.0"


def _page_token(page_id: str) -> str:
    """Derive a Page token from the system-user token. Never stored anywhere."""
    sys_token = env("META_SYSTEM_TOKEN")
    r = http("GET", f"{GRAPH}/{page_id}",
             params={"fields": "access_token", "access_token": sys_token},
             where="fb.page_token")
    tok = r.json().get("access_token")
    if not tok:
        raise ApiError(403, r.text, "fb.page_token(empty)")
    return tok


def page_token(page_id):
    return _page_token(page_id)


def publish(job, content, account, text, media: pathlib.Path, spec, publish_at=None, **_):
    page_id = account["platform_id"]
    token = _page_token(page_id)
    media = pathlib.Path(media)
    if content["content_type"] == "carousel" or media.is_dir():
        allf = sorted(f for f in media.iterdir() if f.is_file()) if media.is_dir() else [media]
        files = [f for f in allf if f.suffix.lower() in IMG_SUFFIX]
        if not files:
            raise Skip("Facebook cannot post this carousel: it contains only videos")
        if len(files) != len(allf):
            LOG.info("facebook: %s video(s) of the carousel left out (Facebook cannot "
                     "mix photos and videos)", len(allf) - len(files))
        if len(files) == 1:
            return _photo(page_id, token, text, files[0], publish_at)
        return _album(page_id, token, text, files, publish_at)
    if content["content_type"] == "image":
        return _photo(page_id, token, text, media, publish_at)
    return _reel(page_id, token, text, media, publish_at, job)


def upload_reel_bytes(upload_url, token, media):
    size = media.stat().st_size
    with open(media, "rb") as fh:
        http("POST", upload_url,
             headers={"Authorization": f"OAuth {token}", "offset": "0",
                      "file_size": str(size)},
             data=fh, where="fb.upload", tries=2)


def _reel(page_id, token, text, media, publish_at, job):
    # Phase 1: open an upload session
    r = http("POST", f"{GRAPH}/{page_id}/video_reels",
             data={"upload_phase": "start", "access_token": token},
             where="fb.reel.start")
    j = r.json()
    video_id, upload_url = j["video_id"], j["upload_url"]
    job["_external_ref"] = video_id      # caller persists this BEFORE finishing

    # Phase 2: send the bytes
    upload_reel_bytes(upload_url, token, media)

    # Phase 3: finish - published now, or handed to Facebook's scheduler
    payload = {"upload_phase": "finish", "video_id": video_id,
               "description": text.get("caption", ""), "access_token": token}
    if text.get("title"):
        payload["title"] = text["title"]
    if publish_at:
        payload["video_state"] = "SCHEDULED"
        payload["scheduled_publish_time"] = str(int(publish_at.timestamp()))
    else:
        payload["video_state"] = "PUBLISHED"
    http("POST", f"{GRAPH}/{page_id}/video_reels", data=payload, where="fb.reel.finish")

    if publish_at:
        return PublishResult(video_id, f"scheduled {publish_at:%Y-%m-%d %H:%M} UTC", True)

    # Poll processing so a broken file is reported now, not silently
    for _ in range(10):
        time.sleep(6)
        st = http("GET", f"{GRAPH}/{video_id}",
                  params={"fields": "status", "access_token": token},
                  where="fb.reel.status").json().get("status", {})
        if st.get("video_status") in ("ready", "published"):
            return PublishResult(video_id, "published")
        if st.get("video_status") == "error":
            raise ApiError(400, str(st), "fb.reel.processing")
    return PublishResult(video_id, "accepted, still processing")


def _photo(page_id, token, text, media, publish_at):
    data = {"caption": text.get("caption", ""), "access_token": token}
    if publish_at:
        data["published"] = "false"
        data["scheduled_publish_time"] = str(int(publish_at.timestamp()))
    with open(media, "rb") as fh:
        r = http("POST", f"{GRAPH}/{page_id}/photos", data=data,
                 files={"source": fh}, where="fb.photo")
    pid = r.json().get("post_id") or r.json().get("id")
    return PublishResult(pid, "scheduled" if publish_at else "published", bool(publish_at))


def upload_unpublished_photo(page_id, token, path, temporary=False):
    data = {"published": "false", "access_token": token}
    if temporary:
        data["temporary"] = "true"          # required when the post is scheduled
    with open(path, "rb") as fh:
        r = http("POST", f"{GRAPH}/{page_id}/photos", data=data, files={"source": fh},
                 where="fb.album.photo")
    return r.json()["id"]


def _album(page_id, token, text, files, publish_at):
    ids = [upload_unpublished_photo(page_id, token, f, temporary=bool(publish_at))
           for f in files]
    data = {"message": text.get("caption", ""), "access_token": token}
    for i, fid in enumerate(ids):
        data[f"attached_media[{i}]"] = json.dumps({"media_fbid": fid})
    if publish_at:
        data["published"] = "false"
        data["scheduled_publish_time"] = str(int(publish_at.timestamp()))
    r = http("POST", f"{GRAPH}/{page_id}/feed", data=data, where="fb.album.post")
    pid = r.json().get("id")
    LOG.info("Facebook album of %s photos %s", len(ids),
             "scheduled" if publish_at else "published")
    return PublishResult(pid, f"album of {len(ids)} " +
                         ("scheduled" if publish_at else "published"), bool(publish_at))


def verify(job, account):
    """IN_DOUBT recovery: does the video exist on the Page?"""
    ref = job.get("external_ref")
    if not ref:
        return None
    try:
        token = _page_token(account["platform_id"])
        j = http("GET", f"{GRAPH}/{ref}",
                 params={"fields": "id,status,permalink_url", "access_token": token},
                 where="fb.verify").json()
        return j.get("id")
    except ApiError:
        return None
