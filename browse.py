#!/home/nate/.venvs/inspo/bin/python
"""Fallback fetcher: render a page in the Pi's own Chromium (its own saved profile, no Claude involved) and pull the main image
plus og / JSON-LD metadata. Used by filer.py when a plain fetch or gallery-dl gives no usable image.
It drives an ordinary browser on the Pi's desktop. It does not spoof, hide automation or solve challenges: if a site still
shows a human-verification page, it reports `blocked` so one click on the Pi's screen can clear it (the profile keeps the result)."""
import json, os, re, hashlib, html as H
from pathlib import Path
from urllib.parse import urljoin, urlparse

PROFILE = Path.home()/".config/inspo/browser"
CHALLENGE = ("just a moment", "attention required", "verify you are human", "access denied")
VERSIONS = ["original", "normalized", "larger", "large"]          # Artsy-style CDN size names, best first

def _env():
    sock = Path("/run/user/1000/wayland-0")
    if sock.exists():
        os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/1000"); os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")
        return False                                                # headed on the Pi's desktop
    return True                                                     # no desktop session: headless

def _ld(html):
    out = []
    for x in re.findall(r'<script type="application/ld\+json">(.*?)</script>', html, re.S):
        try: j = json.loads(x)
        except Exception: continue
        out += j.get("@graph", [j]) if isinstance(j, dict) else j
    return [n for n in out if isinstance(n, dict)]

def _flat(v):
    if isinstance(v, dict): return v.get("name") or v.get("@id") or ""
    if isinstance(v, list): return ", ".join(_flat(i) for i in v if i)
    return v or ""

def _meta(html, url):
    og = {m[0]: H.unescape(m[1]) for m in re.findall(r'<meta[^>]+property="(og:[a-z:_]+)"[^>]+content="([^"]*)"', html)}
    nodes = _ld(html); art = next((n for n in nodes if n.get("@type") in ("VisualArtwork", "Product", "CreativeWork", "Painting", "Photograph")), {})
    offers = art.get("offers") or {}
    if isinstance(offers, list): offers = offers[0] if offers else {}
    def qv(v):
        if isinstance(v, dict) and v.get("value") is not None: return str(v["value"]).rstrip("0").rstrip(".") if "." in str(v["value"]) else str(v["value"])
        return str(_flat(v))
    unit = {"CMT": "cm", "INH": "in", "MTR": "m"}.get(((art.get("height") or {}) if isinstance(art.get("height"), dict) else {}).get("unitCode"), "")
    dims = " × ".join(qv(art.get(k)) for k in ("height", "width", "depth") if art.get(k))
    dims = f"{dims} {unit}".strip() if dims else ""
    m = {"title": _flat(art.get("name")) or og.get("og:title", ""), "artist": _flat(art.get("creator")) or _flat(art.get("brand")),
         "year": str(art.get("dateCreated") or ""), "medium": _flat(art.get("artMedium")) or _flat(art.get("material")),
         "dimensions": str(art.get("size") or dims), "gallery": _flat(offers.get("seller")) or _flat(art.get("provider")),
         "price": (f'{offers.get("priceCurrency","")} {offers.get("price","")}'.strip() if offers.get("price") else ""),
         "availability": str(offers.get("availability","")).rsplit("/", 1)[-1], "description": og.get("og:description") or _flat(art.get("description"))}
    imgs = []
    for u in [og.get("og:image")] + [(_flat(art.get("image")) if art.get("image") else "")]:
        if u: imgs.append(urljoin(url, u))
    return {k: v for k, v in m.items() if v}, imgs

def _sources(u):
    """Candidate source URLs behind a resizing proxy (…?src=<encoded original>…) and the plain URL itself."""
    from urllib.parse import parse_qs, unquote
    q = parse_qs(urlparse(u).query); out = []
    if q.get("src"): out.append(unquote(q["src"][0]))
    out.append(u); return out

def _best_image(ctx, cands, referer):
    """Among every candidate and the size names the CDN may serve (original, normalized, larger, large, main), keep the largest picture."""
    import io
    from PIL import Image
    seen, best = set(), (0, None, None)
    for c in cands:
        for src in _sources(c):
            m = re.match(r"(.*/)(small|medium|large|larger|normalized|square|tall|four_thirds|original|main|medium_rectangle)(\.[a-z]+)$", urlparse(src)._replace(query="").geturl())
            urls = [f"{m.group(1)}{v}{m.group(3)}" for v in VERSIONS + ["main"]] + [src] if m else [src]
            for u in urls:
                if u in seen: continue
                seen.add(u)
                try:
                    r = ctx.request.get(u, headers={"Referer": referer}, timeout=60000)
                    if not r.ok: continue
                    body = r.body()
                    if len(body) < 20000: continue
                    w, h = Image.open(io.BytesIO(body)).size
                    if w * h > best[0]: best = (w * h, u, body)
                except Exception: pass
    return best

def render(url, out: Path, wait=45):
    from playwright.sync_api import sync_playwright
    out.mkdir(parents=True, exist_ok=True); PROFILE.mkdir(parents=True, exist_ok=True, mode=0o700)
    headless = _env(); res = {"blocked": False, "meta": {}, "images": [], "text": ""}
    with sync_playwright() as pw:
        cdp = os.environ.get("INSPO_CDP")      # attach to a visible Chromium that a person opened on the Pi's desktop (debug port on 127.0.0.1 only)
        if cdp: ctx = pw.chromium.connect_over_cdp(cdp).contexts[0]
        else:
            ctx = pw.chromium.launch_persistent_context(str(PROFILE), executable_path="/usr/bin/chromium", headless=headless,
                  args=(["--ozone-platform=wayland"] if not headless else []), viewport={"width": 1300, "height": 900})
        try:
            pg = None
            pg = ctx.new_page(); pg.goto(url, wait_until="domcontentloaded", timeout=60000)
            for _ in range(int(wait / 2.5)):
                if not any(c in pg.title().lower() for c in CHALLENGE): break
                pg.wait_for_timeout(2500)
            if any(c in pg.title().lower() for c in CHALLENGE): res["blocked"] = True; return res
            pg.wait_for_timeout(2500); html = pg.content()
            meta, cands = _meta(html, pg.url); res["meta"] = meta
            res["text"] = " | ".join([pg.title()] + [v for k, v in meta.items() if k in ("title", "artist", "medium", "description")])[:1500]
            # the page's own largest picture, if metadata gave none
            dom = pg.evaluate("""()=>[...document.images].map(i=>({s:i.currentSrc||i.src,w:i.naturalWidth,h:i.naturalHeight})).filter(i=>i.w>=500&&i.h>=300&&!/\\.svg/.test(i.s)).sort((a,b)=>b.w*b.h-a.w*a.h).slice(0,3)""")
            cands += [d["s"] for d in dom]
            px, u, body = _best_image(ctx, cands, url)
            if body:
                ext = Path(urlparse(u).path).suffix.lower() or ".jpg"; pth = out/(hashlib.md5(u.encode()).hexdigest()[:10] + ext)
                pth.write_bytes(body); res["images"] = [pth]; res["image_url"] = u          # one image only: the page's main picture, largest size served
            # gallery / price straight from the rendered page (not in the page's structured data)
            extra = pg.evaluate("""()=>{const t=document.body.innerText;
              const a=[...document.querySelectorAll('a')].filter(a=>/^\\/(partner|gallery|institution)\\//.test(a.getAttribute('href')||'')).map(a=>a.innerText.trim()).filter(x=>x&&!x.includes('\\n'));
              const pr=(t.match(/(?:\\$|€|£)\\s?[\\d,]+|Contact for price|Price on request|Not for sale/)||[])[0]||'';
              return {gallery:a[0]||'',price:pr}}""")
            for k, v in extra.items():
                if v and not res["meta"].get(k): res["meta"][k] = v
            m = re.search(r"\b(For Sale|Sold|On Hold|Not for sale)\b", pg.title(), re.I)
            if m and not res["meta"].get("availability"): res["meta"]["availability"] = m.group(1)
        finally:
            if cdp:
                try: pg.close()
                except Exception: pass
            else: ctx.close()
    return res

if __name__ == "__main__":
    import sys, tempfile
    r = render(sys.argv[1], Path(tempfile.mkdtemp())); r["images"] = [str(p) for p in r["images"]]; print(json.dumps(r, indent=1, default=str)[:2000])
