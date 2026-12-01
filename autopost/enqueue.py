#!/usr/bin/env python3
"""Add or update items in the autopost queue (run by the Claude content agent).

usage: enqueue.py <queue-clone-dir> <item.json> [media files...]

item.json: {"id","type","post_at","caption"} (+ optional "media_kinds" list).
Media files are copied to media/<id>/<n>.<ext> in the given order; PNG images
are converted to JPEG (Instagram only accepts JPEG). Then it commits and pushes.

To clone the queue:
  git clone -q --depth 20 --branch autopost https://github.com/tommydimillo-ops/howitreallyworks-autopost q
"""
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path


def main():
    q, item_path, files = Path(sys.argv[1]), Path(sys.argv[2]), [Path(f) for f in sys.argv[3:]]
    item = json.loads(item_path.read_text())
    iid = item["id"]
    qfile = q / "queue" / f"{iid}.json"
    old = json.loads(qfile.read_text()) if qfile.exists() else {}
    if old.get("status") in ("posting", "posted"):
        print(f"{iid} already {old['status']}, not changed")
        return
    if files:
        mdir = q / "media" / iid
        shutil.rmtree(mdir, ignore_errors=True)
        mdir.mkdir(parents=True)
        media = []
        for n, f in enumerate(files, 1):
            ext = f.suffix.lower()
            if ext in (".mp4", ".mov"):
                dst = mdir / f"{n}.mp4"
                shutil.copy(f, dst)
                kind = "video"
            else:
                dst = mdir / f"{n}.jpg"
                if ext in (".jpg", ".jpeg"):
                    shutil.copy(f, dst)
                else:
                    from PIL import Image
                    Image.open(f).convert("RGB").save(dst, "JPEG", quality=92)
                kind = "image"
            media.append({"file": str(dst.relative_to(q)), "kind": kind})
        item["media"] = media
    else:
        item["media"] = old.get("media", [])
    item.setdefault("status", "queued")
    item.pop("media_kinds", None)
    qfile.parent.mkdir(parents=True, exist_ok=True)
    qfile.write_text(json.dumps({**old, **item}, indent=1, ensure_ascii=False))

    def git(*a, check=True):
        return subprocess.run(["git", "-C", str(q), *a], check=check, capture_output=True, text=True)
    git("add", "-A")
    if not git("status", "--porcelain").stdout.strip():
        print("no change")
        return
    git("commit", "-q", "-m", f"queue: {iid}")
    for _ in range(4):
        if git("push", "-q", "origin", "HEAD:autopost", check=False).returncode == 0:
            print(f"queued {iid}")
            return
        git("pull", "-q", "--rebase", "origin", "autopost", check=False)
        time.sleep(3)
    sys.exit("push failed")


if __name__ == "__main__":
    main()
