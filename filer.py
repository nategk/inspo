#!/home/nate/.venvs/inspo/bin/python
"""Inspo filer: download -> dedupe -> convert -> file by category -> note + item.json -> index.
Everything mechanical runs here; the only LLM-shaped inputs are category/name/tags, passed in
(--category/--name/--tags, or read from an existing brain note, or from classify.py if present).
Originals stay on the Pi (~/inspo-media/originals). Secrets (cookies) live in ~/.config/inspo, never in the brain."""
import sys as _s, os as _o; _s.path.insert(0, _o.path.dirname(_o.path.abspath(__file__)))
import atexit, argparse, hashlib, json, os, re, shutil, sqlite3, subprocess, sys, tempfile, datetime, mimetypes
from pathlib import Path
from urllib.parse import urlparse
import requests, yaml, imagehash
from PIL import Image
try:
    import pillow_heif; pillow_heif.register_heif_opener()
except Exception: pass

_TMPS = []
def mktmp():
    d = Path(tempfile.mkdtemp()); _TMPS.append(d); return d
atexit.register(lambda: [shutil.rmtree(d, ignore_errors=True) for d in _TMPS])
BASE = Path.home()/"inspo-media"; LIB = BASE/"Inspo"; ORIG = BASE/"originals"; DB = Path.home()/"inspo-data"/"index.sqlite"
PENDING = Path.home()/"inspo-data"/"pending.jsonl"
BRAIN = Path.home()/"brain"; ITEMS = BRAIN/"projects/inspo/items"
CFG = Path.home()/".config/inspo"; VENV = Path.home()/".venvs/inspo/bin"
AUTO_MIN = float(os.environ.get("INSPO_AUTO_MIN", "0.8"))   # confidence needed to auto-file; below stays in _Inbox
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux aarch64) AppleWebKit/537.36 Chrome/124 Safari/537.36"}
VIDEO_HOSTS = ("tiktok.com","youtube.com","youtu.be","vimeo.com","facebook.com","fb.watch")
IMG_EXT = {".jpg",".jpeg",".png",".webp",".gif",".heic",".heif",".avif",".tif",".tiff",".bmp"}
VID_EXT = {".mp4",".mov",".m4v",".webm",".mkv"}

import store
TAX = store.TAX

def db():
    DB.parent.mkdir(parents=True, exist_ok=True)
    c = sqlite3.connect(DB)
    c.execute("create table if not exists files(sha text primary key, phash text, item_id text, name text, added text)")
    return c

def sha256(p):
    h = hashlib.sha256()
    with open(p,"rb") as f:
        for b in iter(lambda: f.read(1<<20), b""): h.update(b)
    return h.hexdigest()

def run(cmd, **kw): return subprocess.run(cmd, capture_output=True, text=True, **kw)

safe = store.safe

def cookie_args(tool, url):
    host = urlparse(url).netloc
    f = CFG/("instagram.cookies.txt" if "instagram" in host else "facebook.cookies.txt" if "facebook" in host or "fb." in host else "")
    if f.name and f.exists():
        return ["--cookies", str(f)]
    return []

# ---------- fetch ----------
LAST = {"has_video": False, "vmeta": {}}      # side channel from the last fetch(): did the source carry video, and what did the site say about it

def is_video_url(url):
    u = url.lower(); host = urlparse(u).netloc
    return (any(h in host for h in VIDEO_HOSTS) and not ("facebook.com" in host and "/videos/" not in u and "/reel" not in u and "/watch" not in u)) or "instagram.com/reel" in u or "instagram.com/tv/" in u

def fetch_cover(url, out: Path):
    """Video link -> its cover image only (one yt-dlp metadata call, no video download). Also gathers title / uploader / caption."""
    out.mkdir(parents=True, exist_ok=True)
    r = run([str(VENV/"yt-dlp"), "-J", "--no-playlist", "--skip-download", *cookie_args("y", url), url])
    try: info = json.loads(r.stdout)
    except Exception: return []
    LAST["has_video"] = True
    LAST["vmeta"] = {"title": info.get("title") or "", "uploader": info.get("uploader") or info.get("channel") or "", "description": info.get("description") or ""}
    thumbs = sorted([t for t in (info.get("thumbnails") or []) if t.get("url")], key=lambda t: (t.get("width") or 0) * (t.get("height") or 0))
    cands = ([thumbs[-1]["url"]] if thumbs else []) + ([info["thumbnail"]] if info.get("thumbnail") else [])
    for u in cands:
        try: return [direct(u, out)]
        except Exception: continue
    return []

def fetch_video(url, out: Path):
    """The actual video file(s), only when asked for (Motion and 3D, or a 'replace with video' request)."""
    out.mkdir(parents=True, exist_ok=True)
    run([str(VENV/"yt-dlp"), "-o", str(out/"%(id)s.%(ext)s"), "--no-playlist", *cookie_args("y", url), url])
    got = [p for p in sorted(out.iterdir()) if p.suffix.lower() in VID_EXT]
    if not got and "instagram.com" in url:
        run([str(VENV/"gallery-dl"), "-D", str(out), "--sleep", "2-5", *cookie_args("g", url), url])
        got = [p for p in sorted(out.iterdir()) if p.suffix.lower() in VID_EXT]
    return got

def fetch(url, out: Path):
    """Return downloaded files: images only (a video's cover instead of the video; see fetch_video)."""
    out.mkdir(parents=True, exist_ok=True); LAST["has_video"] = False; LAST["vmeta"] = {}
    ext = Path(urlparse(url).path).suffix.lower()
    host = urlparse(url).netloc.lower()
    if "figma.com" in host: return figma_export(url, out)
    if ext in IMG_EXT|VID_EXT:
        return [direct(url, out)]
    if is_video_url(url): return fetch_cover(url, out)
    if "instagram" in host or "pinterest" in host or "are.na" in host or "behance" in host:
        r = run([str(VENV/"gallery-dl"), "-D", str(out), "--sleep", "2-5", *([ "-o", "videos=false"] if "instagram" in host else []), *cookie_args("g", url), url])
        got = sorted(p for p in out.iterdir() if p.is_file() and p.suffix.lower() not in VID_EXT)
        if got: return got
        if "instagram" in host: return fetch_cover(url, out)         # a video-only post: take its cover
    # generic page: og:image / JSON-LD image
    page = re.sub(r"/media/?$","",url)            # Threads "/media" variant has no OG tags; the link we keep is the original
    html = requests.get(page, headers={"User-Agent":"Mozilla/5.0"}, timeout=30).text
    if "og:image" not in html: html = requests.get(page, headers=UA, timeout=30).text
    import extruct
    d = extruct.extract(html, base_url=page, syntaxes=["opengraph","json-ld"])
    imgs = []
    for og in d.get("opengraph", []):
        for k,v in og.get("properties", []):
            if k == "og:image": imgs.append(v)
    import html as _h
    imgs += [_h.unescape(m) for m in re.findall(r'<meta[^>]+property="og:image"[^>]+content="([^"]+)"', html)]
    imgs += [_h.unescape(m) for m in re.findall(r'<meta[^>]+content="([^"]+)"[^>]+property="og:image"', html)]
    imgs = list(dict.fromkeys(imgs))
    for j in d.get("json-ld", []):
        i = j.get("image") if isinstance(j, dict) else None
        if isinstance(i, str): imgs.append(i)
        elif isinstance(i, list): imgs += [x for x in i if isinstance(x,str)]
    got = []
    for u in imgs[:3]:
        try: got.append(direct(u, out))
        except Exception as e: print("  ! image fetch failed:", str(e)[:80])
    return got

def figma_export(url, out):
    """Shared Figma frame link -> PNG of that frame via the Figma REST API. Needs a read-only personal access token in
    ~/.config/inspo/figma-token (outside the brain). Without one, returns [] (the link is queued; or pass --file from a Claude session export)."""
    from urllib.parse import parse_qs
    m = re.search(r"figma\.com/(?:design|file|proto)/([0-9A-Za-z]+)", url); q = parse_qs(urlparse(url).query)
    node = (q.get("node-id") or [""])[0].replace("-", ":")
    tok = (CFG/"figma-token"); 
    if not (m and node and tok.exists()): print("  ! Figma link needs ~/.config/inspo/figma-token (read-only PAT) or an exported --file"); return []
    r = requests.get(f"https://api.figma.com/v1/images/{m.group(1)}", params={"ids": node, "format": "png", "scale": 2},
                     headers={"X-Figma-Token": tok.read_text().strip()}, timeout=60); r.raise_for_status()
    img = (r.json().get("images") or {}).get(node)
    if not img: return []
    p = out/f"figma-{node.replace(':','-')}.png"; p.write_bytes(requests.get(img, timeout=120).content); return [p]

def direct(url, out):
    r = requests.get(url, headers=UA, timeout=60)
    if r.status_code >= 400: r = requests.get(url, headers={"User-Agent":"Mozilla/5.0"}, timeout=60)
    r.raise_for_status()
    ext = Path(urlparse(url).path).suffix.lower()
    if ext not in IMG_EXT|VID_EXT:
        ext = mimetypes.guess_extension(r.headers.get("content-type","").split(";")[0]) or ".bin"
    p = out/(hashlib.md5(url.encode()).hexdigest()[:10]+ext); p.write_bytes(r.content); return p

# ---------- normalize ----------
def to_webp(src: Path, dst: Path):
    im = Image.open(src)
    if getattr(im, "is_animated", False): raise ValueError("animated")
    icc = im.info.get("icc_profile")
    if im.mode not in ("RGB","RGBA","L","LA"): im = im.convert("RGBA" if "A" in im.getbands() or im.mode=="P" else "RGB")
    kw = dict(lossless=True, quality=100, method=3)   # lossless either way; method 3 is several times faster than 6 on the Pi, files only slightly larger
    if icc: kw["icc_profile"] = icc          # keep color profile; EXIF (GPS) deliberately dropped
    im.save(dst, "WEBP", **kw)
    return imagehash.phash(Image.open(src).convert("RGB"))

def ffprobe(p):
    r = run(["ffprobe","-v","error","-show_entries","stream=codec_name,codec_type","-of","json",str(p)])
    return {s["codec_type"]: s["codec_name"] for s in json.loads(r.stdout or "{}").get("streams",[])}

def to_mp4(src: Path, dst: Path):
    c = ffprobe(src)
    ok = c.get("video") in ("h264","hevc") and c.get("audio", "aac") == "aac"
    cmd = ["ffmpeg","-y","-loglevel","error","-i",str(src)]
    cmd += (["-c","copy"] if ok else ["-c:v","libx264","-crf","20","-preset","medium","-pix_fmt","yuv420p","-c:a","aac"])
    run(cmd+["-movflags","+faststart",str(dst)]); return dst

def make_still(mp4: Path, dst: Path):
    tmp = dst.with_suffix(".png")
    run(["ffmpeg","-y","-loglevel","error","-ss","1","-i",str(mp4),"-frames:v","1",str(tmp)])
    if not tmp.exists(): run(["ffmpeg","-y","-loglevel","error","-i",str(mp4),"-frames:v","1",str(tmp)])
    if tmp.exists(): Image.open(tmp).convert("RGB").save(dst,"WEBP",lossless=True,quality=100,method=6); tmp.unlink()

# ---------- note ----------
def split_note(path):
    t = Path(path).read_text()
    m = re.match(r"---\n(.*?)\n---\n(.*)", t, re.S)
    return (yaml.safe_load(m.group(1)) or {}, m.group(1), m.group(2)) if m else ({}, "", t)

def set_fm(raw, key, val_line):
    """Replace/insert a single top-level scalar key in raw frontmatter text, preserving the rest."""
    lines = raw.split("\n"); out=[]; i=0; done=False
    while i < len(lines):
        l = lines[i]
        if re.match(rf"{key}:", l):
            i += 1
            while i < len(lines) and re.match(r"\s+\S", lines[i]) and not lines[i].lstrip().startswith("- "): i += 1
            out.append(val_line); done=True; continue
        out.append(l); i += 1
    if not done: out.append(val_line)
    return "\n".join(out)

def q(s): return json.dumps(s, ensure_ascii=False)

def to_media(src: Path, tmpd: Path, sha: str, keep_video=False):
    """Source file -> list of (path, kind, sha, phash). Images become lossless WebP. A video becomes its cover frame (a lossless
    WebP image) unless keep_video, in which case MP4 + still (animated GIF/WebP are treated the same way)."""
    ext = src.suffix.lower()
    animated = ext in (".gif", ".webp") and getattr(Image.open(src), "is_animated", False)
    if ext in VID_EXT or animated:
        still = tmpd/f"{sha[:10]}-still.webp"
        if animated:
            mp4 = tmpd/f"{sha[:10]}.mp4"; run(["ffmpeg","-y","-loglevel","error","-i",str(src),"-movflags","+faststart","-pix_fmt","yuv420p","-vf","scale=trunc(iw/2)*2:trunc(ih/2)*2",str(mp4)])
            make_still(mp4, still)
        else:
            make_still(src, still); mp4 = None
        if keep_video:
            mp4 = mp4 or to_mp4(src, tmpd/f"{sha[:10]}.mp4")
            return [(mp4, "video", sha, None), (still, "still", None, None)]
        ph = str(imagehash.phash(Image.open(still).convert("RGB"))) if still.exists() else None
        return [(still, "image", sha, ph)] if still.exists() else []
    out = tmpd/f"{sha[:10]}.webp"; ph = to_webp(src, out)
    return [(out, "image", sha, str(ph))]

def file_item(name, cat_path, files_in, source_url="", note=None, tags=None, link=None, meta=None, auto=False, conf=None, sugg=None, by="filer", keep_video=False, video_meta=None):
    """Convert, dedupe, place and record one item. Near-duplicates are attached to the existing item as an extra image.
    Returns the item record, or None if there was nothing new to file."""
    conn = db(); today = str(datetime.date.today())
    cat = (cat_path or "_Inbox").strip("/")
    if cat not in TAX: print(f"  ! unknown category '{cat}' -> _Inbox"); cat = "_Inbox"
    tmpd = Path(mktmp()); fresh = []; attach = {}; covers = []
    for src in files_in:
        src = Path(src); sha = sha256(src)
        row = conn.execute("select item_id from files where sha=?", (sha,)).fetchone()
        if row: print(f"  = exact duplicate of item {row[0]}"); continue
        # (no original is kept on the Pi: iCloud holds the only copy of the library; the hash index remembers what has been seen)
        is_vid = src.suffix.lower() in VID_EXT or (src.suffix.lower() in (".gif", ".webp") and getattr(Image.open(src), "is_animated", False))
        if is_vid and not keep_video: covers.append((sha, src.suffix.lower()))
        for m in to_media(src, tmpd, sha, keep_video):
            near = None
            if m[1] == "image" and m[3]:
                ph = imagehash.hex_to_hash(m[3])
                for (ph2, iid) in conn.execute("select phash, item_id from files where phash is not null"):
                    if ph - imagehash.hex_to_hash(ph2) <= 4: near = iid; break
            if near: attach.setdefault(near, []).append(m)
            else: fresh.append(m)
    rec = None
    _lk = store.lib_lock(); _lk.__enter__()          # released below, once the files carry their ID and the record is saved
    # attach near-duplicates to the item they match
    for iid, ms in attach.items():
        r = store.rec_load(iid)
        if not r: fresh += ms; continue
        print(f"  ~ near-duplicate of '{r['name']}'; adding as an extra image there")
        for (p, kind, sha, ph) in ms:
            n = sum(1 for f in r["files"] if f["kind"] == "image")
            tmpn = f".new-{sha[:8]}.webp"; shutil.move(str(p), str(LIB/r["folder"]/tmpn)); r["files"].insert(n, {"name": tmpn, "sha256": sha, "kind": "image"})
            conn.execute("insert or replace into files values(?,?,?,?,?)", (sha, ph, r["id"], tmpn, today))
        store.renumber(r)
        for f in r["files"]: conn.execute("update files set name=? where sha=?", (f["name"], f["sha256"]))
        store.ensure_dims(r); store.embed(r); store.rec_save(r); store.sync_note(r); rec = r
    if fresh:
        fresh.sort(key=lambda m: {"image": 0, "video": 1, "still": 2}[m[1]])
        rid = store.new_id(); nm = store.unique_name(store.safe(name))
        folder = store.target_dir(cat); folder.mkdir(parents=True, exist_ok=True)
        names = store.file_names(nm, [m[1] for m in fresh]); files = []
        for (p, kind, sha, ph), fn in zip(fresh, names):
            shutil.move(str(p), str(folder/fn)); files.append({"name": fn, "sha256": sha, "kind": kind})
            conn.execute("insert or replace into files values(?,?,?,?,?)", (sha or f"{rid}:{fn}", ph, rid, fn, today))
        rec = {"id": rid, "name": nm, "category_path": cat, "tags": tags or [], "source_url": source_url or None, "link": link,
               "date_added": today, "brain_note": str(Path(note).relative_to(BRAIN)) if note else None,
               "folder": store.rel(folder) if folder != LIB else "", "files": files, "meta": meta or {},
               "history": [{"at": store.now(), "action": "filed", "to": cat, "by": by}]}
        if auto:
            rec.update({"auto_sorted": True, "auto_sorted_at": store.now(), "auto_from": "_Inbox", "confidence": conf})
            rec["history"].append({"at": store.now(), "action": "auto-sort", "from": "_Inbox", "to": cat, "by": by})
            store.log(action="auto-sort", id=rid, name=nm, from_category="_Inbox", to_category=cat, by=by, confidence=conf)
        elif sugg: rec["suggested_category"] = sugg; rec["confidence"] = conf
        if covers:                          # a local video was reduced to its cover; the original stays on the Pi so "replace with video" works offline
            rec.update({"has_video": True, "cover": True})         # a video shared as a file is reduced to its cover; the file itself is not kept
        if video_meta: rec.update(video_meta)
        store.ensure_dims(rec); store.embed(rec); store.rec_save(rec)
        if note: store.sync_note(rec)
        print(f"  filed -> {rec['folder'] or '.'}/{nm}")
    conn.commit(); _lk.__exit__(None, None, None)
    if not rec: print("  nothing new to file"); return None
    store.balance()
    return store.rec_load(rec["id"])

def write_pending(note, raw, body):
    raw = set_fm(raw, "pending_image", "pending_image: true")
    Path(note).write_text(f"---\n{raw}\n---\n{body}")

def note_name(fm):
    t = fm.get("title","")
    # prefer the folder name proposed in images_dir (a naming-convention name), else title
    m = re.search(r"/([^/]+?)(?: \(proposed.*)?$", str(fm.get("images_dir","")))
    return safe(re.sub(r"\s*\(proposed.*","", m.group(1))) if m else safe(t)

def cmd_note(path, extra_files):
    path = Path(path).resolve(); fm, raw, body = split_note(path)
    name = note_name(fm); cat = fm.get("category_path") or "_Inbox"
    if fm.get("status") == "inbox": cat = "_Inbox" if fm.get("force_inbox") else cat
    urls = []   # retailer/product photos listed in a note are metadata only; entries use what Nate shared
    src = fm.get("source","")
    link = fm.get("link"); source_url = src if str(src).startswith("http") else (link or "")
    print(f"[{path.name}] {name} ({cat})")
    tmp = Path(mktmp()); files=[]; roles={}
    for u in urls:
        try:
            p = direct(u, tmp); files.append(p)
            roles[p] = "room" if "_rom_" in u else "detail" if "_vig_" in u else "product"
        except Exception as e: print("  ! fetch failed", u, e)
    if str(src).startswith("http") and not urls and not extra_files and not (isinstance(link,str) and "figma.com" in link and not str(src).startswith("http")):
        try: files += fetch(src, tmp/"src"); roles.update({p:"source" for p in files})
        except Exception as e: print("  ! fetch failed", src, e)
    if not files and not extra_files and isinstance(link, str) and "figma.com" in link:
        try: files += figma_export(link, tmp/"fig"); roles.update({p:"source" for p in files})
        except Exception as e: print("  ! figma export failed", e)
    files += [Path(f) for f in extra_files]; roles.update({Path(f):"source" for f in extra_files})
    tags = fm.get("tags") or []
    if not files:
        # No image: no entry. The brain note stays as pending until an image is filed.
        write_pending(path, raw, body)
        print("  pending: no image shared yet; note kept, no library entry created"); return
    file_item(name, cat, files, source_url, path, tags, link=link)

def classify_local(img, url):
    """Queue to the low-priority worker (one item at a time); fall back to a direct run if it isn't up."""
    import uuid, time
    qd = BASE/"classify-queue"; rid = uuid.uuid4().hex; req = qd/f"{rid}.req.json"; out = qd/f"{rid}.out.json"
    if qd.exists():
        req.with_suffix(".tmp").write_text(json.dumps({"image": str(img), "url": url})); req.with_suffix(".tmp").rename(req)
        for _ in range(240):
            if out.exists(): r = json.loads(out.read_text()); out.unlink(); return r
            time.sleep(1)
        req.unlink(missing_ok=True)
    r = run([str(VENV/"python"), "-I", str(Path(__file__).with_name("classify.py")), str(img), url])
    try: return json.loads(r.stdout)
    except Exception: return {"category": None, "confidence": 0}

def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="c", required=True)
    n = sub.add_parser("note"); n.add_argument("path"); n.add_argument("--file", action="append", default=[])
    u = sub.add_parser("url"); u.add_argument("url"); u.add_argument("--name"); u.add_argument("--category")
    u.add_argument("--tags", default=""); u.add_argument("--note-text", default=""); u.add_argument("--hint", default=""); u.add_argument("--meta-json", default="")
    sub.add_parser("rebalance")
    f = sub.add_parser("file"); f.add_argument("path"); f.add_argument("--name"); f.add_argument("--category"); f.add_argument("--tags", default="")
    a = ap.parse_args()
    if a.c == "note": cmd_note(a.path, a.file)
    elif a.c == "rebalance": print("moved", store.balance())
    else:
        tmp = Path(mktmp())
        ctx_text, bmeta, fallback, has_video, keep_video = "", {}, False, False, False
        extra_meta = json.loads(a.meta_json) if getattr(a, "meta_json", "") else {}
        if a.c == "url":
            files = fetch(a.url, tmp); src = a.url
            has_video = LAST["has_video"] or bool(extra_meta.get("n_video"))
            vm = LAST["vmeta"]
            if vm and not extra_meta.get("username"):           # a video link: name it "<uploader> - <first words of the title>"
                extra_meta = {**extra_meta, "username": vm.get("uploader") or "video", "fullname": vm.get("uploader") or "", "caption": vm.get("title") or vm.get("description") or ""}
            if not files:                                   # plain fetch / gallery-dl found nothing: render in the Pi's own browser
                import browse
                print("  plain fetch found no image; trying the Pi's browser")
                b = browse.render(a.url, tmp/"browse")
                files, bmeta, fallback, ctx_text = b["images"], b["meta"], True, b.get("text", "")
                if b["blocked"]:
                    note = "site shows a human-verification page; open it once on the Pi's screen to clear it"
                elif not files: note = "no usable image found"
                if not files:
                    with open(PENDING,"a") as f: f.write(json.dumps({"url":a.url,"at":str(datetime.datetime.now()),"reason":note})+"\n")
                    print("  ->", note, "(queued in pending.jsonl, no entry created)"); return
                if bmeta.get("artist") and bmeta.get("title") and not a.name: a.name = f'{bmeta["artist"]} - {bmeta["title"]}'
                print("  fetched via the Pi's browser")
        else: files = [Path(a.path)]; src = ""
        cat, name, tags, auto, conf, sugg = a.category, a.name, [t for t in a.tags.split(",") if t], False, None, None
        cat_given = bool(cat)
        if not (cat and name and tags):   # local SigLIP classifier (no Claude); everything else is Pi-side too
            first = files[0]
            if Path(first).suffix.lower() in VID_EXT:            # the classifier looks at an image: use a frame
                fr = tmp/"frame.png"; run(["ffmpeg","-y","-loglevel","error","-ss","1","-i",str(first),"-frames:v","1",str(fr)]); first = fr if fr.exists() else first
            try:                                              # the classifier gets a small JPEG, whatever the source format (HEIC, TIFF...) or size
                small = tmp/"classify.jpg"; im = Image.open(first); im.thumbnail((1024, 1024)); im.convert("RGB").save(small, "JPEG", quality=90); first = small
            except Exception as e: print("  ! could not prepare the image for sorting:", e)
            r = classify_local(first, src)
            try:
                j = r; conf = float(j.get("confidence") or 0)
                if j.get("category") in TAX:
                    if cat_given: pass                                   # a person chose the folder: keep it, take only tags from the classifier
                    elif conf >= AUTO_MIN: cat, auto = j["category"], True
                    else: sugg = j["category"]
                name = name or j.get("name"); tags = tags or j.get("tags") or []
            except Exception as e: print("  ! classify failed", e)
        if a.c == "url" and getattr(a, "hint", "") and not auto and not sugg and a.hint in TAX: sugg = a.hint   # the hint only guides an unsure item
        if not a.name and (extra_meta or {}).get("username"):   # social posts: "<poster> - <first words of the caption>", not the page title
            first = (extra_meta.get("caption", "").strip().splitlines() or [""])[0]
            cap = re.sub(r"[#@][\w.]+|https?://\S+", "", first); cap = re.sub(r"[^\w\s\-.,'&()!?]", "", cap); cap = re.sub(r"\s+", " ", cap).strip()
            words = " ".join(cap.split()[:7]).rstrip(" .,:;!-&(")
            who = re.sub(r"[^\w\s\-.,'&()]", "", extra_meta.get("fullname") or extra_meta["username"]).strip() or extra_meta["username"]
            name = f"{who} - {words}" if words else f"{who} post {extra_meta.get('posted', '')}"
        name = name or "Unknown " + hashlib.md5((src or str(files[0])).encode()).hexdigest()[:6]
        meta_rec = {k: v for k, v in bmeta.items() if k in ("artist","year","medium","dimensions","gallery","price","availability")}
        meta_rec.update(extra_meta or {})
        vmeta_rec = None
        if has_video and a.c == "url":
            if (cat or "").startswith("Motion and 3D"):         # the exception: motion saves keep the video itself
                vids = fetch_video(src, tmp/"video")
                if vids: files, keep_video = vids, True; print("  Motion and 3D: keeping the video")
            vmeta_rec = {"has_video": True, "video_url": src, "video_kept": keep_video} if keep_video else {"has_video": True, "video_url": src, "cover": True, "video_kept": False}
        rec = file_item(name, cat or "_Inbox", files, src, None, tags, meta=meta_rec, auto=auto, conf=conf, sugg=sugg, keep_video=keep_video, video_meta=vmeta_rec)
        if rec is None: return
        # Pi-only items get a brain note so the brain stays the record (title == file name; media pointers are one-way)
        if not rec.get("brain_note"):
            slug = re.sub(r"[^a-z0-9]+","-",rec["name"].lower()).strip("-")[:80]; note = ITEMS/f"{slug}.md"
            fm = {"title": rec["name"], "type": "inspo-item", "permalink": f"brain/projects/inspo/items/{slug}", "category_path": rec["category_path"],
                  "media": "video" if any(f["kind"] == "video" for f in rec["files"]) else "image", "link": src or None,
                  "source": (f"shared as a link, {datetime.date.today()}" if src else f"added as a file, {datetime.date.today()}"), "tags": rec.get("tags") or [], **meta_rec,
                  "fetched_via": "pi browser" if fallback else None, "auto_sorted": bool(auto), "updated": str(datetime.date.today())}
            cap = (extra_meta or {}).get("caption") or ""
            note.write_text("---\n" + yaml.safe_dump({k: v for k, v in fm.items() if v not in (None, "", [])}, allow_unicode=True, sort_keys=False) + "---\n" +
                (f"{rec['name']}, saved from a shared link ({src}).\n" if src else f"{rec['name']}, added as a file.\n") + (f"\n> {cap[:1500]}\n" if cap else "") +
                ("\nAuto-sorted by the Pi; undo or correct it in the inspo app.\n" if auto else "\nNeeds sorting: left in _Inbox.\n"))
            rec["brain_note"] = str(note.relative_to(BRAIN)); store.rec_save(rec); store.sync_note(rec)
        print(f"  {'auto-sorted' if auto else 'left in _Inbox'} (confidence {conf})")
if __name__ == "__main__": main()
