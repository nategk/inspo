#!/home/nate/.venvs/inspo/bin/python
"""iCloud is the source of truth for the library; the Pi keeps only a working mirror (media only: .webp and .mp4).

Run around each push (see bin/push.sh):
  icloud_sync.py pre   bring Finder-side changes down to the Pi before the mirror runs
  icloud_sync.py post  record what iCloud holds after a successful mirror (the manifest)

The manifest is the list of files iCloud held at the last confirmed sync. Comparing it with iCloud now and the Pi now says who changed what:
  in iCloud, not on the Pi, not in the manifest   -> new in Finder (dropped in, or a rename)   -> pulled down
  on the Pi, not in iCloud, in the manifest        -> deleted (or renamed away) in Finder       -> removed on the Pi
  in iCloud, not on the Pi, in the manifest        -> removed by the Pi (the app)                -> the mirror removes it in iCloud
  on the Pi, not in iCloud, not in the manifest    -> new on the Pi                              -> the mirror uploads it
A rename in Finder is a new name plus a vanished old name; the file carries its embedded ID, so the item follows it (store.reconcile).
Guards: a failed or empty iCloud listing changes nothing, and a run that would remove more than max(10, 20%) of the library stops."""
import json, os, subprocess, sys, tempfile
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store

REMOTE = "iCloud:Documents/Inspo"
MANIFEST = store.DATA/"icloud-manifest.json"
FILTER = ["--include", "*.webp", "--include", "*.mp4"]

def icloud_files():
    r = subprocess.run(["rclone", "lsjson", "-R", "--files-only", "--no-modtime", "--no-mimetype", *FILTER, REMOTE], capture_output=True, text=True, timeout=900)
    if r.returncode: raise RuntimeError("listing iCloud failed: " + r.stderr[-300:])
    return {e["Path"]: e["Size"] for e in json.loads(r.stdout or "[]")}

def local_files():
    return {str(p.relative_to(store.LIB)): p.stat().st_size for p in store.LIB.rglob("*") if p.is_file() and p.suffix.lower() in store.MEDIA}

def load_manifest():
    try: return json.loads(MANIFEST.read_text())
    except Exception: return None

@store.locked
def pre():
    man = load_manifest()
    if man is None: print("no manifest yet: the first mirror will create it"); return 0
    ic = icloud_files(); loc = local_files()
    if not ic and man: print("iCloud listing is empty but the manifest is not: refusing to change anything"); return 2
    gone = sorted(r for r in loc if r in man and r not in ic)            # removed (or renamed away) in Finder
    new = sorted(r for r in ic if r not in loc and r not in man)          # added (or renamed to) in Finder
    limit = max(10, int(0.2 * max(len(man), 1)))
    if len(gone) > limit:
        print(f"iCloud shows {len(gone)} files removed (limit {limit}): stopping, nothing changed. Check iCloud, then run with --force."); return 3 if "--force" not in sys.argv else 0
    affected = set()
    by_path = {}
    for r in store.all_records():
        for f in store.rec_files(r): by_path[str(f.relative_to(store.LIB))] = r["id"]
    for rel in gone:
        if rel in by_path: affected.add(by_path[rel])
        (store.LIB/rel).unlink(missing_ok=True)
        store.log(action="icloud-removed", file=rel, by="icloud-sync")
    if new:
        with tempfile.NamedTemporaryFile("w", suffix=".txt", delete=False) as t: t.write("\n".join(new)); lst = t.name
        r = subprocess.run(["rclone", "copy", REMOTE, str(store.LIB), "--files-from", lst, "--transfers", "4"], capture_output=True, text=True); os.unlink(lst)
        if r.returncode: print("pull failed:", r.stderr[-300:]); return 4
        for rel in new: store.log(action="icloud-added", file=rel, by="icloud-sync")
    if gone or new: store.reconcile()                                      # follows renames by embedded ID, adopts new files
    # items whose every file vanished from iCloud and did not come back under another name are gone for good
    import sqlite3
    con = sqlite3.connect(store.DATA/"index.sqlite")
    for rid in affected:
        r = store.rec_load(rid)
        if not r or any(f.exists() for f in store.rec_files(r)): continue
        for f in r["files"]:
            if f.get("sha256"): con.execute("delete from files where sha=?", (f["sha256"],))
        store.rec_path(rid).unlink(missing_ok=True)
        if r.get("brain_note"):
            p = store.BRAIN/r["brain_note"]
            if p.exists():
                raw, body = store.split_note(p)
                if any(k in raw for k in ("shared as a link", "added as a file", "added in iCloud")): p.unlink()
                else:
                    import re
                    raw = store.set_fm(raw, "pending_image", "pending_image: true"); raw = re.sub(r"(?m)^media_files:.*\n(?:- .*\n?)*", "", raw)
                    p.write_text(f"---\n{raw}\n---\n{body}")
        store.log(action="icloud-item-removed", id=rid, name=r["name"], by="icloud-sync")
    con.commit()
    store.balance()
    print(f"iCloud -> Pi: {len(new)} added, {len(gone)} removed, {len(affected)} items touched")
    return 0

def post():
    ic = icloud_files()
    MANIFEST.write_text(json.dumps(ic)); print(f"manifest: {len(ic)} files in iCloud")
    return 0

if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else ""
    try: sys.exit({"pre": pre, "post": post}[cmd]())
    except KeyError: sys.exit("usage: icloud_sync.py pre|post [--force]")
    except RuntimeError as e: print(e); sys.exit(1)
