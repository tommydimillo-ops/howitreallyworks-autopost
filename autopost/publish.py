#!/usr/bin/env python3
"""How It Really Works autopilot publisher (@howitreallyworks.daily).

Runs inside GitHub Actions (see .github/workflows/autopost.yml). It reads the
queue on the `autopost` branch (checked out at $QUEUE_DIR) and publishes every
item whose post_at has passed to Instagram through the Instagram API with
Instagram Login (graph.instagram.com).

Queue item: $QUEUE_DIR/queue/<id>.json
{
  "id": "2026-11-28-weekend-lineup",
  "type": "reel" | "post" | "carousel" | "story",
  "post_at": "2026-11-28T17:30:00-05:00",
  "caption": "...",
  "media": [{"file": "media/<id>/1.jpg", "kind": "image" | "video"}],
  "status": "queued" | "cancelled" | "posting" | "posted" | "failed",
  ... results written by this script: ig_media_id, permalink, posted_at, error, attempts
}

Images must be JPEG. Videos are uploaded straight to Instagram (resumable
upload), so they never need a public URL. Images are fetched by Instagram from
raw.githubusercontent.com.

Modes:  publish.py run      publish due items, refresh token, clean old media
        publish.py check    only verify the token and print the account
"""
import base64
import datetime as dt
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

import requests

GRAPH = "https://graph.instagram.com"   # switched to graph.facebook.com automatically for EAA (system user) tokens
IG_USER_ID = os.environ.get("IG_USER_ID", "").strip() or "17841456348257356"  # @howitreallyworks.daily
APP_ID = os.environ.get("META_APP_ID", "").strip()
APP_SECRET = os.environ.get("META_APP_SECRET", "").strip()
QUEUE_DIR = Path(os.environ.get("QUEUE_DIR", "q"))
REPO = os.environ.get("GITHUB_REPOSITORY", "")
BRANCH = os.environ.get("QUEUE_BRANCH", "autopost")
TOKEN_KEY = os.environ.get("TOKEN_KEY", "")
BOOT_TOKEN = os.environ.get("IG_TOKEN", "").strip().strip("\"'").strip()
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"
MAX_ATTEMPTS = 3
LATE_LIMIT_H = 6          # never post something more than 6 h late
KEEP_MEDIA_DAYS = 3       # delete media of finished items after this

STATE = QUEUE_DIR / "state"
TOKEN_FILE = STATE / "token.enc"
TOKEN_META = STATE / "token_meta.json"
LOG = []


def log(msg):
    line = f"[{dt.datetime.now(dt.timezone.utc):%H:%M:%S}] {msg}"
    print(line, flush=True)
    LOG.append(line)


def now():
    return dt.datetime.now(dt.timezone.utc)


def parse_time(s):
    return dt.datetime.fromisoformat(s.replace("Z", "+00:00"))


# ---------------- token storage (encrypted in the public repo) ----------------

def _openssl(args, data):
    p = subprocess.run(["openssl", "enc", "-aes-256-cbc", "-pbkdf2", "-iter", "200000",
                        "-a", "-A", *args, "-pass", "env:TOKEN_KEY"],
                       input=data, capture_output=True, env={**os.environ, "TOKEN_KEY": TOKEN_KEY})
    if p.returncode != 0:
        raise RuntimeError("openssl failed: " + p.stderr.decode()[:200])
    return p.stdout


def load_token():
    if TOKEN_FILE.exists() and TOKEN_KEY:
        try:
            tok = _openssl(["-d"], TOKEN_FILE.read_bytes()).decode().strip()
            if tok:
                return tok, "stored"
        except Exception as e:  # wrong key or damaged file: fall back to the secret
            log(f"Stored token unreadable ({e}); using IG_TOKEN secret")
    if not BOOT_TOKEN:
        return None, "none"
    return BOOT_TOKEN, "secret"


def save_token(tok, expires_in):
    if not TOKEN_KEY:
        log("TOKEN_KEY secret missing: cannot store the refreshed token")
        return
    STATE.mkdir(parents=True, exist_ok=True)
    TOKEN_FILE.write_bytes(_openssl([], tok.encode()))
    TOKEN_META.write_text(json.dumps({
        "refreshed_at": now().isoformat(),
        "expires_at": (now() + dt.timedelta(seconds=int(expires_in or 0))).isoformat(),
    }, indent=1))


def maybe_refresh(tok, source):
    meta = json.loads(TOKEN_META.read_text()) if TOKEN_META.exists() else {}
    last = parse_time(meta["refreshed_at"]) if meta.get("refreshed_at") else None
    if source == "stored" and last and now() - last < dt.timedelta(days=5):
        return tok
    if not tok.startswith("IG"):
        return refresh_fb(tok, source)
    r = requests.get(f"{GRAPH}/refresh_access_token",
                     params={"grant_type": "ig_refresh_token", "access_token": tok}, timeout=30)
    if r.ok and r.json().get("access_token"):
        new = r.json()["access_token"]
        save_token(new, r.json().get("expires_in"))
        log("Token refreshed (valid ~60 more days)")
        return new
    log(f"Token refresh skipped/failed: {r.status_code} {r.text[:200]}")
    if source == "secret" and TOKEN_KEY:
        save_token(tok, 0)  # store it anyway so later runs read the repo copy
    return tok


def refresh_fb(tok, source):
    """EAA tokens (Instagram API with unified login) refresh through the Facebook Graph."""
    if APP_ID and APP_SECRET:
        r = requests.get("https://graph.facebook.com/oauth/access_token", params={
            "grant_type": "fb_exchange_token", "client_id": APP_ID,
            "client_secret": APP_SECRET, "fb_exchange_token": tok}, timeout=30)
        if r.ok and r.json().get("access_token"):
            new = r.json()["access_token"]
            save_token(new, r.json().get("expires_in") or 60 * 86400)
            log("Token refreshed (valid ~60 more days)")
            return new
        log(f"Token refresh failed: {r.status_code} {r.text[:200]}")
    else:
        log("META_APP_ID / META_APP_SECRET secrets not set: token can't renew itself")
    # record when it expires so the sync task can warn Tommy
    try:
        d = requests.get("https://graph.facebook.com/debug_token",
                         params={"input_token": tok, "access_token": tok}, timeout=30).json().get("data", {})
        exp = d.get("expires_at") or d.get("data_access_expires_at")
        if exp:
            left = (dt.datetime.fromtimestamp(exp, dt.timezone.utc) - now()).days
            log(f"Token expires in {left} days")
    except Exception:
        pass
    if source == "secret" and TOKEN_KEY:
        save_token(tok, 0)
    return tok


# ---------------- Instagram API ----------------

class IGError(Exception):
    pass


def api(method, path, tok, **params):
    url = path if path.startswith("http") else f"{GRAPH}/{path.lstrip('/')}"
    params["access_token"] = tok
    for attempt in range(3):
        r = requests.request(method, url, params=params if method == "GET" else None,
                             data=params if method != "GET" else None, timeout=120)
        if r.status_code >= 500 and attempt < 2:
            time.sleep(5 * (attempt + 1))
            continue
        try:
            body = r.json()
        except ValueError:
            body = {"raw": r.text[:300]}
        if not r.ok or "error" in body:
            err = body.get("error", body)
            raise IGError(f"{path.split('?')[0]}: {err.get('message', err) if isinstance(err, dict) else err}")
        return body
    raise IGError(f"{path}: server error")


def raw_url(rel):
    return f"https://raw.githubusercontent.com/{REPO}/{BRANCH}/{rel}"


def upload_video(container, tok, file):
    """Resumable upload of a local video to a container created with upload_type=resumable."""
    uri = container.get("uri")
    if not uri:
        raise IGError("no upload uri returned")
    data = file.read_bytes()
    r = requests.post(uri, data=data, timeout=600, headers={
        "Authorization": f"OAuth {tok}", "offset": "0", "file_size": str(len(data))})
    if not r.ok:
        raise IGError(f"video upload failed: {r.status_code} {r.text[:200]}")


def wait_ready(cid, tok, label):
    for _ in range(60):  # up to ~10 min
        s = api("GET", cid, tok, fields="status_code,status")
        code = s.get("status_code")
        if code == "FINISHED":
            return
        if code in ("ERROR", "EXPIRED"):
            raise IGError(f"{label} processing {code}: {s.get('status', '')}")
        time.sleep(10)
    raise IGError(f"{label} still processing after 10 min")


def make_container(uid, tok, m, kind, caption=None, carousel_item=False):
    """kind: 'REELS' | 'STORIES' | 'IMAGE' | 'VIDEO' (carousel video)."""
    file = QUEUE_DIR / m["file"]
    if not file.exists():
        raise IGError(f"missing media file {m['file']}")
    params = {}
    if caption is not None:
        params["caption"] = caption
    if carousel_item:
        params["is_carousel_item"] = "true"
    if m["kind"] == "video":
        if kind == "IMAGE":
            kind = "VIDEO"
        params["media_type"] = kind
        if kind == "REELS":
            params["share_to_feed"] = "true"
        try:
            c = api("POST", f"{uid}/media", tok, upload_type="resumable", **params)
            upload_video(c, tok, file)
        except IGError as e:
            log(f"  resumable upload failed ({e}); trying public URL")
            c = api("POST", f"{uid}/media", tok, video_url=raw_url(m["file"]), **params)
    else:
        if file.suffix.lower() not in (".jpg", ".jpeg"):
            raise IGError(f"{m['file']} is not a JPEG (Instagram needs JPEG)")
        if kind == "STORIES":
            params["media_type"] = "STORIES"
        c = api("POST", f"{uid}/media", tok, image_url=raw_url(m["file"]), **params)
    wait_ready(c["id"], tok, m["file"])
    return c["id"]


_KOKORO = {}


def make_voiceover(b, audio):
    """Free voiceover with Kokoro-82M (Apache 2.0, OK for commercial use), made on the runner.

    b["tts"] = {"engine": "kokoro", "voice": "am_fenrir", "lang": "a", "speed": 0.95,
                "lines": ["one spoken line per segment", ...]}
    Each line is spoken separately, so every frame's weight is set to that line's real length.
    """
    t = b["tts"]
    try:
        from kokoro import KPipeline  # noqa: F401
    except ImportError:
        log("  installing Kokoro voice model (first time only)")
        subprocess.run("sudo apt-get install -y -qq espeak-ng >/dev/null; "
                       "pip install -q torch --index-url https://download.pytorch.org/whl/cpu && "
                       "pip install -q 'kokoro>=0.9.4' soundfile",
                       shell=True, check=True, capture_output=True)
    from kokoro import KPipeline
    import numpy as np
    import soundfile as sf
    lang = t.get("lang", "a")
    pipe = _KOKORO.get(lang) or _KOKORO.setdefault(lang, KPipeline(lang_code=lang))
    sr, gap = 24000, np.zeros(int(24000 * 0.35), dtype=np.float32)
    lines, segs, chunks = t["lines"], b["segments"], []
    if len(lines) != len(segs):
        raise IGError("tts lines and segments differ in count")
    for line, seg in zip(lines, segs):
        a = np.concatenate([np.asarray(x, dtype=np.float32)
                            for _, _, x in pipe(line, voice=t.get("voice", "am_fenrir"),
                                                speed=t.get("speed", 0.95))])
        chunks += [a, gap]
        seg["weight"] = round((len(a) + len(gap)) / sr * 100)
    wav = audio.with_suffix(".wav")
    sf.write(str(wav), np.concatenate(chunks), sr)
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(wav), "-ar", "44100", "-b:a", "160k",
                    str(audio)], check=True)
    wav.unlink(missing_ok=True)
    log(f"  voiceover: Kokoro {t.get('voice')} ({len(lines)} lines)")


def build_video(item):
    """Stitch a Reel from frames + a voiceover URL (item["build"]), on the runner.

    build = {"audio_url": "...", "segments": [{"frame": "media/<id>/f01.png", "weight": 70}, ...]}
    Each frame is shown for a share of the voiceover length proportional to its
    weight (spoken characters), with a slow vertical drift. Writes media/<id>/1.mp4.
    """
    b = item["build"]
    if not shutil.which("ffmpeg") or not shutil.which("ffprobe"):
        log("  installing ffmpeg")
        subprocess.run("sudo apt-get update -qq && sudo apt-get install -y -qq ffmpeg",
                       shell=True, check=True, capture_output=True)
    work = QUEUE_DIR / "media" / item["id"]
    audio = work / "vo.mp3"
    if b.get("tts"):
        make_voiceover(b, audio)
    else:
        r = requests.get(b["audio_url"], timeout=120)
        if not r.ok or len(r.content) < 1000:
            raise IGError(f"voiceover download failed: {r.status_code}")
        audio.write_bytes(r.content)
    dur = float(subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                                "-of", "csv=p=0", str(audio)], capture_output=True, text=True,
                               check=True).stdout.strip())
    segs = b["segments"]
    total = sum(s["weight"] for s in segs)
    parts = []
    for i, s in enumerate(segs):
        d = dur * s["weight"] / total + (1.0 if i == len(segs) - 1 else 0)
        out = work / f"seg{i:02d}.mp4"
        vf = (f"scale=1134:2016,crop=1080:1920:(in_w-out_w)/2:(in_h-out_h)*t/{d:.3f},"
              "format=yuv420p")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-loop", "1", "-framerate", "30",
                        "-t", f"{d:.3f}", "-i", str(QUEUE_DIR / s["frame"]), "-vf", vf,
                        "-c:v", "libx264", "-preset", "veryfast", "-r", "30", str(out)], check=True)
        parts.append(out)
    lst = work / "parts.txt"
    lst.write_text("".join(f"file '{p.name}'\n" for p in parts))
    silent = work / "silent.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-f", "concat", "-safe", "0", "-i", str(lst),
                    "-c", "copy", str(silent)], check=True)
    final = work / "1.mp4"
    subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(silent), "-i", str(audio),
                    "-c:v", "copy", "-c:a", "aac", "-b:a", "160k", "-shortest",
                    "-movflags", "+faststart", str(final)], check=True)
    for p in parts + [lst, silent]:
        p.unlink(missing_ok=True)
    item["media"] = [{"file": str(final.relative_to(QUEUE_DIR)), "kind": "video"}]
    log(f"  built {final.name}: {dur:.1f}s voiceover, {len(segs)} frames")


def publish_item(item, uid, tok):
    if item.get("build") and not item.get("media"):
        build_video(item)
    t, media, cap = item["type"], item["media"], item.get("caption", "")
    if not media:
        raise IGError("no media")
    if t == "reel":
        cid = make_container(uid, tok, media[0], "REELS", caption=cap)
    elif t == "story":
        cid = make_container(uid, tok, media[0], "STORIES")
    elif t == "carousel" and len(media) > 1:
        kids = [make_container(uid, tok, m, "IMAGE", carousel_item=True) for m in media[:10]]
        c = api("POST", f"{uid}/media", tok, media_type="CAROUSEL",
                children=",".join(kids), caption=cap)
        wait_ready(c["id"], tok, "carousel")
        cid = c["id"]
    else:  # post (or a one-slide carousel)
        cid = make_container(uid, tok, media[0], "IMAGE", caption=cap)
    pub = api("POST", f"{uid}/media_publish", tok, creation_id=cid)
    mid = pub["id"]
    link = ""
    try:
        link = api("GET", mid, tok, fields="permalink").get("permalink", "")
    except IGError:
        pass
    return mid, link


# ---------------- git helpers ----------------

def git(*args, check=True):
    return subprocess.run(["git", "-C", str(QUEUE_DIR), *args], check=check,
                          capture_output=True, text=True)


def commit_push(msg):
    git("add", "-A")
    if not git("status", "--porcelain").stdout.strip():
        return
    git("commit", "-q", "-m", msg)
    for i in range(4):
        if git("push", "-q", "origin", f"HEAD:{BRANCH}", check=False).returncode == 0:
            return
        git("pull", "-q", "--rebase", "origin", BRANCH, check=False)
        time.sleep(3)
    raise SystemExit("git push failed")


def save(item, path):
    path.write_text(json.dumps(item, indent=1, ensure_ascii=False))


# ---------------- main ----------------

def run(check_only=False):
    global GRAPH
    tok, source = load_token()
    if tok and not tok.startswith("IG"):
        GRAPH = "https://graph.facebook.com"
    if not tok:
        log("No Instagram token yet (add the IG_TOKEN secret). Nothing posted.")
        if check_only:
            sys.exit(1)
        return
    if GRAPH.endswith("instagram.com"):
        me = api("GET", "me", tok, fields="user_id,username")
        uid = me.get("user_id") or me.get("id")
    else:
        uid = IG_USER_ID
        me = api("GET", uid, tok, fields="username")
    log(f"Logged in as @{me.get('username')} ({uid}), token from {source}")
    if check_only:
        return
    tok = maybe_refresh(tok, source)
    commit_push("autopost: token state")

    qdir = QUEUE_DIR / "queue"
    wait_min = int(os.environ.get("WAIT_MIN", "75"))        # how far ahead a run will wait for a post
    run_min = int(os.environ.get("RUN_MINUTES", "100"))      # how long one run may stay alive
    keepalive = os.environ.get("KEEPALIVE", "") == "1"       # idle until the deadline, then the workflow restarts itself
    deadline = now() + dt.timedelta(minutes=run_min)
    posted = failed = 0
    while True:
        git("pull", "-q", "--rebase", "origin", BRANCH, check=False)  # new Reels, skips
        items = sorted(qdir.glob("*.json")) if qdir.exists() else []

        # Build videos as soon as they are queued: voiceover links expire within hours.
        for path in items:
            it = json.loads(path.read_text())
            if it.get("status", "queued") == "queued" and it.get("build") and not it.get("media"):
                log(f"Pre-building {it['id']}")
                try:
                    build_video(it)
                except Exception as e:
                    it.update(status="failed", error=f"build: {type(e).__name__}: {e}"[:500])
                    log(f"  build failed: {e}")
                save(it, path)
                commit_push(f"autopost: built {it['id']}")

        for path in items:
            item = json.loads(path.read_text())
            st = item.get("status", "queued")
            if st == "posting" and item.get("posting_since"):
                if now() - parse_time(item["posting_since"]) > dt.timedelta(minutes=45):
                    item.update(status="failed",
                                error="Run stopped mid-post. Check Instagram before re-posting.")
                    save(item, path)
                    commit_push(f"autopost: failed {item['id']}")
                continue
            if st != "queued":
                continue
            when = parse_time(item["post_at"])
            if when > now():
                continue
            if now() - when > dt.timedelta(hours=LATE_LIMIT_H):
                item.update(status="failed", error=f"More than {LATE_LIMIT_H} h late, not posted")
                save(item, path)
                commit_push(f"autopost: failed {item['id']}")
                continue
            if DRY_RUN:
                log(f"DRY RUN would post {item['id']}")
                continue
            item["attempts"] = item.get("attempts", 0) + 1
            item.update(status="posting", posting_since=now().isoformat())
            save(item, path)
            commit_push(f"autopost: posting {item['id']}")  # lock before publishing
            log(f"Posting {item['id']} ({item['type']})")
            try:
                mid, link = publish_item(item, uid, tok)
                item.update(status="posted", ig_media_id=mid, permalink=link,
                            posted_at=now().isoformat(), error="")
                posted += 1
                log(f"  posted {link or mid}")
            except Exception as e:  # any failure (API, download, ffmpeg) counts as an attempt
                item["error"] = f"{type(e).__name__}: {e}"[:500]
                item["status"] = "queued" if item["attempts"] < MAX_ATTEMPTS else "failed"
                failed += item["status"] == "failed"
                log(f"  error: {e}")
            item.pop("posting_since", None)
            save(item, path)
            commit_push(f"autopost: {item['status']} {item['id']}")

        if DRY_RUN or now() >= deadline - dt.timedelta(minutes=2):
            break
        upcoming = [parse_time(json.loads(p.read_text())["post_at"]) for p in items
                    if json.loads(p.read_text()).get("status", "queued") == "queued"
                    and parse_time(json.loads(p.read_text())["post_at"]) > now()]
        nxt = min(upcoming) if upcoming else None
        if not keepalive and (nxt is None or nxt > now() + dt.timedelta(minutes=wait_min)):
            break
        target = min([x for x in (nxt, deadline) if x])
        if nxt and nxt <= deadline:
            log(f"Next post {nxt.isoformat()}")
        # re-check every 5 minutes so new Reels and skips are picked up
        time.sleep(max(5, min(300, (target - now()).total_seconds())))

    # clean up media of finished items
    for path in items:
        item = json.loads(path.read_text())
        if item.get("status") in ("posted", "cancelled", "failed"):
            done = item.get("posted_at") or item.get("post_at")
            if done and now() - parse_time(done) > dt.timedelta(days=KEEP_MEDIA_DAYS):
                mdir = QUEUE_DIR / "media" / item["id"]
                if mdir.exists():
                    subprocess.run(["rm", "-rf", str(mdir)])
    (STATE).mkdir(parents=True, exist_ok=True)
    (STATE / "last_run.json").write_text(json.dumps({
        "at": now().isoformat(), "posted": posted, "failed": failed, "log": LOG[-30:]}, indent=1))
    commit_push("autopost: run log")


if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "run"
    run(check_only=(mode == "check"))
