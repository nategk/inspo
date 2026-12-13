#!/home/nate/.venvs/inspo/bin/python
"""Zero-shot visual classifier for the inspo pipeline (CLIP via onnxruntime, CPU).
score(image_path, text_hint=None) -> {"category","confidence","top":[(path,p)...],"tags":[...]}
Image similarity against every taxonomy path (prompted "a photo of ...") is softmaxed, collapsed to the top-level
folder, then blended with the existing text signal (Haiku category+confidence, and/or the item's name+tags embedded with
the same CLIP text tower). Text embeddings of the taxonomy are cached in models/. Nothing here moves files."""
import json, os, hashlib
from pathlib import Path
import numpy as np
from PIL import Image
import onnxruntime as ort
from tokenizers import Tokenizer

HERE = Path(__file__).parent
MODEL = os.environ.get("INSPO_CLIP", "clip-vit-base-patch32")
MD = HERE/"models"/MODEL
TAX = [t for t in json.loads((HERE/"taxonomy.json").read_text())]
MEAN = np.array([0.48145466, 0.4578275, 0.40821073], np.float32); STD = np.array([0.26862954, 0.26130258, 0.27577711], np.float32)
SCALE = 100.0
TOP = [t for t in TAX if "/" not in t]

# short natural-language hints per top-level folder to make prompts less ambiguous
HINT = {"Architecture":"architecture, a building exterior or structure","Interiors":"interior design, a room",
 "Landscape":"landscape design, a garden or outdoor space with plants","Objects":"a product or design object, furniture, lighting, fixtures",
 "Materials":"a close-up material texture or sample","Vehicles":"a vehicle, bike, car or motorcycle","Clothing":"fashion, a garment or clothing",
 "Graphic design":"graphic design, a poster, identity or packaging","Type":"typography, lettering or a typeface specimen",
 "Digital":"a screenshot of a website, app or user interface design","Motion and 3D":"a 3D render or motion graphics frame","Art":"an artwork, painting, drawing or sculpture",
 "Photography":"a fine art photograph, portrait, street or nature photo","Film":"a film still or production design from a movie"}

_tok = None; _txt = None; _vis = None
def _sess(name):
    o = ort.SessionOptions(); o.intra_op_num_threads = int(os.environ.get("INSPO_THREADS", "2")); o.inter_op_num_threads = 1
    return ort.InferenceSession(str(MD/"onnx"/f"{name}_model_quantized.onnx"), o, providers=["CPUExecutionProvider"])
def tok():
    global _tok
    if _tok is None: _tok = Tokenizer.from_file(str(MD/"tokenizer.json")); _tok.enable_truncation(77); _tok.enable_padding(length=77, pad_id=0)
    return _tok
def embed_text(texts):
    global _txt
    if _txt is None: _txt = _sess("text")
    ids = np.array([e.ids for e in tok().encode_batch(texts)], np.int64)
    out = np.concatenate([_txt.run(None, {"input_ids": ids[i:i+32]})[0] for i in range(0, len(ids), 32)])
    return out/np.linalg.norm(out, axis=1, keepdims=True)
def embed_image(path):
    global _vis
    if _vis is None: _vis = _sess("vision")
    im = Image.open(path)
    if getattr(im, "is_animated", False): im.seek(0)
    im = im.convert("RGB"); w, h = im.size; s = 224/min(w, h)
    im = im.resize((max(224, round(w*s)), max(224, round(h*s))), Image.BICUBIC); w, h = im.size
    l, t = (w-224)//2, (h-224)//2; im = im.crop((l, t, l+224, t+224))
    a = ((np.asarray(im, np.float32)/255-MEAN)/STD).transpose(2, 0, 1)[None]
    e = _vis.run(None, {"pixel_values": a})[0]
    return (e/np.linalg.norm(e, axis=1, keepdims=True))[0]

def prompt(path):
    parts = path.split("/"); top = parts[0]; leaf = parts[-1].lower()
    return f"a photo of {HINT[top]}" if len(parts) == 1 else f"a photo of {leaf}, {HINT[top]}"
def tax_emb():
    key = hashlib.md5(("|".join(TAX)+MODEL+"v1").encode()).hexdigest()[:10]; f = MD/f"tax-{key}.npy"
    if f.exists(): return np.load(f)
    e = embed_text([prompt(t) for t in TAX]); np.save(f, e); return e

def softmax(x): x = x-x.max(); e = np.exp(x); return e/e.sum()
def to_top(logits):
    """Max-pool path logits to the top-level folder (so folders with many sub-paths, e.g. Objects, don't win by sheer count), then softmax."""
    m = {t: -1e9 for t in TOP}
    for t, v in zip(TAX, logits): m[t.split("/")[0]] = max(m[t.split("/")[0]], float(v))
    z = softmax(np.array([m[t] for t in TOP])); return dict(zip(TOP, z))

def score(image, name="", tags=(), haiku_cat=None, haiku_conf=0.0, w_img=1.0, w_txt=0.4, w_llm=1.0):
    T = tax_emb(); ie = embed_image(image)
    l_img = SCALE*(T@ie); p_img = softmax(l_img); top_img = to_top(l_img)
    # text signal 1: item name+tags through the CLIP text tower against the same taxonomy
    top_txt = None
    q = ", ".join([name]+list(tags)).strip(", ")
    if q:
        top_txt = to_top(SCALE*(T@embed_text([q[:200]])[0]))
    # text signal 2: the Haiku (page-text) category, as a peaked distribution scaled by its own confidence
    top_llm = None
    if haiku_cat in TAX:
        c = float(haiku_conf or 0); top = haiku_cat.split("/")[0]
        top_llm = {t: (c if t == top else (1-c)/(len(TOP)-1)) for t in TOP}
    # log-linear pooling (product of experts): agreeing signals sharpen the result, disagreeing ones flatten it
    parts = [(w_img, top_img)] + ([(w_txt, top_txt)] if top_txt else []) + ([(w_llm, top_llm)] if top_llm else [])
    lg = np.array([sum(w*np.log(d[t]+1e-6) for w, d in parts) for t in TOP]); pz = softmax(lg); comb = dict(zip(TOP, map(float, pz)))
    best = max(comb, key=comb.get)
    # sub-folder: best-scoring leaf under the chosen top-level, by image
    kids = [(t, p_img[i]) for i, t in enumerate(TAX) if t.split("/")[0] == best]
    leaf = max(kids, key=lambda x: x[1])[0]
    order = np.argsort(-p_img)[:5]
    return {"top": best, "category": leaf, "confidence": round(comb[best], 3), "image_only": max(top_img, key=top_img.get),
            "image_conf": round(max(top_img.values()), 3), "image_top5": [(TAX[i], round(float(p_img[i]), 3)) for i in order],
            "combined": {k: round(v, 3) for k, v in sorted(comb.items(), key=lambda kv: -kv[1])[:4]}}

def tag_scores(image, vocab, k=6, min_p=0.0):
    """Zero-shot rank of existing library tags for this image. vocab: list of tag strings. Returns [(tag, softmax_p)]."""
    vocab = list(dict.fromkeys(v for v in vocab if v))
    if not vocab: return []
    key = hashlib.md5(("|".join(vocab)+MODEL).encode()).hexdigest()[:10]; f = MD/f"tags-{key}.npy"
    E = np.load(f) if f.exists() else embed_text([f"a photo of {v}" for v in vocab])
    if not f.exists():
        for old in MD.glob("tags-*.npy"): old.unlink()
        np.save(f, E)
    p = softmax(SCALE*(E@embed_image(image))); idx = np.argsort(-p)[:k]
    return [(vocab[i], round(float(p[i]), 3)) for i in idx if p[i] >= min_p]

def release():
    global _txt, _vis, _tok
    _txt = _vis = _tok = None

if __name__ == "__main__":
    import sys; print(json.dumps(score(sys.argv[1]), indent=1))
