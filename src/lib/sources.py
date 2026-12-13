"""Where a post's media comes from.

Google Drive items -> drive.download()                (exactly as before)
TikTok link items  -> tiktok_source.download_media()  (ids starting 'tiktok_')
                      video = one .mp4, photo post = one .jpg or a folder of .jpg
Page 23: files() and cleanup() also understand a carousel folder.
Page 24: items of the asset library (photos, carousels, stories) come from lib/assets.py.
"""
import pathlib, shutil
from . import assets, drive, tiktok_source


def download(con, item, tag=""):
    if tiktok_source.is_tiktok(item["content_id"]):
        return tiktok_source.download_media(con, item, tag)
    if assets.is_asset(con, item["content_id"]):          # Page 24: second-Drive library
        return assets.download(con, item, tag)
    return drive.download(item["content_id"], item["filename"], tag=tag)


def files(path) -> list:
    """The media file(s) of one post, in posting order."""
    p = pathlib.Path(path)
    if p.is_dir():
        return sorted(f for f in p.iterdir() if f.is_file() and not f.name.endswith(".part"))
    return [p]


def size(path) -> int:
    return sum(f.stat().st_size for f in files(path))


def cleanup(path):
    if not path:
        return
    p = pathlib.Path(path)
    if p.is_dir():
        shutil.rmtree(p, ignore_errors=True)
    elif p.exists():
        p.unlink(missing_ok=True)
