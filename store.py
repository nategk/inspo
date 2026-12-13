"""inspo storage model.

* ~/inspo-media/Inspo (mirrored to iCloud Documents/Inspo) holds MEDIA ONLY: .webp and .mp4, no JSON or sidecars.
* Every media file carries its item identity inside the file (XMP: inspo:Id, Name, Folder, Source, Tags), so an item can be
  found again after a rename or move. Resolution order everywhere: embedded ID first, path second.
* Item records live outside the library, in ~/inspo-data/items/<id>.json, and point one way at the media (folder + file names).
  The media never depends on the records.
* Files sit directly in their top-level category folder. A sub-folder exists only while a folder holds at least
  `split_min_items` items and the sub-category holds at least `split_min_group` of them (config.json); balance() splits and folds.
"""
import contextlib, datetime, fcntl, json, os, re, shutil, subprocess, threading, time, uuid
from pathlib import Path

HOME = Path.home()
CODE = Path(__file__).resolve().parent
LIB = HOME/"inspo-media"/"Inspo"
DATA = HOME/"inspo-data"
ITEMS = DATA/"items"
LOG = DATA/"moves.log"
CACHE = DATA/"scan-cache.json"
BRAIN = HOME/"brain"
EXIFCFG = CODE/"exiftool.config"
MEDIA = {".webp", ".mp4"}
TAX = set(json.loads((CODE/"taxonomy.json").read_text())) | {"_Inbox"}
CONFIG = {"split_min_items": 12, "split_min_group": 4}
try: CONFIG.update(json.loads((CODE/"config.json").read_text()))
except Exception: pass

# ---------------------------------------------------------------- one writer at a time
_RL = threading.RLock(); _depth = 0; _fd = None
@contextlib.contextmanager
def lib_lock():
    """Held while files are moved into the library and tagged, and while reconcile scans it: a scan can never see a half-filed item
    (files moved in but not yet carrying their ID) and adopt it as a duplicate. Re-entrant within a process; exclusive across processes."""
    global _depth, _fd
    with _RL:
        if _depth == 0:
            DATA.mkdir(parents=True, exist_ok=True); _fd = open(DATA/"lib.lock", "w"); fcntl.flock(_fd, fcntl.LOCK_EX)
        _depth += 1
        try: yield
        finally:
            _depth -= 1
            if _depth == 0: fcntl.flock(_fd, fcntl.LOCK_UN); _fd.close(); _fd = None

def locked(fn):
    import functools
    @functools.wraps(fn)
    def w(*a, **k):
        with lib_lock(): return fn(*a, **k)
    return w

# ---------------------------------------------------------------- small helpers
def now(): return datetime.datetime.now().isoformat(timespec="seconds")
def new_id(): return uuid.uuid4().hex[:16]
def safe(name):
    return re.sub(r"\s+", " ", re.sub(r'[\\/:*?"<>|_]', " ", name)).strip().strip(".")
def q(s): return json.dumps(s, ensure_ascii=False)

def log(**k):
    DATA.mkdir(parents=True, exist_ok=True)
    k["at"] = now()
    with open(LOG, "a") as f: f.write(json.dumps(k, ensure_ascii=False) + "\n")

# ---------------------------------------------------------------- records
def rec_path(i): return ITEMS/f"{i}.json"
def rec_load(i):
    try: return json.loads(rec_path(i).read_text())
    except Exception: return None
def rec_save(r):
    ITEMS.mkdir(parents=True, exist_ok=True)
    tmp = rec_path(r["id"]).with_suffix(".tmp"); tmp.write_text(json.dumps(r, indent=2, ensure_ascii=False)); tmp.replace(rec_path(r["id"]))
def all_records():
    out = []
    for p in sorted(ITEMS.glob("*.json")):
        try: out.append(json.loads(p.read_text()))
        except Exception: pass
    return out

def rec_files(r):
    return [LIB/r["folder"]/f["name"] for f in r["files"]]

# ---------------------------------------------------------------- image dimensions (saved with each file so the app can size things before anything loads)
def file_dims(path):
    try:
        from PIL import Image
        with Image.open(path) as im: return im.size
    except Exception: return None

def ensure_dims(r):
    """Fill in w/h for any image or still entry that lacks them. Returns True if the record changed."""
    changed = False
    for f in r.get("files", []):
        if f["kind"] in ("image", "still") and not (f.get("w") and f.get("h")):
            d = file_dims(LIB/r["folder"]/f["name"])
            if d: f["w"], f["h"] = d; changed = True
    return changed

# ---------------------------------------------------------------- naming and layout
def file_names(name, kinds):
    """A single image is `<Name>.webp`; a carousel is `<Name> 1.webp`, `<Name> 2.webp`...; video `<Name>.mp4`; its still `<Name> still.webp`."""
    nimg = kinds.count("image"); out, n = [], 0
    for k in kinds:
        if k == "image":
            n += 1; out.append(f"{name}.webp" if nimg == 1 else f"{name} {n}.webp")
        elif k == "video": out.append(f"{name}.mp4")
        elif k == "still": out.append(f"{name} still.webp")
    return out

def renumber(r):
    """Rename an item's files to match its title and image count (e.g. a 2nd image turns `X.webp` into `X 1.webp` + `X 2.webp`)."""
    folder = LIB/r["folder"]; new = file_names(r["name"], [f["kind"] for f in r["files"]])
    tmp = []
    for f, nn in zip(r["files"], new):
        a = folder/f["name"]
        if f["name"] != nn and a.exists(): t = folder/(f".{r['id']}.{len(tmp)}.tmp"); a.rename(t); tmp.append((t, folder/nn, f))
    for t, b, f in tmp: t.rename(b)
    for f, nn in zip(r["files"], new): f["name"] = nn
    return r

def existing_names():
    return {p.name for p in LIB.rglob("*") if p.is_file()} if LIB.exists() else set()

def unique_name(name, taken=None, own=()):
    """Item names are unique across the library (the file name is the title)."""
    taken = (existing_names() if taken is None else taken) - set(own)
    base, n = name, 1
    while any(f in taken for f in (f"{name}.webp", f"{name} 1.webp", f"{name}.mp4", f"{name} still.webp")):
        n += 1; name = f"{base} ({n})"
    return name

def target_dir(cat):
    """Top-level folder, or a deeper existing sub-folder along the category path (sub-folders are created only by balance())."""
    parts = (cat or "_Inbox").split("/"); d = LIB/parts[0]
    for p in parts[1:]:
        if (d/p).is_dir(): d = d/p
        else: break
    return d

def rel(p): return str(Path(p).relative_to(LIB))

# ---------------------------------------------------------------- embedded metadata (exiftool)
def _run(args):
    return subprocess.run(["exiftool", "-config", str(EXIFCFG), *args], capture_output=True, text=True)

def embed(r):
    """Write the item's identity into every one of its files (no re-encode)."""
    for p in rec_files(r):
        if not p.exists(): continue
        args = ["-overwrite_original", "-charset", "filename=utf8", "-codedcharacterset=utf8",
                f"-XMP-inspo:Id={r['id']}", f"-XMP-inspo:Name={r['name']}", f"-XMP-inspo:Folder={r.get('category_path','')}",
                f"-XMP-inspo:Source={r.get('source_url') or r.get('link') or ''}", f"-XMP-dc:Title={r['name']}",
                "-XMP-inspo:Tags=", "-XMP-dc:Subject="]
        for t in r.get("tags") or []: args += [f"-XMP-inspo:Tags+={t}", f"-XMP-dc:Subject+={t}"]
        _run(args + [str(p)])

def read_ids(paths):
    """{path: (id, name)} for files, by embedded XMP (batch)."""
    out = {}
    paths = list(paths)
    for i in range(0, len(paths), 100):
        chunk = paths[i:i+100]
        r = _run(["-j", "-charset", "filename=utf8", "-XMP-inspo:Id", "-XMP-inspo:Name", *map(str, chunk)])
        try: rows = json.loads(r.stdout or "[]")
        except Exception: rows = []
        for row in rows: out[row["SourceFile"]] = (row.get("Id"), row.get("Name"))
    return out

# ---------------------------------------------------------------- brain notes
def split_note(path):
    t = Path(path).read_text()
    m = re.match(r"---\n(.*?)\n---\n(.*)", t, re.S)
    return (m.group(1), m.group(2)) if m else ("", t)

def set_fm(raw, key, val_line):
    """Replace/insert one top-level key (scalar, wrapped scalar or block list) in raw frontmatter, preserving the rest."""
    lines = raw.split("\n"); out = []; i = 0; done = False
    while i < len(lines):
        if re.match(rf"{key}:", lines[i]):
            i += 1
            while i < len(lines) and (re.match(r"\s+\S", lines[i]) or lines[i].startswith("- ")): i += 1
            out.append(val_line); done = True; continue
        out.append(lines[i]); i += 1
    if not done: out.append(val_line)
    return "\n".join(out)

def set_list(raw, key, vals):
    block = f"{key}:\n" + "\n".join(f"- {q(v)}" for v in vals) if vals else f"{key}: []"
    return set_fm(raw, key, block)

def sync_note(r):
    """Keep the item's brain note in step: title == file name, folder, media pointers (one way), tags."""
    if not r.get("brain_note"): return
    p = BRAIN/r["brain_note"]
    if not p.exists(): return
    raw, body = split_note(p)
    raw = set_fm(raw, "title", f"title: {q(r['name'])}")
    raw = set_fm(raw, "category_path", f"category_path: {q(r.get('category_path',''))}")
    raw = re.sub(r"(?m)^images_dir:.*\n?(?:[ \t]+\S.*\n?)*", "", raw)
    raw = set_list(raw, "media_files", [f"Inspo/{rel(f)}" for f in rec_files(r)])
    raw = set_fm(raw, "auto_sorted", f"auto_sorted: {'true' if r.get('auto_sorted') else 'false'}")
    raw = re.sub(r"(?m)^pending_image:.*\n?", "", raw)
    if r.get("tags") is not None: raw = set_list(raw, "tags", r["tags"])
    raw = set_fm(raw, "updated", f"updated: {datetime.date.today()}")
    p.write_text(f"---\n{raw}\n---\n{body}")

# ---------------------------------------------------------------- moving items (single place that touches paths)
@locked
def place(r, category=None, name=None, by="system", action="move", tags=None):
    """Put an item's files where its category/name say, rename to match the title, re-embed identity, update note and log."""
    old_folder, old_name, old_cat = r["folder"], r["name"], r.get("category_path")
    if category: r["category_path"] = category
    if tags is not None: r["tags"] = tags
    if name and safe(name) != r["name"]:
        r["name"] = unique_name(safe(name), own=[f["name"] for f in r["files"]])
    dest = target_dir(r["category_path"]); dest.mkdir(parents=True, exist_ok=True)
    kinds = [f["kind"] for f in r["files"]]
    new_names = file_names(r["name"], kinds)
    src_dir = LIB/old_folder; moved = False
    for f, nn in zip(r["files"], new_names):
        a, b = src_dir/f["name"], dest/nn
        if a != b and a.exists():
            if b.exists(): raise FileExistsError(f"{b.name} already exists")
            shutil.move(str(a), str(b)); moved = True
        f["name"] = nn
    r["folder"] = rel(dest) if dest != LIB else ""
    embed(r); rec_save(r); sync_note(r)
    if moved or old_cat != r.get("category_path") or old_name != r["name"]:
        log(action=action, id=r["id"], name=r["name"], from_folder=old_folder, to_folder=r["folder"],
            from_category=old_cat, to_category=r.get("category_path"), from_name=old_name, by=by)
    prune_empty(src_dir)
    return r

def prune_empty(d):
    d = Path(d)
    while d != LIB and d.exists() and d.is_dir() and not any(d.iterdir()):
        d.rmdir(); d = d.parent

# ---------------------------------------------------------------- live subfolder rule
@locked
def balance():
    """Split a folder into sub-folders only when it holds >= split_min_items items and a sub-category holds >= split_min_group
    of them; fold sub-folders back up when they (or their parent) drop below. Logged in moves.log."""
    N, M = CONFIG["split_min_items"], CONFIG["split_min_group"]
    recs = [r for r in all_records() if r.get("files") and all((LIB/r["folder"]/f["name"]).exists() for f in r["files"])]
    moved = 0
    def under(path):
        p = rel(path) if path != LIB else ""
        return [r for r in recs if r["folder"] == p or r["folder"].startswith(p + "/")] if p else recs
    def direct(path):
        p = rel(path) if path != LIB else ""
        return [r for r in recs if r["folder"] == p]
    def visit(d, depth):
        nonlocal moved
        total = under(d)
        # fold sub-folders that are too small (or whose parent is below the threshold)
        if d.exists():
            for sub in [c for c in d.iterdir() if c.is_dir()]:
                if len(total) < N or len(under(sub)) < M:
                    for r in under(sub):
                        _relocate(r, d); moved += 1
                    prune_empty(sub)
        # split
        if len(total) >= N:
            groups = {}
            for r in direct(d):
                parts = (r.get("category_path") or "_Inbox").split("/")
                if len(parts) > depth: groups.setdefault(parts[depth], []).append(r)
            for comp, rs in groups.items():
                if len(rs) >= M:
                    sub = d/comp; sub.mkdir(exist_ok=True)
                    for r in rs: _relocate(r, sub); moved += 1
        if d.exists():
            for c in [c for c in d.iterdir() if c.is_dir()]: visit(c, depth + 1)
    def _relocate(r, dest):
        src = LIB/r["folder"]
        for f in r["files"]:
            a, b = src/f["name"], dest/f["name"]
            if a != b and a.exists(): shutil.move(str(a), str(b))
        old = r["folder"]; r["folder"] = rel(dest); rec_save(r); sync_note(r); embed(r)
        log(action="balance", id=r["id"], name=r["name"], from_folder=old, to_folder=r["folder"], by="balance")
    for top in [c for c in LIB.iterdir() if c.is_dir()]: visit(top, 1)
    for d in sorted((p for p in LIB.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)): prune_empty(d)
    return moved

# ---------------------------------------------------------------- reconcile: files <-> records, by embedded ID first
@locked
def reconcile():
    """Scan the library and bring records in line with what is on disk. A file found under another name or folder is matched by
    its embedded ID; a record's title follows its file name; media with no ID (added by hand) is adopted and tagged."""
    files = sorted(p for p in LIB.rglob("*") if p.is_file() and p.suffix.lower() in MEDIA) if LIB.exists() else []
    try: cache = json.loads(CACHE.read_text())
    except Exception: cache = {}
    fresh, todo = {}, []
    for p in files:
        st = p.stat(); key = [st.st_mtime_ns, st.st_size]
        c = cache.get(str(p))
        if c and c["k"] == key: fresh[str(p)] = c
        else: todo.append((p, key))
    if todo:
        ids = read_ids([p for p, _ in todo])
        for p, key in todo: fresh[str(p)] = {"k": key, "id": (ids.get(str(p)) or (None, None))[0]}
    changed = False
    by_id = {}; orphans = []
    for p in files:
        i = fresh[str(p)]["id"]
        (by_id.setdefault(i, []).append(p) if i else orphans.append(p))
    recs = {r["id"]: r for r in all_records()}
    # known IDs: refresh folder / names / titles from where the files actually are (a rename or move in Finder resolves by ID)
    def kind_of(p): return "video" if p.suffix == ".mp4" else "still" if p.stem.endswith(" still") else "image"
    def order(p):
        m = re.search(r" (\d+)$", p.stem); return ({"image": 0, "video": 1, "still": 2}[kind_of(p)], int(m.group(1)) if m else 1, p.name)
    for i, ps in by_id.items():
        r = recs.get(i)
        if not r: orphans += ps; continue
        found = sorted(ps, key=order)
        main = found[0]
        folder = rel(main.parent) if main.parent != LIB else ""
        nimg = sum(1 for p in found if kind_of(p) == "image")
        stem = re.sub(r" \d+$", "", main.stem) if (kind_of(main) == "image" and nimg > 1) else main.stem
        old_by_name = {f["name"]: f for f in r["files"]}
        newfiles = [{"name": p.name, "sha256": (old_by_name.get(p.name) or {}).get("sha256"), "kind": kind_of(p), **{k: v for k, v in (old_by_name.get(p.name) or {}).items() if k in ("w", "h")}} for p in found]
        if folder != r["folder"] or stem != r["name"] or [f["name"] for f in newfiles] != [f["name"] for f in r["files"]]:
            old = (r["folder"], r["name"])
            r["folder"], r["name"], r["files"] = folder, stem, newfiles
            rec_save(r); sync_note(r); embed(r); changed = True
            log(action="reconcile", id=i, name=stem, from_folder=old[0], to_folder=folder, from_name=old[1], by="reconcile")
    # media with no (or an unknown) ID: adopt as a new item
    adopted = {}
    orphans = [p for p in orphans if time.time() - p.stat().st_mtime > 20]      # a file touched in the last 20 s is probably being filed right now
    for p in orphans:
        stem = re.sub(r" \d+$", "", p.stem); stem = re.sub(r" still$", "", stem)
        adopted.setdefault((str(p.parent), stem), []).append(p)
    for (parent, stem), ps in adopted.items():
        top = Path(parent).relative_to(LIB).parts if Path(parent) != LIB else ()
        r = {"id": new_id(), "name": stem, "category_path": "/".join(top) or "_Inbox", "tags": [], "source_url": None, "link": None,
             "date_added": str(datetime.date.today()), "brain_note": None, "folder": rel(Path(parent)) if Path(parent) != LIB else "",
             "files": [{"name": p.name, "sha256": None, "kind": ("video" if p.suffix == ".mp4" else "still" if p.stem.endswith(" still") else "image")} for p in sorted(ps)],
             "history": [{"at": now(), "action": "adopted", "by": "reconcile"}]}
        embed(r); rec_save(r); changed = True
        log(action="adopt", id=r["id"], name=stem, to_folder=r["folder"], by="reconcile")
    if changed or todo:
        for p in files:   # refresh cache for files rewritten by embed()
            st = p.stat(); fresh[str(p)]["k"] = [st.st_mtime_ns, st.st_size]
            if not fresh[str(p)].get("id"):
                got = read_ids([p]).get(str(p)); fresh[str(p)]["id"] = (got or (None, None))[0]
        DATA.mkdir(parents=True, exist_ok=True)
        CACHE.write_text(json.dumps({k: v for k, v in fresh.items() if Path(k).exists()}))
    return changed


# ---------------------------------------------------------------- deleting one file of an item (private, on request)
ORIGINALS = HOME/"inspo-media"/"originals"
@locked
def delete_file(rid, fname, by="app"):
    """Delete one image (or the video) of an item from the filesystem, with its Pi-side original and hash-index entry.
    The remaining files are renumbered ("X 1, X 3" -> "X 1, X 2"; a lone image becomes "X.webp"). Deleting the last picture deletes the item
    (its record and, if the pipeline wrote it, its brain note). The iCloud mirror then removes the file there too."""
    import sqlite3
    r = rec_load(rid)
    if not r: raise ValueError("unknown item")
    f = next((x for x in r["files"] if x["name"] == fname), None)
    if not f: raise ValueError("unknown file")
    if f["kind"] == "still": raise ValueError("delete the video, not its still")
    folder = LIB/r["folder"]; con = sqlite3.connect(DATA/"index.sqlite")
    def forget(x):
        (folder/x["name"]).unlink(missing_ok=True)
        if x.get("sha256"):
            for o in ORIGINALS.glob(f"{x['sha256']}.*"): o.unlink(missing_ok=True)
            con.execute("delete from files where sha=?", (x["sha256"],))
    remaining = [x for x in r["files"] if x is not f]
    if f["kind"] == "video":                                                # the still becomes the cover image again
        remaining = [dict(x, kind="image") if x["kind"] == "still" else x for x in remaining]
    if not [x for x in remaining if x["kind"] in ("image", "video")]:      # that was the last picture: the item goes
        for x in r["files"]: forget(x)
        con.commit(); rec_path(rid).unlink(missing_ok=True)
        if r.get("brain_note"):
            p = BRAIN/r["brain_note"]
            if p.exists():
                raw, body = split_note(p)
                if any(k in raw for k in ("shared as a link", "added as a file", "added in iCloud")): p.unlink()                    # written by the pipeline: goes with the item
                else:
                    raw = set_fm(raw, "pending_image", "pending_image: true"); raw = re.sub(r"(?m)^media_files:.*\n(?:- .*\n?)*", "", raw)
                    p.write_text(f"---\n{raw}\n---\n{body}")
        log(action="delete-item", id=rid, name=r["name"], reason="last picture deleted", by=by); prune_empty(folder)
        return None
    forget(f); con.commit()
    if f["kind"] == "video": r["video_kept"] = False; r["cover"] = True    # video removed: back to the cover image
    r["files"] = remaining; renumber(r)
    r.setdefault("history", []).append({"at": now(), "action": "delete-file", "file": fname, "by": by})
    embed(r); rec_save(r); sync_note(r)
    log(action="delete-file", id=rid, name=r["name"], file=fname, by=by)
    return r


@locked
def set_cover(rid, fname, by="app"):
    """Make one image of a multi-image item the cover: it moves to the front of the stack and the files renumber to match."""
    r = rec_load(rid)
    if not r: raise ValueError("unknown item")
    imgs = [x for x in r["files"] if x["kind"] == "image"]
    f = next((x for x in imgs if x["name"] == fname), None)
    if not f: raise ValueError("unknown image")
    if imgs[0] is f or imgs[0]["name"] == fname: raise ValueError("already the cover")
    others = [x for x in r["files"] if x["kind"] != "image"]
    r["files"] = [f] + [x for x in imgs if x["name"] != fname] + others
    renumber(r)
    r.setdefault("history", []).append({"at": now(), "action": "set-cover", "by": by})
    embed(r); rec_save(r); sync_note(r)
    log(action="set-cover", id=rid, name=r["name"], by=by)
    return r
