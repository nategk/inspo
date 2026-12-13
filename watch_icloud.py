#!/home/nate/.venvs/inspo/bin/python
"""The iCloud listener. iCloud (Documents/Inspo) is the source of truth, so anything added there gets processed here, once.
Polls iCloud every couple of minutes (Apple offers no push to the Pi) and on a change:
  - a JPEG/PNG/HEIC/GIF/TIFF/BMP/AVIF/PDF dropped in any folder is pulled, run through the normal filer (lossless WebP, dedupe, tags,
    embedded ID, a brain note) and the original is removed from iCloud; the folder it was dropped in is its category if it is one
  - a WebP/MP4 dropped in (no embedded ID yet) is adopted by icloud_sync/store.reconcile, then tagged and, if it sits at the top level or
    in _Inbox, sorted by the local classifier
  - everything new on the Pi is then uploaded (bin/push.sh), so the two sides converge
Files that fail three times are left alone and logged. Everything runs on the Pi; the classifier is local (SigLIP)."""
import datetime, json, os, re, shutil, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store, icloud_sync, filer, moves

REMOTE = "iCloud:Documents/Inspo"; INTERVAL = int(os.environ.get("INSPO_WATCH_INTERVAL", "120"))
STAGE = Path.home()/"inspo-media"/"incoming"
STATUS = store.DATA/"watch-status.json"; ATTEMPTS = store.DATA/"watch-attempts.json"
FOREIGN = {".jpg", ".jpeg", ".png", ".heic", ".heif", ".gif", ".tif", ".tiff", ".bmp", ".avif", ".pdf"}
LINKFILES = {".webloc", ".url", ".txt"}      # a saved link (Safari/Files "webloc", Windows ".url") or a text file holding one
PY = "/home/nate/.venvs/inspo/bin/python"; PUSH = str(Path(__file__).parent/"bin"/"push.sh")

def status(state, label="", detail=""):
    STATUS.write_text(json.dumps({"state": state, "label": label, "detail": detail, "at": time.time()}))
def say(*a): print(datetime.datetime.now().strftime("%H:%M:%S"), *a, flush=True)

def list_icloud():
    r = subprocess.run(["rclone", "lsjson", "-R", "--files-only", "--no-modtime", "--no-mimetype", REMOTE], capture_output=True, text=True, timeout=900)
    if r.returncode: raise RuntimeError(r.stderr[-200:])
    return {e["Path"]: e["Size"] for e in json.loads(r.stdout or "[]")}

def attempts():
    try: return json.loads(ATTEMPTS.read_text())
    except Exception: return {}

def category_from(rel):
    """A dropped file's folder is its category when it is one (Interiors, Art/Painting...); at the top level it is unsorted."""
    parts = Path(rel).parent.parts
    for n in range(len(parts), 0, -1):
        c = "/".join(parts[:n])
        if c in store.TAX and c != "_Inbox": return c
    return None

def process_foreign(rel, size):
    STAGE.mkdir(parents=True, exist_ok=True)
    local = STAGE/Path(rel).name
    r = subprocess.run(["rclone", "copyto", f"{REMOTE}/{rel}", str(local)], capture_output=True, text=True)
    if r.returncode or not local.exists(): raise RuntimeError("pull failed: " + r.stderr[-150:])
    src = local
    try:
        if local.suffix.lower() == ".pdf":
            subprocess.run(["pdftoppm", "-png", "-r", "150", "-f", "1", "-l", "1", str(local), str(STAGE/"pdfpage")], capture_output=True)
            pngs = sorted(STAGE.glob("pdfpage*.png"))
            if not pngs: raise RuntimeError("could not read the PDF")
            src = pngs[0]
        cmd = [PY, "-I", str(Path(__file__).with_name("filer.py")), "file", str(src), "--name", store.safe(Path(rel).stem)]
        cat = category_from(rel)
        if cat: cmd += ["--category", cat]
        out = subprocess.run(cmd, capture_output=True, text=True, timeout=1200)
        text = out.stdout + out.stderr
        if not ("filed ->" in text or "exact duplicate" in text or "extra image" in text): raise RuntimeError("filer: " + text.strip().splitlines()[-1][:150] if text.strip() else "filer produced nothing")
    finally:
        for f in STAGE.glob("*"): f.unlink(missing_ok=True)
    subprocess.run(["rclone", "deletefile", f"{REMOTE}/{rel}"], capture_output=True)       # the processed WebP replaces it
    store.log(action="icloud-dropped", file=rel, by="icloud-watch")

def process_links(rel, size):
    """A link file dropped in iCloud: pull out its URL(s), run each through the normal filer (paced), then remove the file."""
    import plistlib, ipaddress
    from urllib.parse import urlparse
    STAGE.mkdir(parents=True, exist_ok=True); local = STAGE/Path(rel).name
    r = subprocess.run(["rclone", "copyto", f"{REMOTE}/{rel}", str(local)], capture_output=True, text=True)
    if r.returncode or not local.exists(): raise RuntimeError("pull failed: " + r.stderr[-150:])
    try:
        raw = local.read_bytes()
        texts = []
        try: texts += [str(v) for v in plistlib.loads(raw).values() if isinstance(v, str)]        # .webloc
        except Exception: pass
        texts.append(raw.decode("utf-8", "ignore"))
        urls = []
        for t in texts:
            for u in re.findall(r"https?://[^\s<>\"'\\]+", t):
                u = u.rstrip(".,;:!?)]}"); h = urlparse(u).hostname or ""
                try: priv = ipaddress.ip_address(h).is_private
                except ValueError: priv = h == "localhost" or h.endswith(".local")
                if h and not priv and u not in urls: urls.append(u)
        if not urls: raise RuntimeError("no link found in the file")
        ok = False
        for k, u in enumerate(urls[:3]):
            if k: time.sleep(6)
            out = subprocess.run([PY, "-I", str(Path(__file__).with_name("filer.py")), "url", u], capture_output=True, text=True, timeout=2400)
            ok = ok or any(m in out.stdout + out.stderr for m in ("filed ->", "exact duplicate", "extra image"))
        if not ok: raise RuntimeError("filer could not file the link")
    finally:
        local.unlink(missing_ok=True)
    subprocess.run(["rclone", "deletefile", f"{REMOTE}/{rel}"], capture_output=True)
    store.log(action="icloud-link", file=rel, by="icloud-watch")

def make_note(r, auto):
    slug = re.sub(r"[^a-z0-9]+", "-", r["name"].lower()).strip("-")[:80] or r["id"]
    note = store.BRAIN/"projects/inspo/items"/f"{slug}.md"
    if note.exists(): note = note.with_name(f"{slug}-{r['id'][:6]}.md")
    import yaml
    fm = {"title": r["name"], "type": "inspo-item", "permalink": f"brain/projects/inspo/items/{note.stem}", "category_path": r["category_path"],
          "media": "video" if any(f["kind"] == "video" for f in r["files"]) else "image", "source": f"added in iCloud, {datetime.date.today()}",
          "tags": r.get("tags") or [], "auto_sorted": bool(auto), "updated": str(datetime.date.today())}
    note.write_text("---\n" + yaml.safe_dump(fm, allow_unicode=True, sort_keys=False) + "---\n" + f"{r['name']}, added in iCloud.\n")
    r["brain_note"] = str(note.relative_to(store.BRAIN)); store.rec_save(r); store.sync_note(r)

def process_adopted():
    """Files that appeared in iCloud as WebP/MP4 without our ID: tag them, sort them if they are unsorted, write their note."""
    done = 0
    for r in store.all_records():
        if r.get("processed") or not any(h.get("action") == "adopted" for h in r.get("history", [])): continue
        img = next((f for f in store.rec_files(r) if f.suffix == ".webp" and f.exists()), None)
        tags, auto = list(r.get("tags") or []), False
        if img:
            cl = filer.classify_local(img, "")
            for t in (cl.get("tags") or [])[:8]:
                if t not in tags: tags.append(t)
            conf = float(cl.get("confidence") or 0)
            if r["category_path"] == "_Inbox" and cl.get("category") in store.TAX:
                if conf >= filer.AUTO_MIN: moves.edit(r["id"], category=cl["category"], action="auto-sort", auto=True, by="icloud-watch"); auto = True
                else: r2 = store.rec_load(r["id"]); r2["suggested_category"] = cl["category"]; r2["confidence"] = conf; store.rec_save(r2)
        r = store.rec_load(r["id"]); r["tags"] = tags; r["processed"] = True
        r.setdefault("history", []).append({"at": store.now(), "action": "processed", "by": "icloud-watch"})
        store.embed(r); store.rec_save(r); make_note(r, auto); done += 1
    return done

def cycle():
    ic = list_icloud(); man = icloud_sync.load_manifest() or {}; loc = icloud_sync.local_files(); att = attempts()
    foreign = [(r, s) for r, s in ic.items() if (Path(r).suffix.lower() in FOREIGN or (Path(r).suffix.lower() in LINKFILES and s < 65536)) and att.get(f"{r}|{s}", 0) < 3]
    new_lib = [r for r in ic if Path(r).suffix.lower() in store.MEDIA and r not in man and r not in loc]
    pending_adopt = [r for r in store.all_records() if not r.get("processed") and any(h.get("action") == "adopted" for h in r.get("history", []))]
    pending_push = [r for r in loc if r not in man]
    if not (foreign or new_lib or pending_adopt or pending_push): status("idle"); return
    n = len(foreign) + len(new_lib) + len(pending_adopt)
    if n:
        status("busy", "Processing files from iCloud", f"{n} new")
        say(f"{len(foreign)} dropped, {len(new_lib)} new WebP/MP4, {len(pending_adopt)} to finish")
        for k, (rel, size) in enumerate(foreign, 1):
            status("busy", "Processing files from iCloud", f"{k} of {n}: {Path(rel).name[:30]}")
            try:
                (process_links if Path(rel).suffix.lower() in LINKFILES else process_foreign)(rel, size); say("processed", rel)
            except Exception as e:
                att[f"{rel}|{size}"] = att.get(f"{rel}|{size}", 0) + 1; ATTEMPTS.write_text(json.dumps(att)); say("FAILED", rel, e)
        if new_lib:
            icloud_sync.pre()                                             # pulls them and lets reconcile adopt them
        say("tagged", process_adopted(), "adopted item(s)")
    pending_push = [r for r in icloud_sync.local_files() if r not in (icloud_sync.load_manifest() or {})]
    if pending_push or n:
        status("busy", "Uploading to iCloud", f"{len(pending_push)} file(s)")
        r = subprocess.run(["bash", PUSH], capture_output=True, text=True); say("push:", (r.stdout + r.stderr).strip()[-120:] or "ok")
        return r.returncode
    status("idle")

if __name__ == "__main__":
    store.DATA.mkdir(parents=True, exist_ok=True); backoff = 0
    while True:
        try:
            rc = cycle()
            backoff = 0 if not rc else min(backoff + 600, 3600)          # a failing upload (quota...) is retried, not hammered
        except Exception as e:
            say("cycle error:", e); backoff = min(backoff + 120, 900); status("idle")
        time.sleep(INTERVAL + backoff)
