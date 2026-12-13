#!/home/nate/.venvs/inspo/bin/python
"""Pull an Instagram saved collection through the normal filer pipeline. Read-only: it never likes, unsaves, follows or posts.
Uses the login saved in the Pi's browser profile (cookies exported by ig_session.py). Paced gently: random 8-15 s between posts,
and gallery-dl's own request sleeps. Resumable: posts whose URL is already in the item records are skipped.

Images only from Instagram by default (Nate, 2026-12-12): a reel or video post is filed as its cover image with the post link, and the card offers "Replace with video"; in a mixed carousel only the images are taken. Motion and 3D keeps the video.
usage: ig_ingest.py --job Hint=<collection-url> [--job ...] [--limit N] [--enumerate-only]"""
import argparse, hashlib, json, os, random, subprocess, sys, time
from pathlib import Path
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import store

HOME = Path.home(); VENV = HOME/".venvs/inspo/bin"; COOK = HOME/".config/inspo/instagram.cookies.txt"
FAILED = store.DATA/"ig-failed.jsonl"; SKIPPED = store.DATA/"ig-skipped.jsonl"
def listing_path(url): return store.DATA/f"ig-listing-{hashlib.md5(url.encode()).hexdigest()[:8]}.json"

def enumerate_posts(url):
    """One entry per post (shortcode): url, username, fullname, caption, date, location. Metadata only, nothing downloaded."""
    r = subprocess.run([str(VENV/"gallery-dl"), "--cookies", str(COOK), "--sleep-request", "3-6", "-j", url], capture_output=True, text=True)
    posts = {}
    for e in json.loads(r.stdout or "[]"):
        if e[0] != 3: continue
        m = e[2]; sc = m.get("shortcode")
        if not sc: continue
        vid = str(e[1]).startswith("ytdl:") or str(e[1]).split("?")[0].endswith(".mp4") or m.get("extension") == "mp4" or "/reel/" in (m.get("post_url") or "")
        if sc in posts:
            posts[sc]["n_video" if vid else "n_image"] += 1; posts[sc]["video"] = posts[sc]["n_image"] == 0; continue
        posts[sc] = {"n_video": int(vid), "n_image": int(not vid), "video": vid, "shortcode": sc, "url": m.get("post_url") or f"https://www.instagram.com/p/{sc}/", "username": m.get("username"),
                     "fullname": m.get("fullname"), "caption": (m.get("description") or "").strip(), "date": str(m.get("date") or ""),
                     "location": (m.get("location_slug") or ""), "count": m.get("count")}
    if r.returncode and not posts: print("gallery-dl:", r.stderr[-300:])
    return list(posts.values())

def run_job(hint, url, limit):
    LP = listing_path(url)
    if not LP.exists():
        posts = enumerate_posts(url); LP.write_text(json.dumps(posts, indent=1, ensure_ascii=False))
        print(f"[{hint}] enumerated {len(posts)} posts", flush=True)
    raw = json.loads(LP.read_text())
    grouped = {}          # gallery-dl lists every carousel image under its own shortcode; a post is identified by its link
    for e in raw:
        g = grouped.setdefault(e["url"].rstrip("/"), {**e, "n_image": 0, "n_video": 0})
        g["n_image"] += e.get("n_image", 0 if e.get("video") else 1); g["n_video"] += e.get("n_video", 1 if e.get("video") else 0)
    posts = []
    for g in grouped.values(): g["video"] = g["n_image"] == 0; posts.append(g)
    have = {(r.get("source_url") or "").rstrip("/") for r in store.all_records()}
    skipped = []        # nothing is skipped any more: video posts are filed as their cover image
    todo = [p for p in posts if p["url"].rstrip("/") not in have]
    with open(SKIPPED, "a") as f:
        for p in skipped: f.write(json.dumps({"hint": hint, "url": p["url"], "reason": "video only (images only from Instagram by default)"}) + "\n")
    print(f"[{hint}] {len(posts)} in the collection: {len(skipped)} skipped as video-only, {len(posts)-len(skipped)-len(todo)} already filed, {len(todo)} to do", flush=True)
    if limit: todo = todo[:limit]
    ok = bad = 0
    for i, p in enumerate(todo, 1):
        meta = {"instagram_user": p["username"], "instagram_name": p["fullname"], "caption": p["caption"][:2000], "posted": p["date"][:10],
                "location": p["location"], "username": p["username"], "fullname": p["fullname"], "n_video": p.get("n_video", 0)}
        cmd = [str(VENV/"python"), "-I", str(Path(__file__).with_name("filer.py")), "url", p["url"], "--hint", hint, "--meta-json", json.dumps(meta)]
        t = time.time()
        try:
            r = subprocess.run(cmd, capture_output=True, text=True, timeout=2400)
            out = (r.stdout + r.stderr).strip().splitlines()
        except subprocess.TimeoutExpired:
            out = ["timed out after 40 min"]
        filed = any("filed ->" in l or "extra image" in l for l in out) or any("exact duplicate" in l for l in out)
        print(f"[{hint} {i}/{len(todo)}] {p['shortcode']} @{p['username']}: {'ok' if filed else 'FAILED'} | {out[-1][:110] if out else ''} ({time.time()-t:.0f}s)", flush=True)
        if filed: ok += 1
        else:
            bad += 1
            with open(FAILED, "a") as f: f.write(json.dumps({"shortcode": p["shortcode"], "url": p["url"], "tail": out[-4:], "at": store.now()}) + "\n")
        time.sleep(random.uniform(8, 15))
    return ok, bad, len(skipped)

def main():
    ap = argparse.ArgumentParser(); ap.add_argument("--job", action="append", default=[], help="Hint=collection-url"); ap.add_argument("--limit", type=int, default=0)
    a = ap.parse_args(); store.DATA.mkdir(parents=True, exist_ok=True)
    tot = [0, 0, 0]
    for j in a.job:
        hint, url = j.split("=", 1)
        r = run_job(hint, url, a.limit); tot = [x + y for x, y in zip(tot, r)]
    print(f"done: {tot[0]} ok, {tot[1]} failed, {tot[2]} skipped as video-only", flush=True)

if __name__ == "__main__": main()
