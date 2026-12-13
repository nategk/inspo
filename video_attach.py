#!/home/nate/.venvs/inspo/bin/python
"""Replace an item's cover image with its video, on request (the card's "Replace with video" prompt).
The video is downloaded from the item's link (the Pi keeps no originals).
The cover image stays as the item's still, so the file set becomes `<Name>.mp4` + `<Name> still.webp`. usage: video_attach.py <item id>"""
import os, shutil, sys, tempfile
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pathlib import Path
import store, filer

rid = sys.argv[1]
r = store.rec_load(rid)
if not r: sys.exit("unknown item")
if any(f["kind"] == "video" for f in r["files"]): sys.exit("already has video")
tmp = Path(tempfile.mkdtemp())
vids = filer.fetch_video(r["video_url"], tmp/"dl") if r.get("video_url") else []
if not vids: sys.exit("no video available for this item")
src = vids[0]; sha = filer.sha256(src)
mp4 = filer.to_mp4(src, tmp/"out.mp4")
_lk = store.lib_lock(); _lk.__enter__()
folder = store.LIB/r["folder"]
imgs = [f for f in r["files"] if f["kind"] == "image"]
newname = ".new-video.mp4"; shutil.move(str(mp4), str(folder/newname))
video = {"name": newname, "sha256": sha, "kind": "video"}
if r.get("cover") and len(imgs) == 1:
    imgs[0]["kind"] = "still"; r["files"] = [video, imgs[0]]       # replace: the cover becomes the video's still
else:
    r["files"] = imgs + [video]                                      # a carousel that also had video: keep the images, add the video
store.renumber(r)
r["video_kept"] = True; r["cover"] = False
r.setdefault("history", []).append({"at": store.now(), "action": "video-added", "by": "app"})
store.ensure_dims(r); store.embed(r); store.rec_save(r); store.sync_note(r)
store.log(action="video-added", id=rid, name=r["name"], by="app")
store.balance(); print("video added:", r["name"])
_lk.__exit__(None, None, None)
