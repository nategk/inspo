#!/home/nate/.venvs/inspo/bin/python
"""Background visual sorter for inspo. One item at a time, low priority (see inspo-visual.service).
Per item.json it computes the CLIP zero-shot score (image vs taxonomy) blended with the existing text signal
(Haiku category/confidence, name+tags) and records it under item["visual"].
  - item in _Inbox, combined confidence >= VISUAL_MIN, not previously rejected by a person -> moves.edit(auto-sort):
    same path as the filer's Haiku auto-sort, so moves.log gets a line, auto_sorted=True and the app's undo works.
  - below the bar -> stays in _Inbox with suggested_category/confidence (never overwrites a higher-confidence Haiku suggestion).
  - item already filed (by Haiku or a person) -> annotation only (visual + tag suggestions); never moved.
Never touches the web app. Dry run: visual_sorter.py --dry-run [--once]."""
import sys, os, json, time, datetime, argparse, traceback
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import filer, moves, visual, store
LIB = filer.LIB
MIN = float(os.environ.get("INSPO_VISUAL_MIN", "0.80"))      # combined-confidence bar, same meaning as INSPO_AUTO_MIN
VERSION = f"{visual.MODEL}-v2"
IDLE = int(os.environ.get("INSPO_VISUAL_IDLE", "60"))        # seconds between scans when nothing to do
GAP = float(os.environ.get("INSPO_VISUAL_GAP", "1"))         # pause between items

def now(): return datetime.datetime.now().isoformat(timespec="seconds")
def items():
    """Item records (~/inspo-data/items); the first element is the item's folder."""
    for j in store.all_records():
        yield (LIB/j["folder"]), j
def vocab():
    v = {}
    for _, j in items():
        for t in j.get("tags") or []: v[t] = v.get(t, 0)+1
    return [t for t, _ in sorted(v.items(), key=lambda kv: -kv[1])]
def pick_image(d, j):
    fs = j.get("files") or []
    c = [d/f["name"] for f in fs if f["kind"] == "image"] or [d/f["name"] for f in fs if f["kind"] == "still"]
    c = [p for p in c if p.exists()]
    return c[0] if c else None
def rejected(j):
    """A person undid or corrected an auto-sort: don't fight them."""
    return any(h.get("action") == "undo" or (h.get("by") == "app" and h.get("action") != "auto-sort") for h in j.get("history", []))
def needs_work(j):
    v = j.get("visual") or {}
    if v.get("version") != VERSION: return True
    return False

def process(d, j, dry=False):
    rel = j["id"]; img = pick_image(d, j)
    if not img: return None
    in_inbox = j.get("category_path") == "_Inbox"
    # text signal: for filed items the stored category is the (Haiku/human) answer; for inbox items, the suggestion + its confidence
    hc, hconf = (j.get("suggested_category"), j.get("confidence")) if in_inbox else (None, 0)
    r = visual.score(img, j.get("name", ""), j.get("tags") or [], hc, hconf or 0)
    tags = visual.tag_scores(img, vocab(), k=6, min_p=0.02)
    rec = {"version": VERSION, "at": now(), "category": r["category"], "confidence": r["confidence"], "image_only": r["image_only"],
           "image_conf": r["image_conf"], "runner_up": r["combined"], "tag_suggestions": tags}
    action = "annotated"
    if in_inbox and not rejected(j) and r["confidence"] >= MIN and r["category"] in filer.TAX:
        action = "auto-sorted"
    if dry: return rel, action, rec
    # re-read right before writing so a concurrent app edit isn't clobbered
    cur = store.rec_load(j["id"]); cur["visual"] = rec
    if action == "auto-sorted":
        if cur.get("category_path") != "_Inbox": action = "annotated"       # someone moved it meanwhile
    elif in_inbox:
        old = cur.get("confidence") or 0
        if not cur.get("suggested_category") or r["confidence"] > old: cur["suggested_category"] = r["category"]; cur["confidence"] = r["confidence"]
    store.rec_save(cur)
    if action == "auto-sorted":
        new_rel = moves.edit(rel, category=r["category"], action="auto-sort", auto=True, by="visual")
        rel = new_rel
    return rel, action, rec

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--once", action="store_true"); ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--only-inbox", action="store_true"); a = ap.parse_args()
    while True:
        did = 0
        # inbox first (they are what a person is waiting on), then newest filed items for annotation
        todo = [(d, j) for d, j in items() if needs_work(j)]
        todo.sort(key=lambda x: (x[1].get("category_path") != "_Inbox", x[1].get("date_added", "")), reverse=False)
        for d, j in todo:
            if a.only_inbox and j.get("category_path") != "_Inbox": continue
            t = time.time()
            try: out = process(d, j, a.dry_run)
            except Exception:
                print("! failed", d, traceback.format_exc(limit=3), flush=True); out = None
                try:   # don't retry a broken item every scan
                    cur = store.rec_load(j["id"]); cur["visual"] = {"version": VERSION, "at": now(), "error": True}
                    store.rec_save(cur)
                except Exception: pass
            if out:
                did += 1; print(f"{out[0]}: {out[1]} -> {out[2]['category']} ({out[2]['confidence']}) {time.time()-t:.1f}s", flush=True)
            time.sleep(GAP)
            if a.dry_run: continue
        if a.once: break
        if not did: visual.release(); time.sleep(IDLE)
        elif a.dry_run: break

if __name__ == "__main__": main()
