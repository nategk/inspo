#!/home/nate/.venvs/inspo/bin/python
"""Local classifier (no network LLM, no Claude). SigLIP-base zero-shot (ONNX, CPU) scores the image against taxonomy
folders and the library's existing tags; page metadata (og tags, JSON-LD via extruct) supplies name/price/specs.
Usage: classify.py <image-file> [source-url]    Prints one JSON object (same contract as the old Haiku version)."""
import sys, os, json, re, html as H, numpy as np
from pathlib import Path
import onnxruntime as ort
from tokenizers import Tokenizer
from PIL import Image
HERE = Path(__file__).parent; M = HERE/"models/siglip"; LIB = Path.home()/"inspo-media/Inspo"; CACHE = HERE/"models/text_cache.npz"
TAX = [p for p in json.loads((HERE/"taxonomy.json").read_text())]
def so():
    o = ort.SessionOptions(); o.intra_op_num_threads = int(os.environ.get("INSPO_THREADS", "2")); return o
_tok = Tokenizer.from_file(str(M/"tokenizer.json")); _tok.enable_padding(length=64, pad_id=1); _tok.enable_truncation(64)
def embed_text(strs, sess=None):
    sess = sess or ort.InferenceSession(str(M/"onnx/text_model_quantized.onnx"), so(), providers=["CPUExecutionProvider"])
    out = []
    for i in range(0, len(strs), 16):
        ids = np.array([e.ids for e in _tok.encode_batch([s.lower() for s in strs[i:i+16]])], dtype=np.int64)
        out.append(sess.run(None, {"input_ids": ids})[1])
    v = np.concatenate(out); return v/np.linalg.norm(v, axis=1, keepdims=True)
def embed_image(path):
    im = Image.open(path).convert("RGB").resize((224, 224), Image.BICUBIC)
    x = (np.asarray(im, dtype=np.float32)/255-0.5)/0.5
    sess = ort.InferenceSession(str(M/"onnx/vision_model_quantized.onnx"), so(), providers=["CPUExecutionProvider"])
    v = sess.run(None, {"pixel_values": x.transpose(2,0,1)[None]})[1]; return (v/np.linalg.norm(v, axis=1, keepdims=True))[0]
HINT = {"Digital": "a screenshot of a website, app or user interface design", "Graphic design": "a graphic design piece: poster, branding, packaging or layout",
  "Type": "typography, lettering or typeface specimen", "Motion and 3D": "a 3D render or motion graphics frame", "Photography": "an artistic photograph, photo of a person or scene",
  "Film": "a still frame from a film", "Art": "an artwork: painting, drawing, sculpture or print", "Materials": "a close-up of a material surface or texture",
  "Objects": "a product photo of an object, furniture or appliance on a plain background", "Vehicles": "a car, bike or vehicle", "Clothing": "a garment, shoes or fashion item",
  "Architecture": "the exterior of a building", "Interiors": "an interior room design", "Landscape": "a landscape, garden or outdoor nature scene"}
try: HINT.update(json.loads((HERE/"taxonomy_hints.json").read_text()))   # hand-written hints win; keyed by top-level or full path
except Exception: pass
def label_text(p):  # prompt for a folder path, parent gives context
    if p in HINT and "/" in p: return HINT[p]
    parts = p.split("/"); h = HINT.get(parts[0], parts[0])
    return h if len(parts) == 1 else f"{h}, {parts[-1].lower()}"
def vocab():  # existing tags in the library, flat
    t = {}
    for f in (Path.home()/"inspo-data/items").glob("*.json"):
        try:
            for x in json.loads(f.read_text()).get("tags", []): t[x] = t.get(x, 0)+1
        except Exception: pass
    return sorted(t)
def text_matrix(labels, kind="labels"):
    key = json.dumps(labels); cp = CACHE.with_name(f"text_cache_{kind}.npz")
    if cp.exists():
        z = np.load(cp, allow_pickle=True)
        if str(z["key"]) == key: return z["m"]
    m = embed_text(labels); np.savez(cp, key=key, m=m); return m
def meta(url):
    import requests, extruct
    try: t = requests.get(re.sub(r"/media/?$", "", url), headers={"User-Agent": "Mozilla/5.0"}, timeout=20).text
    except Exception: return {}
    out = {}
    try:
        d = extruct.extract(t, uniform=True, syntaxes=["opengraph", "json-ld", "microdata"])
        for it in d.get("json-ld", [])+d.get("microdata", [])+d.get("opengraph", []):
            if it.get("@type") in ("Product", "product") or it.get("og:type", "").startswith("product"):
                out["name"] = it.get("name") or it.get("og:title"); o = it.get("offers") or {}
                o = o[0] if isinstance(o, list) and o else o
                if isinstance(o, dict) and o.get("price"): out["price"] = f'{o.get("priceCurrency","")} {o["price"]}'.strip()
                if it.get("brand"): out["brand"] = it["brand"].get("name") if isinstance(it["brand"], dict) else it["brand"]
        og = {k: v for it in d.get("opengraph", []) for k, v in it.items()}
        out.setdefault("name", og.get("og:title")); out["desc"] = og.get("og:description") or ""
    except Exception: pass
    if not out.get("name"):
        ti = re.findall(r"<title>(.*?)</title>", t, re.S)
        if ti: out["name"] = H.unescape(ti[0]).strip()
    return {k: v for k, v in out.items() if v}
def classify(img, url=""):
    labels = TAX; tags = vocab()
    lm = text_matrix([label_text(p) for p in labels]); iv = embed_image(img)
    s = lm @ iv; z = np.exp((s-s.max())*100); pr = z/z.sum()          # temperature 100 ~ SigLIP's learned scale
    # roll up: top-level mass, then pick best leaf inside best top-level
    top = {}
    for p, q in zip(labels, pr): top[p.split("/")[0]] = top.get(p.split("/")[0], 0)+q
    best_top = max(top, key=top.get)
    leaves = [(p, q) for p, q in zip(labels, pr) if p.split("/")[0] == best_top]
    cat = max(leaves, key=lambda x: x[1])[0]
    leaf_share = dict(leaves)[cat]/sum(q for _, q in leaves)
    conf = float(top[best_top])
    if len(leaves) > 1 and leaf_share < 0.5 and best_top in TAX: cat = best_top   # unsure of the sub-folder: file at the parent
    md = meta(url) if url.startswith("http") else {}
    tg = []
    if tags:
        tm = text_matrix(tags, "tags")
        ts = tm @ iv; tg = [tags[i] for i in np.argsort(-ts)[:8] if ts[i] > np.sort(ts)[-1]-0.04]
    name = (md.get("brand", "")+" "+md["name"]).strip() if md.get("name") else "Unknown "+cat.split("/")[-1].lower()
    j = {"category": cat, "name": name[:90], "tags": tg, "confidence": round(conf, 3), "top": best_top}
    j.update({k: md[k] for k in ("price", "desc") if k in md})
    return j
if __name__ == "__main__":
    print(json.dumps(classify(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "")))
