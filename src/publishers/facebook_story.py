"""Facebook Page STORIES (NEW FILE, Page 23). Always live - Facebook has no story
scheduling through the API. Photo story: upload unpublished photo -> photo_stories.
Video story (max 60 s, cut automatically): video_stories start -> upload -> finish.
A carousel becomes up to STORY_MAX_FRAMES photo stories."""
import os, pathlib
from ..lib.util import ApiError, http
from .base import PublishResult
from . import facebook as fb

GRAPH = fb.GRAPH
MAX_FRAMES = int(os.environ.get("STORY_MAX_FRAMES") or "5")


def publish(job, content, account, text, media, spec, publish_at=None, **_):
    page_id = account["platform_id"]
    token = fb.page_token(page_id)
    media = pathlib.Path(media)
    if content["content_type"] == "video":
        r = http("POST", f"{GRAPH}/{page_id}/video_stories",
                 data={"upload_phase": "start", "access_token": token},
                 where="fbs.video.start").json()
        vid, upload_url = r["video_id"], r["upload_url"]
        job["_external_ref"] = vid
        fb.upload_reel_bytes(upload_url, token, media)
        j = http("POST", f"{GRAPH}/{page_id}/video_stories",
                 data={"upload_phase": "finish", "video_id": vid, "access_token": token},
                 where="fbs.video.finish").json()
        return PublishResult(j.get("post_id") or vid, "video story published")
    files = (sorted(f for f in media.iterdir() if f.is_file())
             if media.is_dir() else [media])[:MAX_FRAMES]
    if not files:
        raise ApiError(400, "no image for the story", "fbs.setup")
    ids = []
    for f in files:
        photo_id = fb.upload_unpublished_photo(page_id, token, f)
        j = http("POST", f"{GRAPH}/{page_id}/photo_stories",
                 data={"photo_id": photo_id, "access_token": token},
                 where="fbs.photo").json()
        ids.append(j.get("post_id") or photo_id)
    return PublishResult(ids[0], f"photo story published ({len(ids)} frame(s))")


def verify(job, account):
    return fb.verify(job, account)
