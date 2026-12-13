"""Edits of already-filed items (rename, re-sort, tags, undo of an auto-sort). All path work happens in store.place();
every change is logged to ~/inspo-data/moves.log and the item's history. Items are addressed by their ID."""
import store

def edit(rid, category=None, tags=None, action="edit", auto=None, by="app", name=None):
    r = store.rec_load(rid)
    if not r: raise ValueError("unknown item")
    if category and category not in store.TAX: raise ValueError("unknown category")
    old = r.get("category_path")
    if auto is False: r["auto_sorted"] = False
    elif auto: r["auto_sorted"] = True; r["auto_sorted_at"] = store.now(); r["auto_from"] = old
    r.setdefault("history", []).append({"at": store.now(), "action": action, "from": old, "to": category or old, "by": by})
    store.place(r, category=category, name=name, tags=tags, by=by, action=action)
    store.balance()
    return rid

def undo(rid):
    r = store.rec_load(rid)
    if not r or not r.get("auto_sorted"): raise ValueError("not auto-sorted")
    return edit(rid, category="_Inbox", action="undo", auto=False)

def log(**k): store.log(**k)
