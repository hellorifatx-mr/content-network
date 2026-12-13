"""Asset library (NEW FILE, Page 24): photos, carousels, stories and extra videos that
live in a SECOND Google Drive account, in three or four drop folders per category -
never one folder per post.

  Assets/<category_code>/Singles/    each image = one photo post
                         Carousels/  files named  name (1).jpg  name (2).mp4 ... = one carousel
                         Stories/    each image or video = one story
                         Videos/     extra videos for Reels / Shorts / Pins

The robot (service account) must be an Editor of the Assets folder: it only CREATES the
missing sub-folders. It never deletes, renames or moves your files.
Secret ASSETS_ROOT_ID = the id of the Assets folder (several ids, comma separated, if
one account gets full). No secret = the library is off and nothing changes.
"""
import csv, hashlib, io, json, os, pathlib, re, shutil, subprocess
from datetime import datetime, timedelta, timezone
from . import captions, db, drive as drv, schedule as sch
from .util import LOG, iso, now_utc

IMG = {".jpg", ".jpeg", ".png", ".webp", ".heic", ".heif"}
VID = {".mp4", ".mov", ".m4v", ".webm"}
FOLDER_KIND = {"singles": "single", "single": "single", "carousels": "carousel",
               "carousel": "carousel", "stories": "story", "story": "story",
               "videos": "video", "video": "video"}
CREATE_NAMES = ["Singles", "Carousels", "Stories", "Videos"]
SETTLE_MIN = int(os.environ.get("ASSET_SETTLE_MIN") or "30")   # file must be this old
MAX_SLIDES = 10
STATUS_DIR = pathlib.Path("data/export/assets")
TMP = pathlib.Path("tmp")
FOLDER_MIME = "application/vnd.google-apps.folder"
_NUM = re.compile(r"^(?P<base>.+?)(?:[\s._\-]+\(?|\s*\()(?P<num>\d{1,3})\)?$")


def roots():
    return [x.strip() for x in os.environ.get("ASSETS_ROOT_ID", "").split(",") if x.strip()]


def is_asset(con, content_id) -> bool:
    return con.execute("SELECT 1 FROM asset_items WHERE content_id=?",
                       (content_id,)).fetchone() is not None


def norm_name(s) -> str:
    return re.sub(r"\s+", " ", str(s or "").strip().lower())


def car_id(category, name) -> str:
    return "car_" + hashlib.sha1(f"{category}|{norm_name(name)}".encode()).hexdigest()[:16]


# ------------------------------------------------------------------ Drive helpers
def _children(parent, only_folders=False):
    q = f"'{parent}' in parents and trashed=false"
    if only_folders:
        q += f" and mimeType='{FOLDER_MIME}'"
    return drv._list(q, "nextPageToken, files(id,name,mimeType,size,md5Checksum,"
                        "modifiedTime,createdTime)")


def _create_folder(parent, name):
    """Needs Editor access. Returns the new folder id or None."""
    try:
        from google.oauth2 import service_account
        from googleapiclient.discovery import build
        creds = service_account.Credentials.from_service_account_info(
            json.loads(os.environ["GOOGLE_SA_JSON"]),
            scopes=["https://www.googleapis.com/auth/drive"])
        svc = build("drive", "v3", credentials=creds, cache_discovery=False)
        f = svc.files().create(body={"name": name, "mimeType": FOLDER_MIME,
                                     "parents": [parent]}, fields="id",
                               supportsAllDrives=True).execute()
        LOG.info("assets: created folder %s", name)
        return f["id"]
    except Exception as e:
        LOG.warning("assets: could not create folder '%s' (%s). Share the Assets folder "
                    "with the robot as EDITOR, or create the folder yourself.", name,
                    str(e)[:150])
        return None


# ------------------------------------------------------------------ grouping (pure)
def split_number(stem):
    """'beach (2)' -> ('beach', 2)   'tips-3' -> ('tips', 3)   'IMG_4821' -> (None, None)"""
    m = _NUM.match(stem.strip())
    if not m:
        return None, None
    return m.group("base").strip(), int(m.group("num"))


def group_carousels(files, auto_size=0, known_ids=()):
    """files: Drive file dicts. Returns [{name, files:[ordered], status, note}] where
    status is READY / MISSING / ONLY_ONE / NEEDS_NUMBER / WAITING_MORE."""
    groups, loose = {}, []
    for f in sorted(files, key=lambda x: x["name"].lower()):
        stem = pathlib.Path(f["name"]).stem
        base, num = split_number(stem)
        if base is None:
            loose.append(f)
            continue
        g = groups.setdefault(norm_name(base), {"name": base, "members": []})
        g["members"].append((num, f))
    out = []
    for g in groups.values():
        mem = sorted(g["members"], key=lambda t: (t[0], t[1]["name"]))
        nums = [n for n, _ in mem]
        if len(mem) == 1:
            out.append({"name": g["name"], "files": [mem[0][1]], "status": "ONLY_ONE",
                        "note": "only 1 file - posted as a single photo"})
            continue
        if len(set(nums)) != len(nums):
            out.append({"name": g["name"], "files": [f for _, f in mem], "status": "MISSING",
                        "note": "two files have the same number"})
            continue
        exp = list(range(1, len(mem) + 1))
        if nums != exp:
            missing = [str(x) for x in range(1, max(nums) + 1) if x not in nums]
            out.append({"name": g["name"], "files": [f for _, f in mem], "status": "MISSING",
                        "note": f"MISSING ({', '.join(missing) or '1'}) - waiting for the "
                                f"missing number(s)"})
            continue
        note = ""
        files_ = [f for _, f in mem]
        if len(files_) > MAX_SLIDES:
            files_, note = files_[:MAX_SLIDES], f"{len(mem)} files - only the first {MAX_SLIDES} are used"
        out.append({"name": g["name"], "files": files_, "status": "READY", "note": note})
    if loose:
        known = set(known_ids)
        loose = [f for f in loose if f["id"] not in known]
        if auto_size and auto_size >= 2:
            for i in range(0, len(loose), auto_size):
                chunk = loose[i:i + auto_size]
                nm = pathlib.Path(chunk[0]["name"]).stem
                if len(chunk) == auto_size:
                    out.append({"name": nm, "files": chunk, "status": "READY",
                                "note": f"auto group of {auto_size}"})
                else:
                    out.append({"name": nm, "files": chunk, "status": "WAITING_MORE",
                                "note": f"WAITING: needs {auto_size - len(chunk)} more file(s)"})
        else:
            for f in loose:
                out.append({"name": pathlib.Path(f["name"]).stem, "files": [f],
                            "status": "NEEDS_NUMBER",
                            "note": "NEEDS NUMBER - name it like  holiday (1).jpg  or set "
                                    "carousel_auto_size in the Cockpit"})
    return out


# ------------------------------------------------------------------ scan
def _settled(files, now):
    newest = None
    for f in files:
        t = f.get("modifiedTime") or f.get("createdTime")
        if t:
            d = datetime.strptime(t[:19], "%Y-%m-%dT%H:%M:%S").replace(tzinfo=timezone.utc)
            newest = d if newest is None or d > newest else newest
    return newest is None or (now - newest) >= timedelta(minutes=SETTLE_MIN), newest


def _has_jobs(con, cid):
    return con.execute("SELECT 1 FROM jobs WHERE content_id=? LIMIT 1", (cid,)).fetchone() is not None


def _save_item(con, cat, cid, kind, name, folder, files, ctype, status, note, cap, md5=None,
               created=None, newest=None):
    """Writes content + asset_items for one item. Never changes an item that already
    has jobs (it is sealed) except to record removal."""
    now = iso(now_utc())
    sealed = _has_jobs(con, cid)
    row = con.execute("SELECT state FROM content WHERE content_id=?", (cid,)).fetchone()
    files_json = json.dumps([{"id": f["id"], "name": f["name"],
                              "mime": f.get("mimeType", "")} for f in files])
    if sealed and row:
        old = con.execute("SELECT files_json FROM asset_items WHERE content_id=?", (cid,)).fetchone()
        if old and old[0] and old[0] != files_json and kind == "carousel":
            note = "LATE FILE - this carousel was already planned; new files are ignored"
        con.execute("""UPDATE asset_items SET note=?, seen_utc=? WHERE content_id=?""",
                    (note or None, now, cid))
        if row[0] == "REMOVED":                      # it came back
            con.execute("UPDATE content SET state='READY' WHERE content_id=?", (cid,))
        return "sealed"
    if status in ("QUEUED",) and kind != "story":
        state = "READY" if cap["caption_source"] != "none" else "NEEDS_CAPTION"
        if state == "NEEDS_CAPTION":
            status, note = "NEEDS_CAPTION", note or "no caption: add a row to captions/<category>.csv"
    elif status == "QUEUED":
        state = "READY"
    elif status == "DUPLICATE":
        state = "DUPLICATE"
    else:
        state = "ASSET_WAIT"
    res = db.upsert_content(con, {
        "content_id": cid, "category_code": cat, "filename": name, "content_type": ctype,
        "mime": files[0].get("mimeType") if files else None,
        "size_bytes": sum(int(f.get("size") or 0) for f in files), "md5": md5,
        "caption": cap.get("caption", ""), "title": cap.get("title", ""),
        "hashtags": cap.get("hashtags", ""), "link": cap.get("link", ""),
        "caption_source": cap.get("caption_source", ""), "state": state,
        "duplicate_of": cap.get("duplicate_of")})
    if res == "inserted" and created:
        con.execute("UPDATE content SET first_seen_at=? WHERE content_id=?", (created, cid))
    con.execute("""INSERT INTO asset_items(content_id,category_code,kind,name,folder,n_files,
        status,note,files_json,newest_utc,seen_utc) VALUES(?,?,?,?,?,?,?,?,?,?,?)
        ON CONFLICT(content_id) DO UPDATE SET kind=excluded.kind,name=excluded.name,
        folder=excluded.folder,n_files=excluded.n_files,status=excluded.status,
        note=excluded.note,files_json=excluded.files_json,newest_utc=excluded.newest_utc,
        seen_utc=excluded.seen_utc""",
        (cid, cat, kind, name, folder, len(files), status, note or None, files_json,
         newest.strftime("%Y-%m-%dT%H:%M:%SZ") if newest else None, now))
    return res


def _caption(code, cat, meta, index, name, kind):
    if kind == "story":
        return {"caption": "", "title": "", "hashtags": "", "link": "", "caption_source": "story"}
    row = hit = None
    for key in (name, pathlib.Path(name).stem, name + ".jpg", name + ".mp4"):
        row, hit = captions.lookup(meta, index, key)
        if hit:
            break
    return captions.resolve(name if pathlib.Path(name).suffix else name + ".jpg", row, cat)


def scan(con, cfg, now=None):
    """Reads every Assets root. Returns counters. Never raises for one bad folder."""
    stats = {"items": 0, "new": 0, "waiting": 0, "removed": 0, "folders_created": 0, "dupe": 0}
    rts = roots()
    if not rts:
        LOG.info("assets: ASSETS_ROOT_ID is not set - asset library is off")
        return stats
    now = now or now_utc()
    cats = {sch.norm(c.get("category_code")): c for c in cfg.get("categories", [])}
    accts = cfg.get("accounts", [])
    for root in rts:
        try:
            top = {sch.norm(f["name"]): f for f in _children(root, True)
                   if not f["name"].startswith(("_", "zz-"))}
        except Exception as e:
            LOG.warning("assets: cannot read root %s (%s)", root, str(e)[:150])
            continue
        for code_n, cat in cats.items():
            code = cat["category_code"]
            wants = any(str(cat.get(f"{t}_rate") or "").strip() for t in ("photo", "carousel", "story")) \
                or any(str(a.get(f"{t}_rate") or "").strip() for a in accts
                       if sch.norm(a.get("category_code")) == code_n
                       for t in ("photo", "carousel", "story"))
            cf = top.get(code_n)
            if not cf and wants:
                fid = _create_folder(root, code)
                if fid:
                    cf = {"id": fid, "name": code}
                    stats["folders_created"] += 1
            if not cf:
                continue
            try:
                subs = {FOLDER_KIND.get(sch.norm(f["name"])): f for f in _children(cf["id"], True)
                        if FOLDER_KIND.get(sch.norm(f["name"]))}
            except Exception as e:
                LOG.warning("assets: %s: cannot list folders (%s)", code, str(e)[:120])
                continue
            if wants:
                for nm in CREATE_NAMES:
                    k = FOLDER_KIND[nm.lower()]
                    if k not in subs:
                        fid = _create_folder(cf["id"], nm)
                        if fid:
                            subs[k] = {"id": fid, "name": nm}
                            stats["folders_created"] += 1
            _scan_category(con, cfg, cat, subs, now, stats)
    return stats


def _scan_category(con, cfg, cat, subs, now, stats):
    code = cat["category_code"]
    meta = captions.load_repo_captions(code)
    index = captions.build_index(meta)
    auto = sch.to_int(cat.get("carousel_auto_size"), 0)
    seen, scanned_kinds = set(), set()
    known = set()
    for r in con.execute("""SELECT files_json FROM asset_items a WHERE category_code=? AND
            kind='carousel' AND (status='QUEUED' OR EXISTS
            (SELECT 1 FROM jobs j WHERE j.content_id=a.content_id))""", (code,)).fetchall():
        for f in json.loads(r[0] or "[]"):
            known.add(f["id"])

    def dupe_of(cid, md5, kind):
        if not md5:
            return None
        r = con.execute("""SELECT c.content_id FROM content c JOIN asset_items a USING(content_id)
            WHERE c.category_code=? AND c.md5=? AND a.kind=? AND c.content_id!=?
            AND c.state!='DUPLICATE' ORDER BY c.first_seen_at LIMIT 1""",
                        (code, md5, kind, cid)).fetchone()
        return r[0] if r and not _has_jobs(con, cid) else None

    for kind, folder in subs.items():
        try:
            files = [f for f in _children(folder["id"]) if not f["name"].startswith("_")
                     and f.get("mimeType") != FOLDER_MIME]
        except Exception as e:
            LOG.warning("assets: %s/%s: cannot list files (%s)", code, folder["name"], str(e)[:120])
            continue
        scanned_kinds.add(kind)
        if kind == "carousel":
            settled, newest = _settled(files, now)
            for g in group_carousels([f for f in files if pathlib.Path(f["name"]).suffix.lower() in IMG | VID],
                                     auto, known):
                st = g["status"]
                gs, gnew = _settled(g["files"], now)
                if st == "ONLY_ONE":
                    f = g["files"][0]
                    cid, st2, note = f["id"], ("QUEUED" if gs else "WAITING"), g["note"]
                    ctype = "image" if pathlib.Path(f["name"]).suffix.lower() in IMG else "video"
                    cap = _caption(code, cat, meta, index, f["name"], "single")
                    seen.add(cid)
                    _save_item(con, code, cid, "single", f["name"], folder["name"], [f], ctype,
                               st2, note, cap, f.get("md5Checksum"), f.get("createdTime"), gnew)
                    stats["items"] += 1
                    continue
                cid = car_id(code, g["name"])
                seen.add(cid)
                if st == "READY" and not gs:
                    st, g["note"] = "WAITING", "files were uploaded a moment ago - waiting " \
                                               f"{SETTLE_MIN} min to be sure the upload finished"
                elif st == "READY":
                    st = "QUEUED"
                cap = _caption(code, cat, meta, index, g["name"], "carousel")
                created = min((f.get("createdTime") for f in g["files"] if f.get("createdTime")), default=None)
                r = _save_item(con, code, cid, "carousel", g["name"], folder["name"], g["files"],
                               "carousel", st, g["note"], cap, None, created, gnew)
                stats["items"] += 1
                stats["waiting"] += st != "QUEUED"
                stats["new"] += r == "inserted"
            continue
        for f in files:
            ext = pathlib.Path(f["name"]).suffix.lower()
            if ext not in IMG | VID:
                continue
            cid = f["id"]
            seen.add(cid)
            is_img = ext in IMG
            wrong = (kind == "single" and not is_img) or (kind == "video" and is_img)
            ctype = "image" if is_img else "video"
            _, nw = _settled([f], now)
            ok, _ = _settled([f], now)
            note = ""
            if wrong:
                st = "WRONG_FOLDER"
                note = ("a video in Singles - move it to Videos or Stories" if kind == "single"
                        else "a photo in Videos - move it to Singles or Stories")
            elif not ok:
                st, note = "WAITING", "uploaded a moment ago - checking again later"
            else:
                st = "QUEUED"
            cap = _caption(code, cat, meta, index, f["name"], kind)
            d = dupe_of(cid, f.get("md5Checksum"), kind) if st == "QUEUED" else None
            if d:
                st, note = "DUPLICATE", f"same file as {d}"
                cap["duplicate_of"] = d
                stats["dupe"] += 1
            r = _save_item(con, code, cid, kind, f["name"], folder["name"], [f], ctype, st,
                           note, cap, f.get("md5Checksum"), f.get("createdTime"), nw)
            stats["items"] += 1
            stats["waiting"] += st not in ("QUEUED",)
            stats["new"] += r == "inserted"

    # items that vanished from a folder we could read
    for r in con.execute("SELECT content_id, kind FROM asset_items WHERE category_code=? "
                         "AND status!='REMOVED'", (code,)).fetchall():
        if r[1] in scanned_kinds and r[0] not in seen:
            con.execute("UPDATE asset_items SET status='REMOVED', note='file removed from Drive' "
                        "WHERE content_id=?", (r[0],))
            con.execute("UPDATE content SET state='REMOVED' WHERE content_id=?", (r[0],))
            stats["removed"] += 1


# ------------------------------------------------------------------ download
def _trim(path, seconds):
    try:
        d = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                  "-of", "default=nw=1:nk=1", str(path)], capture_output=True,
                                 text=True, timeout=60).stdout.strip() or 0)
        if d <= seconds + 0.5:
            return path
        out = path.with_name(path.stem + "-t.mp4")
        r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(path), "-t", str(seconds),
                            "-c:v", "libx264", "-preset", "veryfast", "-crf", "18", "-c:a", "aac",
                            "-movflags", "+faststart", str(out)], capture_output=True, timeout=900)
        if r.returncode == 0 and out.exists():
            path.unlink(missing_ok=True)
            out.replace(path.with_suffix(".mp4"))
            return path.with_suffix(".mp4")
    except Exception as e:
        LOG.warning("could not trim %s: %s", path.name, e)
    return path


def download(con, item, tag=""):
    """Returns ONE file (single / story / video) or a FOLDER of numbered files (carousel).
    Images are converted to JPEG and fitted for the platform of this job."""
    from . import tiktok_photos, tiktok_source
    r = con.execute("SELECT kind, files_json FROM asset_items WHERE content_id=?",
                    (item["content_id"],)).fetchone()
    kind, files = r["kind"], json.loads(r["files_json"] or "[]")
    if not files:
        raise ValueError(f"asset {item['content_id']} has no files")
    platform = tiktok_source._job_platform(con, tag) or ""
    TMP.mkdir(exist_ok=True)
    work = TMP / f"{item['content_id']}-{tag}-w"
    out_dir = TMP / f"{item['content_id']}-{tag}"
    shutil.rmtree(work, ignore_errors=True)
    shutil.rmtree(out_dir, ignore_errors=True)
    work.mkdir(parents=True)
    raws = []
    try:
        for i, f in enumerate(files, 1):
            p = drv.download(f["id"], f["name"], tag=f"{tag}-{i}")
            raws.append((i, p))
        if kind == "carousel":
            out_dir.mkdir(parents=True)
            imgs = [(i, p) for i, p in raws if p.suffix.lower() in IMG]
            tiktok_photos.prepare([p for _, p in imgs], platform, out_dir, many=True,
                                  numbers=[i for i, _ in imgs])
            for i, p in raws:
                if p.suffix.lower() in VID:
                    p = _trim(p, 60)
                    shutil.move(str(p), out_dir / f"{i:02}{p.suffix.lower()}")
            return out_dir
        i, p = raws[0]
        if p.suffix.lower() in IMG:
            out_dir.mkdir(parents=True)
            prepared = tiktok_photos.prepare([p], platform, out_dir, many=False)
            dest = TMP / f"{item['content_id']}-{tag}.jpg"
            prepared[0].replace(dest)
            shutil.rmtree(out_dir, ignore_errors=True)
            return dest
        return p
    finally:
        shutil.rmtree(work, ignore_errors=True)
        for _, p in raws:
            if kind == "carousel" or p.suffix.lower() in IMG:
                p.unlink(missing_ok=True)


# ------------------------------------------------------------------ status files
COLS = ["kind", "name", "files", "status", "facebook", "instagram", "youtube", "pinterest",
        "facebook_story", "instagram_story", "note"]


def _fmt(ts):
    return ts.replace("T", " ").replace("Z", " UTC") if ts else ""


def _cell(con, cid, platform):
    j = con.execute("""SELECT state, slot_at_utc, published_at_utc, last_error FROM jobs
        WHERE content_id=? AND platform=? ORDER BY job_id DESC LIMIT 1""",
                    (cid, platform)).fetchone()
    if not j:
        return ""
    if j["state"] == "PUBLISHED":
        return "PUBLISHED " + _fmt(j["slot_at_utc"] if platform in ("facebook", "youtube")
                                   else j["published_at_utc"])
    if j["state"] in ("SCHEDULED", "RETRY_WAIT", "PUBLISHING", "IN_DOUBT"):
        return f"{j['state']} for " + _fmt(j["slot_at_utc"])
    return f"{j['state']}: {(j['last_error'] or '')[:80]}"


def export_status(con):
    """data/export/assets/<category>.csv - one row per asset. Never raises."""
    try:
        STATUS_DIR.mkdir(parents=True, exist_ok=True)
        cats = [r[0] for r in con.execute("SELECT DISTINCT category_code FROM asset_items").fetchall()]
        for code in cats:
            buf = io.StringIO()
            w = csv.writer(buf)
            w.writerow(COLS)
            for a in con.execute("SELECT * FROM asset_items WHERE category_code=? "
                                 "ORDER BY kind, lower(name)", (code,)).fetchall():
                cid = a["content_id"]
                per = {p: _cell(con, cid, p) for p in ("facebook", "instagram", "youtube",
                                                       "pinterest", "facebook_story", "instagram_story")}
                vals = [v for v in per.values() if v]
                if a["status"] not in ("QUEUED",):
                    status = a["status"]
                elif vals and all(v.startswith("PUBLISHED") for v in vals):
                    status = "PUBLISHED"
                elif any(v.startswith("PUBLISHED") for v in vals):
                    status = "PARTLY PUBLISHED"
                elif any(v.split(" ")[0] in ("SCHEDULED", "RETRY_WAIT", "PUBLISHING", "IN_DOUBT")
                         for v in vals):
                    status = "PLANNED"
                elif vals:
                    status = "NEEDS REVIEW"
                else:
                    status = "QUEUED"
                w.writerow([a["kind"], a["name"], a["n_files"], status, per["facebook"],
                            per["instagram"], per["youtube"], per["pinterest"],
                            per["facebook_story"], per["instagram_story"], a["note"] or ""])
            target = STATUS_DIR / f"{code}.csv"
            new_text = buf.getvalue()
            if target.exists() and target.read_text(encoding="utf-8-sig") == new_text:
                continue
            target.write_text(new_text, encoding="utf-8-sig")
    except Exception as e:
        LOG.warning("could not write asset status files: %s", e)
