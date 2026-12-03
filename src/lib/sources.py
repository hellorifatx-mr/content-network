"""Where a post's video file comes from (NEW FILE).

Google Drive items -> drive.download()                (exactly as before)
TikTok link items  -> tiktok_source.download_video()  (ids starting 'tiktok_')
"""
from . import drive, tiktok_source


def download(con, item, tag=""):
    if tiktok_source.is_tiktok(item["content_id"]):
        return tiktok_source.download_video(con, item, tag)
    return drive.download(item["content_id"], item["filename"], tag=tag)
