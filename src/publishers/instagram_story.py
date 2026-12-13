"""Instagram STORIES (NEW FILE, Page 23). Always posted live (Instagram has no
story scheduling). Video stories are cut to 59 s and images put on a 9:16 canvas
before upload (lib/stories.py). A carousel becomes up to STORY_MAX_FRAMES frames."""
import os
from ..lib.util import ApiError, env
from .base import PublishResult
from . import instagram as ig

MAX_FRAMES = int(os.environ.get("STORY_MAX_FRAMES") or "5")


def publish(job, content, account, text, media, spec, publish_at=None, staged_url=None,
            staged_urls=None):
    urls = list(staged_urls or ([staged_url] if staged_url else []))[:MAX_FRAMES]
    if not urls:
        raise ApiError(400, "instagram story requires a staged public URL", "igs.setup")
    ig_id = account["platform_id"]
    token = env("META_SYSTEM_TOKEN")
    ig.check_quota(ig_id, token, need=len(urls))
    ids = []
    for i, u in enumerate(urls):
        data = {"media_type": "STORIES"}
        data["video_url" if content["content_type"] == "video" else "image_url"] = u
        cid = ig.create(ig_id, token, data, "igs.container")
        if i == 0:
            job["_external_ref"] = cid
        ig.wait_ready(cid, token)
        ids.append(ig.publish_container(ig_id, token, cid))
    return PublishResult(ids[0], f"story published ({len(ids)} frame(s))")


def verify(job, account):
    return ig.verify(job, account)
