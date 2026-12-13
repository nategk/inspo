#!/home/nate/.venvs/inspo/bin/python
"""Background classifier: one request at a time from ~/inspo-media/classify-queue/<id>.req.json -> <id>.out.json.
Run at low priority by inspo-classifier.service. filer.py falls back to a direct classify.py call if this isn't running."""
import json, time, os, sys
from pathlib import Path
sys.path.insert(0, str(Path(__file__).parent)); import classify
Q = Path.home()/"inspo-media/classify-queue"; Q.mkdir(exist_ok=True)
classify.text_matrix([classify.label_text(p) for p in classify.TAX])   # warm caches
while True:
    reqs = sorted(Q.glob("*.req.json"), key=lambda p: p.stat().st_mtime)
    if not reqs: time.sleep(1); continue
    r = reqs[0]; out = r.with_name(r.name.replace(".req.", ".out."))
    try: a = json.loads(r.read_text()); res = classify.classify(a["image"], a.get("url", ""))
    except Exception as e: res = {"category": None, "confidence": 0, "error": str(e)}
    out.with_suffix(".tmp").write_text(json.dumps(res)); out.with_suffix(".tmp").rename(out); r.unlink()
