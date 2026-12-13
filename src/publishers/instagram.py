"""Instagram: container -> poll -> publish. Requires a public media URL (R2).

SCHEDULING FIX version:
- verify() asks Instagram about the container itself.
- a container that fails to FETCH the file (busy r2.dev URL) is retried later
  instead of being treated like a permanent media error.
- 'media not ready yet' on publish is retried a few times inside the same run.
- fewer status calls per post (lighter on Meta's rate limits when many accounts post).
Page 23: CAROUSEL posts (2-10 images: one child container per image, then one
  parent container). Reels and single images work exactly as before.
  The helpers below are shared with instagram_story.py.
Page 24: a carousel may also contain videos (mixed carousel).
"""
import time
from ..lib.util import LOG, ApiError, http, env
from .base import PublishResult

GRAPH = "https://graph.facebook.com/v21.0"
POLL_PLAN = [3, 4, 5, 6, 8, 8, 10, 10, 12, 12, 15, 15, 15, 15, 20, 20, 20, 20, 25, 25]  # ~4.5 min
FETCH_WORDS = ("2207052", "2207003", "download", "fetch", "uri", "url", "timed out",
               "timeout", "could not be retrieved")
NOT_READY = ("9007", "2207027", "not ready", "not available", "not finished")
VIDEO_SUFFIX = (".mp4", ".mov", ".m4v", ".webm")


def check_quota(ig_id, token, need=1):
    """Respect Instagram's own 24-hour counter before spending an upload."""
    try:
        q = http("GET", f"{GRAPH}/{ig_id}/content_publishing_limit",
                 params={"fields": "quota_usage,config", "access_token": token},
                 where="ig.quota").json()
        d = (q.get("data") or [{}])[0]
        used, total = d.get("quota_usage", 0), (d.get("config") or {}).get("quota_total", 50)
        LOG.info("IG %s quota %s/%s", ig_id, used, total)
        if used + need > total:
            raise ApiError(429, '{"error":{"code":2207042}}', "ig.quota")
    except ApiError as e:
        if e.klass == "RATE_LIMIT":
            raise


def create(ig_id, token, data, where="ig.container"):
    data = dict(data, access_token=token)
    return http("POST", f"{GRAPH}/{ig_id}/media", data=data, where=where).json()["id"]


def wait_ready(cid, token, plan=POLL_PLAN):
    st = {}
    for wait in plan:
        time.sleep(wait)
        st = http("GET", f"{GRAPH}/{cid}",
                  params={"fields": "status_code,status", "access_token": token},
                  where="ig.container.status").json()
        code = st.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            detail = str(st)
            if any(w in detail.lower() for w in FETCH_WORDS):
                raise ApiError(503, f"instagram could not fetch the media: {detail}",
                               "ig.container.fetch")
            raise ApiError(400, detail, "ig.container.error")
    # never published, so this is safe to retry (NOT in doubt)
    raise ApiError(504, f"container not ready after polling: {st}", "ig.container.timeout")


def publish_container(ig_id, token, cid):
    """The only irreversible step."""
    last = None
    for i in range(3):
        try:
            return http("POST", f"{GRAPH}/{ig_id}/media_publish",
                        data={"creation_id": cid, "access_token": token},
                        where="ig.publish").json()["id"]
        except ApiError as e:
            last = e
            if e.status is not None and any(w in str(e.body).lower() for w in NOT_READY):
                time.sleep(10 + 10 * i)
                continue
            raise
    raise last


def publish(job, content, account, text, media, spec, publish_at=None, staged_url=None,
            staged_urls=None):
    urls = list(staged_urls or ([staged_url] if staged_url else []))
    if not urls:
        raise ApiError(400, "instagram requires a staged public URL", "ig.setup")
    ig_id = account["platform_id"]
    token = env("META_SYSTEM_TOKEN")
    check_quota(ig_id, token)
    caption = text.get("caption", "")

    if content["content_type"] == "carousel" and len(urls) >= 2:
        children, kinds = [], []
        for u in urls[:10]:
            vid = u.lower().split("?")[0].endswith(VIDEO_SUFFIX)
            data = ({"media_type": "VIDEO", "video_url": u, "is_carousel_item": "true"} if vid
                    else {"image_url": u, "is_carousel_item": "true"})
            children.append(create(ig_id, token, data, "ig.carousel.child"))
            kinds.append(vid)
        for c, vid in zip(children, kinds):
            wait_ready(c, token, POLL_PLAN if vid else POLL_PLAN[:10])
        cid = create(ig_id, token, {"media_type": "CAROUSEL",
                                    "children": ",".join(children), "caption": caption},
                     "ig.carousel")
        job["_external_ref"] = cid
        wait_ready(cid, token)
        pid = publish_container(ig_id, token, cid)
        return PublishResult(pid, f"carousel of {len(children)} published")

    data = {"caption": caption}
    if content["content_type"] == "video":
        data.update({"media_type": "REELS", "video_url": urls[0], "share_to_feed": "true"})
    else:
        data["image_url"] = urls[0]
    cid = create(ig_id, token, data)
    job["_external_ref"] = cid          # saved to the ledger immediately by the caller
    wait_ready(cid, token)
    return PublishResult(publish_container(ig_id, token, cid), "published")


def verify(job, account):
    """IN_DOUBT recovery. Returns the post reference if it IS on Instagram,
    None if it definitely is not. Raises if Instagram can't be asked right now."""
    cid = job.get("external_ref")
    if not cid:
        return None                       # no container was ever created
    st = http("GET", f"{GRAPH}/{cid}",
              params={"fields": "status_code", "access_token": env("META_SYSTEM_TOKEN")},
              where="ig.verify").json()
    if st.get("status_code") == "PUBLISHED":
        return f"container:{cid}"
    return None
