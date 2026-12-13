"""Download proof (NEW FILE, Page 23). Run it from GitHub: Actions -> verify_download.

Downloads ONE TikTok link with exactly the same code the bot uses, then writes:
  verify_output/<id>.mp4 (or the photos)   - the real file, to download and inspect
  verify_output/report.txt                 - measured facts about that file
The same report appears on the run's summary page. It changes nothing in the ledger.

What is measured comes from the FILE, not from tikwm:
  bytes on disk, SHA-256 fingerprint, resolution, codec, bitrate, fps, duration.
tikwm's own claim ("original size") is printed next to it so you can compare.
With compare = yes it also downloads the best NON-original copy (yt-dlp, then tikwm HD),
so you can see the difference side by side.
"""
import argparse, json, os, pathlib, subprocess, sys, shutil
from .lib import tiktok_source as tt, tiktok_alt as alt, tiktok_photos as photos
from .lib.util import setup_logging

OUT = pathlib.Path("verify_output")
lines = []


def say(x=""):
    print(x, flush=True)
    lines.append(x)


def probe(path):
    m = tt.measure(path)
    dur = ""
    try:
        j = json.loads(subprocess.run(["ffprobe", "-v", "quiet", "-print_format", "json",
                                       "-show_format", str(path)], capture_output=True,
                                      text=True, timeout=60).stdout or "{}")
        dur = j.get("format", {}).get("duration", "")
    except Exception:
        pass
    return m, dur


def show_file(title, path, provider, claimed=0):
    m, dur = probe(path)
    size = path.stat().st_size
    say(f"--- {title} ---")
    say(f"  source        : {provider}")
    say(f"  file          : {path.name}")
    say(f"  bytes on disk : {size:,}  ({size / 1e6:.2f} MB)   <- measured, not estimated")
    if claimed:
        pct = 100.0 * size / claimed if claimed else 0
        say(f"  tikwm says    : {claimed:,} bytes ({claimed / 1e6:.2f} MB)  -> match {pct:.1f}%")
    say(f"  SHA-256       : {tt._sha256(path)}")
    say(f"  resolution    : {m['width']}x{m['height']}")
    say(f"  codec         : {m['codec']}   bitrate {m['bitrate_kbps']} kbps   fps {m['fps']}")
    say(f"  duration      : {dur} s")
    if not shutil.which("ffprobe"):
        say("  (ffprobe missing on this runner - resolution/codec could not be measured)")


def main(argv=None):
    setup_logging()
    ap = argparse.ArgumentParser()
    ap.add_argument("--url", required=True)
    ap.add_argument("--compare", default="yes")
    a = ap.parse_args(argv)
    OUT.mkdir(exist_ok=True)
    url = tt.clean_url(a.url)
    say(f"Link: {url}")
    full = alt.final_url(url)
    say(f"Full link: {full}")
    try:
        info = tt.resolve_any(url)
    except Exception as e:
        info = {}
        say(f"Could not read the link details: {e}")
    kind = "photo" if (info.get("is_photo") or "/photo/" in full) else "video"
    say(f"Type: {kind.upper()}   details from: {info.get('provider', '-')}")
    say(f"tikwm reachable this run: {'yes' if alt.tikwm_ok() else 'NO (backup sources used)'}")
    say("")
    rc = 0
    if kind == "photo":
        raw = OUT / "raw"
        try:
            files, provider = photos.get_images(url, raw, tt.resolve)
            say(f"{len(files)} photo(s) downloaded from {provider}")
            from PIL import Image
            for f in files:
                with Image.open(f) as im:
                    say(f"  {f.name}: {im.size[0]}x{im.size[1]} {im.format} "
                        f"{f.stat().st_size / 1e3:.0f} KB sha256 {tt._sha256(f)[:16]}...")
        except Exception as e:
            say(f"PHOTO DOWNLOAD FAILED: {e}")
            rc = 1
    else:
        vid = info.get("video_id") or "video"
        dest = OUT / f"{vid}-as-posted.mp4"
        try:
            path, rendition, label, expected, provider = tt.fetch_video(
                url, dest, "original_only")
            show_file(f"WHAT THE BOT DOWNLOADS ({label})", path, provider, expected)
            say("  (Facebook gets exactly this file. Instagram gets it too, unless it is over")
            say("   Instagram's limits - then a high-quality fitted copy, shown in the status file)")
        except Exception as e:
            say(f"ORIGINAL NOT AVAILABLE right now: {e}")
            say("(the bot would wait and retry, then use the best other copy)")
            rc = 1
        if a.compare.strip().lower() in ("yes", "y", "true", "1"):
            say("")
            alt_dest = OUT / f"{vid}-best-other-copy.mp4"
            try:
                try:
                    alt.ytdlp_download(full, alt_dest)
                    p2, e2 = "yt-dlp (best TikTok-served file)", 0
                except Exception as ye:
                    say(f"yt-dlp: {ye}")
                    hd = tt.resolve(url)
                    tt._stream(hd["hd_url"], alt_dest)
                    p2, e2 = "tikwm HD (TikTok 1080p re-encode)", hd.get("hd_size") or 0
                show_file("BEST NON-ORIGINAL COPY (for comparison)", alt_dest, p2, e2)
            except Exception as e:
                say(f"comparison copy not available: {e}")
    say("")
    say("HOW TO CHECK IT YOURSELF: download the artifact 'download-proof' from this run,")
    say("open the .mp4 in MediaInfo or VLC (Tools > Codec Information) and compare with")
    say("your own download. Same SHA-256 = byte-for-byte the same file. On Windows:")
    say("  certutil -hashfile \"C:\\path\\to\\your-video.mp4\" SHA256")
    (OUT / "report.txt").write_text(chr(10).join(lines) + chr(10), encoding="utf-8")
    p = os.environ.get("GITHUB_STEP_SUMMARY")
    if p:
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(chr(10).join(["```"] + lines + ["```"]) + chr(10))
    return rc


if __name__ == "__main__":
    sys.exit(main())
