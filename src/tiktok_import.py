"""Import TikTok links into the content table (NEW FILE). Publishes nothing.

Put links in the repo, one file per category:   links/<category_code>.csv
Simplest form - just paste one link per line:
    https://www.tiktok.com/@you/video/7301234567890123456
    https://vt.tiktok.com/ZSabc123/
Optional columns (first line must then be the header):
    url,caption_mode,caption,hashtags
      caption_mode : original | gemini   (blank = category's tiktok_caption_mode,
                                          blank there too = original)
      caption      : your own caption (wins over TikTok's and Gemini's)
      hashtags     : extra hashtags added under the caption
Each link is imported ONCE. Re-running is safe: already-imported links are skipped
without calling tikwm. Imported videos are planned by plan.py like Drive videos.

ORDER (v2): the file is read top = NEWEST, bottom = OLDEST. Every import refreshes
each link's position, so you can add new links at the top or older ones at the
bottom of a file that is already running. A link you DELETE from the file is not
planned any more (posts already scheduled stay scheduled).
Status of every link: data/export/tiktok/<category_code>.csv (written by the bot).

Page 23:
- PHOTO posts are imported too: 1 photo = content type 'image', 2+ = 'carousel'
  (add image,carousel to the category's content_types to post them). Photo links that
  an older version marked FAILED ("photo post") are imported again automatically.
- if tikwm is down, the link details are read from TikTok itself (backup source),
  so new links never wait for tikwm.
"""
import csv, hashlib, io, pathlib, sys
from datetime import datetime, timezone
from collections import Counter
from .lib import db, sheets, tiktok_source as tt
from .lib.util import LOG, ApiError, iso, now_utc, run_id, setup_logging

LINKS_DIR = pathlib.Path("links")
MODES = {"original", "gemini"}


def read_links(path: pathlib.Path):
    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("cp1252", errors="replace")
        LOG.warning("%s is not UTF-8 - save it as 'CSV UTF-8' or edit on github.com", path)
    lines = [ln for ln in text.splitlines() if ln.strip()]
    if not lines:
        return []
    first = lines[0].strip().lower()
    rows = []
    if first.startswith("url") or first.startswith('"url'):
        for r in csv.DictReader(io.StringIO(chr(10).join(lines))):
            keys = {(k or "").strip().lower(): (v or "").strip() for k, v in r.items() if k}
            rows.append(keys)
    else:                                         # plain list of links
        for ln in lines:
            cell = next(csv.reader([ln]))[0] if ln.strip() else ""
            rows.append({"url": cell.strip()})
    return rows


def import_category(con, cat, path, stats):
    code = cat["category_code"]
    default_mode = (cat.get("tiktok_caption_mode") or "original").strip().lower()
    if default_mode not in MODES:
        default_mode = "original"
    seen_in_file = set()
    position = -1
    for row in read_links(path):
        url = tt.clean_url(row.get("url"))
        if not url:
            continue
        if url in seen_in_file:
            stats["dupe_in_file"] += 1
            continue
        seen_in_file.add(url)
        position += 1                             # 0 = top of the file = newest
        known = con.execute("SELECT content_id, status, note FROM tiktok_sources WHERE url=?",
                            (url,)).fetchone()
        if known and known["status"] == "FAILED" and \
                str(known["note"] or "").startswith("photo post"):
            con.execute("DELETE FROM tiktok_sources WHERE url=?", (url,))   # try again
            known = None
            stats["photo_retry"] += 1
        if known:                                 # already imported: refresh its place
            con.execute("""UPDATE tiktok_sources SET position=?, in_file=1, category_code=?
                WHERE url=?""", (position, code, url))
            stats["already"] += 1
            continue
        mode = (row.get("caption_mode") or default_mode).strip().lower()
        if mode not in MODES:
            LOG.warning("%s: unknown caption_mode '%s' for %s - using original",
                        code, mode, url)
            mode = "original"
        vid_guess = tt.video_id_from_url(url)
        bad_id = tt.PREFIX + "bad_" + hashlib.sha1(url.encode()).hexdigest()[:12]
        try:
            info = tt.resolve_any(url)
        except ApiError as e:
            if e.status == 404:                   # deleted / private / wrong link
                tt.record(con, bad_id, url, vid_guess, "", "", mode, "FAILED", str(e),
                          code, position)
                stats["failed"] += 1
                LOG.warning("%s: SKIPPED %s - %s", code, url, e)
            else:                                  # tikwm busy: try again next run
                stats["retry_later"] += 1
                LOG.warning("%s: tikwm busy for %s - will retry next import", code, url)
            continue
        is_photo = bool(info.get("is_photo")) or info.get("kind") == "photo" or \
            "/photo/" in url
        if not is_photo and info.get("provider", "tikwm") == "tikwm" and \
                not (info["hd_url"] or info["sd_url"]):
            tt.record(con, bad_id, url, info["video_id"], info["author"], info["caption"],
                      mode, "FAILED", "no video and no photos in this post", code, position)
            stats["not_video"] += 1
            LOG.warning("%s: SKIPPED %s - no video and no photos", code, url)
            continue
        n_img = len(info.get("images") or [])
        ctype = ("image" if n_img == 1 else "carousel") if is_photo else "video"
        cid = tt.PREFIX + (info["video_id"] or hashlib.sha1(url.encode()).hexdigest()[:16])
        if con.execute("SELECT 1 FROM content WHERE content_id=?", (cid,)).fetchone():
            # same video already imported through another link form
            tt.record(con, tt.PREFIX + "dup_" + hashlib.sha1(url.encode()).hexdigest()[:12],
                      url, info["video_id"], info["author"], "", mode, "DUPLICATE",
                      f"same video as {cid}", code, position)
            stats["already"] += 1
            continue

        original = info["caption"]
        caption, source = (row.get("caption") or "").strip(), "csv"
        if not caption and mode == "gemini":
            new = tt.gemini_rewrite(original)
            if new:
                caption, source = new, "gemini"
                stats["gemini"] += 1
            else:
                stats["gemini_fallback"] += 1
        if not caption:
            caption, source = original, "tiktok"
        if not caption:
            caption, source = (cat.get("default_caption") or ""), "default"
        state = "READY" if caption else "NEEDS_CAPTION"
        db.upsert_content(con, {
            "content_id": cid, "category_code": code,
            "filename": f"{cid}.jpg" if is_photo else f"{cid}.mp4", "content_type": ctype,
            "mime": "image/jpeg" if is_photo else "video/mp4",
            "size_bytes": int(info["hd_size"] or info["sd_size"] or 0), "md5": None,
            "caption": caption, "title": caption[:100],
            "hashtags": (row.get("hashtags") or "").strip(), "link": "",
            "caption_source": source, "state": state, "duplicate_of": None})
        tt.record(con, cid, url, info["video_id"], info["author"], original, mode,
                  "IMPORTED", (f"photo post, {n_img or '?'} image(s), " if is_photo else "")
                  + f"caption from {source}" + (f", details via {info['provider']}"
                  if info.get("provider", "tikwm") != "tikwm" else ""),
                  code, position, info["create_time"])
        if is_photo:
            stats["photos"] += 1
        if info["create_time"]:                   # real TikTok upload time (used in 'both')
            con.execute("UPDATE content SET first_seen_at=? WHERE content_id=?",
                        (iso(datetime.fromtimestamp(info["create_time"], timezone.utc)), cid))
        stats["imported"] += 1
        LOG.info("%s: imported TikTok %s (@%s, %ss, caption: %s)", code, info["video_id"],
                 info["author"], info["duration"], source)


def main() -> int:
    setup_logging()
    rid = run_id()
    cfg = sheets.load_config()
    con = db.connect()
    tt.ensure_table(con)
    db.start_run(con, "tiktok_import", rid)
    cats = {c["category_code"].strip().lower(): c for c in cfg["categories"]}
    stats = Counter()
    files = sorted(LINKS_DIR.glob("*.csv")) + sorted(LINKS_DIR.glob("*.txt"))
    done_files = set()
    if not files:
        LOG.info("no links/*.csv files - nothing to import")
    for path in files:
        cat = cats.get(path.stem.strip().lower())
        if not cat:
            LOG.warning("links/%s: no category with code '%s' in the Cockpit - skipped "
                        "(the file name must match a category_code)", path.name, path.stem)
            stats["unknown_file"] += 1
            continue
        try:
            import_category(con, cat, path, stats)
            done_files.add(cat["category_code"])
        except Exception as e:                    # one bad file never stops the others
            LOG.exception("links/%s failed: %s", path.name, e)
            stats["file_errors"] += 1
    # links that were deleted from a file are no longer planned
    for code in done_files:
        listed = set()
        path = next((f for f in files if f.stem.strip().lower() == code.strip().lower()), None)
        for row in read_links(path) if path else []:
            u = tt.clean_url(row.get("url"))
            if u:
                listed.add(u)
        for r in con.execute("SELECT url FROM tiktok_sources WHERE category_code=? AND in_file=1",
                             (code,)).fetchall():
            if r[0] not in listed:
                con.execute("UPDATE tiktok_sources SET in_file=0 WHERE url=?", (r[0],))
                stats["removed"] += 1
    tt.export_status(con)
    summary = (f"tiktok_import: {stats['imported']} imported, {stats['removed']} removed from "
               f"files, {stats['already']} already "
               f"imported, {stats['failed']} bad links, {stats['not_video']} not videos, "
               f"{stats['retry_later']} retry later, {stats['photos']} photo posts "
               f"({stats['photo_retry']} re-tried), {stats['gemini']} rewritten by Gemini, "
               f"{stats['gemini_fallback']} kept original (Gemini unavailable)")
    LOG.info(summary)
    db.end_run(con, rid, "ok" if not stats["file_errors"] else "partial", summary)
    con.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
