#!/home/nate/.venvs/inspo/bin/python
"""One-time migration: folder-per-item + item.json  ->  flat media-only folders, embedded IDs, records in ~/inspo-data."""
import sys, os, json, shutil, sqlite3
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pathlib import Path
import store, filer
LIB = store.LIB
old_db = Path.home()/"inspo-media"/"index.sqlite"
rows = {}
if old_db.exists():
    c = sqlite3.connect(old_db)
    for sha, ph, item, path in c.execute("select sha, phash, item, path from files"): rows.setdefault(item, []).append((sha, ph, path))
conn = filer.db(); done = 0
for ij in sorted(LIB.rglob("item.json")):
    j = json.loads(ij.read_text()); folder = ij.parent
    media = sorted(p for p in folder.iterdir() if p.suffix in store.MEDIA)
    if not media: ij.unlink(); shutil.rmtree(folder, ignore_errors=True); continue
    rid = store.new_id(); name = store.unique_name(store.safe(j.get("name") or folder.name))
    cat = j.get("category_path") or "_Inbox"
    def kind(p): return "video" if p.suffix == ".mp4" else "still" if p.stem.startswith("still") else "image"
    media.sort(key=lambda p: ({"image": 0, "video": 1, "still": 2}[kind(p)], p.name))
    dest = store.target_dir(cat); dest.mkdir(parents=True, exist_ok=True)
    names = store.file_names(name, [kind(p) for p in media]); files = []
    old_rel = str(folder.relative_to(LIB)); shas = {r[2]: r for r in rows.get(old_rel, [])}
    for p, nm in zip(media, names):
        shutil.move(str(p), str(dest/nm)); r = shas.get(p.name)
        files.append({"name": nm, "sha256": r[0] if r else None, "kind": kind(p)})
        if r: conn.execute("insert or replace into files values(?,?,?,?,?)", (r[0], r[1], rid, nm, j.get("date_added", "")))
    rec = {k: v for k, v in j.items() if k not in ("files", "sha256", "name", "category_path", "inbox_reason")}
    rec.update({"id": rid, "name": name, "category_path": cat, "tags": j.get("tags") or [], "source_url": j.get("source_url"), "link": j.get("link"),
                "brain_note": j.get("brain_note"), "folder": store.rel(dest) if dest != LIB else "", "files": files})
    rec.setdefault("history", []).append({"at": store.now(), "action": "migrated", "by": "migration"})
    store.embed(rec); store.rec_save(rec); store.sync_note(rec)
    ij.unlink(); shutil.rmtree(folder, ignore_errors=True)
    store.log(action="migrate", id=rid, name=name, from_folder=old_rel, to_folder=rec["folder"], by="migration"); done += 1
    print("migrated:", old_rel, "->", rec["folder"] or ".", "/", name)
conn.commit()
for d in sorted((p for p in LIB.rglob("*") if p.is_dir()), key=lambda p: -len(p.parts)): store.prune_empty(d)
# old stores move out of the media tree's neighbourhood
for f in ("moves.log", "pending.jsonl"):
    src = Path.home()/"inspo-media"/f
    if src.exists(): (store.DATA/f).write_text(((store.DATA/f).read_text() if (store.DATA/f).exists() else "") + src.read_text()); src.unlink()
store.balance(); print("items migrated:", done)
print("json files left in library:", [str(p) for p in LIB.rglob("*.json")])
print("non-media left in library:", [str(p) for p in LIB.rglob("*") if p.is_file() and p.suffix not in store.MEDIA])
