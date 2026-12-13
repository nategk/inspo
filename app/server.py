#!/home/nate/.venvs/inspo/bin/python
"""inspo moodboard: tiny stdlib HTTP server. Reads item records (~/inspo-data) and brain notes; serves media from ~/inspo-media/Inspo.
Listens on 127.0.0.1 only; exposed to the tailnet (not Funnel) via `tailscale serve`."""
import sys, json, os, re, html as _html, subprocess, threading, hashlib, hmac, yaml
from http.server import ThreadingHTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import urlparse, unquote, parse_qs, urlencode, urlunparse, quote
from PIL import Image
HOME=Path.home(); LIB=HOME/"inspo-media/Inspo"; THUMBS=Path("/tmp/inspo-thumbs")   # volatile cache of derived thumbnails (tmpfs); the library itself lives in iCloud and its Pi mirror; ITEMS=HOME/"brain/projects/inspo/items"
STATIC=Path(__file__).parent/"static"; TOKEN=(HOME/".config/inspo"/("ingest-token" if os.environ.get("INSPO_INGEST")=="1" else "share-token")).read_text().strip()
FILER=HOME/"inspo/filer.py"; PY=HOME/".venvs/inspo/bin/python"
sys.path.insert(0,str(HOME/"inspo"))
import moves, store
def cats():
    return sorted(json.loads((HOME/"inspo/taxonomy.json").read_text()))

def redact(path): return re.sub(r"/[A-Za-z0-9_-]{20,}(?=/)","/…",path)
PUBLIC=os.environ.get("INSPO_PUBLIC")=="1"; INGEST=os.environ.get("INSPO_INGEST")=="1"; PORT=int(os.environ.get("INSPO_PORT","8791")); PREFIX=os.environ.get("INSPO_PREFIX","")
TRACK=re.compile(r"^(utm_|fbclid|igsh|igshid|gclid|mc_|ref$|si$|s$|_nc_|share|xmt|slof)",re.I)
def clean(u):
    """Strip tracking params from outward links (public view); links into private Figma files are dropped."""
    if "figma.com" in u: return ""
    try:
        p=urlparse(u); q=[(k,v) for k,v in parse_qs(p.query,keep_blank_values=True).items() if not TRACK.match(k)]
        return urlunparse(p._replace(query=urlencode([(k,x) for k,v in q for x in v]),fragment=""))
    except Exception: return u

_AR={}
def aspect(rel):
    p=LIB/rel
    try:
        k=(rel,p.stat().st_mtime)
        if k not in _AR:
            with Image.open(p) as im: _AR[k]=round(im.width/im.height,4)
        return _AR[k]
    except Exception: return 1.33

BRAND=("wordmark.svg","logo.svg","favicon.svg","favicon-16.png","favicon-32.png","favicon.ico","apple-touch-icon.png","icon-192.png","icon-512.png","og-default.png","manifest.json","icons.js")
def version():
    """Changes whenever a brand asset changes, so browsers refetch icons and the wordmark on reload."""
    return hashlib.md5("".join(str((STATIC/f).stat().st_mtime_ns) for f in BRAND if (STATIC/f).exists()).encode()).hexdigest()[:8]

TIERS=(320,480,640,800,1280,1600)
_COLORS={}
def thumb(rel,w=640):
    """A lossy WebP thumbnail at one of a few widths (volatile cache in /tmp). Smaller tiers keep a phone grid light."""
    w=w if w in TIERS else 640
    src=LIB/rel; out=THUMBS/(hashlib.md5((rel+str(w)).encode()).hexdigest()+".webp")
    if not out.exists() or out.stat().st_mtime<src.stat().st_mtime:
        THUMBS.mkdir(parents=True,exist_ok=True)
        with Image.open(src) as im:
            im.thumbnail((w,w),Image.LANCZOS); im.convert("RGB").save(out.with_suffix(".tmp"),"WEBP",quality=80,method=4)
        out.with_suffix(".tmp").replace(out)
    return out
def avg_color(rel):
    """Average colour of an image as #rrggbb, from its small thumbnail; shown as the tile background while the image loads."""
    try:
        key=(rel,(LIB/rel).stat().st_mtime_ns)
        if key not in _COLORS:
            with Image.open(thumb(rel,320)) as im: _COLORS[key]="#%02x%02x%02x"%im.convert("RGB").resize((1,1),Image.BOX).getpixel((0,0))
        return _COLORS[key]
    except Exception: return None
def warm_thumbs():
    """Background, low priority: make the small thumbnails and colours for every item (newest first) so scrolling never waits on a first-time resize."""
    import time as _t
    while True:
        try:
            for r in sorted(store.all_records(),key=lambda r:(r.get("history") or [{"at":""}])[0].get("at",""),reverse=True):
                f=next((x for x in r["files"] if x["kind"]=="image"),None) or next((x for x in r["files"] if x["kind"]=="still"),None)
                if not f: continue
                rel=(r["folder"]+"/" if r["folder"] else "")+f["name"]
                for w in (320,480,800): thumb(rel,w)
                avg_color(rel); _t.sleep(0.05)
        except Exception: pass
        _t.sleep(120)

import threading
_LOCK = threading.Lock()
def load():
    """The app reads the library through the record store: reconcile() first (matches files to items by their embedded ID,
    so renames and moves are followed, and adopts media dropped in by hand), then one entry per item with files on disk."""
    with _LOCK:
        store.reconcile(); recs=store.all_records()
        for r in recs:
            if store.ensure_dims(r): store.rec_save(r)           # existing items get their dimensions saved the first time they are seen
    items=[]
    for r in recs:
        have=[f for f in r["files"] if (store.LIB/r["folder"]/f["name"]).exists()]
        if not have: continue
        rp=lambda f:(f"{r['folder']}/{f['name']}" if r["folder"] else f["name"])
        imgs=[rp(f) for f in have if f["kind"]=="image"]; stills=[rp(f) for f in have if f["kind"]=="still"]; vids=[rp(f) for f in have if f["kind"]=="video"]
        fm={}
        if r.get("brain_note"):
            bp=HOME/"brain"/r["brain_note"]
            if bp.exists():
                m=re.match(r"---\n(.*?)\n---",bp.read_text(),re.S)
                if m:
                    try: fm=yaml.safe_load(m.group(1)) or {}
                    except Exception: pass
        cat=r.get("category_path") or "_Inbox"; inbox=cat.startswith("_Inbox")
        shown=imgs or stills
        link=fm.get("link") or r.get("link") or r.get("source_url") or ""
        items.append({"id":r["id"],"title":r["name"],"added":((r.get("history") or [{}])[0].get("at") or (r.get("date_added","")+"T00:00:00")),"color":(avg_color(shown[0]) if shown else None),"ar":aspect(shown[0]) if shown else 1.33,"category":cat,
          "tags":sorted(set(str(t) for t in (r.get("tags") or fm.get("tags") or []))),"link":link,"source_url":r.get("source_url") or "",
          "project":fm.get("project") or [],"status":fm.get("status") or "","price":fm.get("price") or "","inbox":inbox,
          "suggested":(r.get("suggested_category") or "") if inbox else "","needs":"","images":shown,"vers":[(store.LIB/r["folder"]/f["name"]).stat().st_mtime_ns//1000000 for f in (([x for x in have if x["kind"]=="image"]) or [x for x in have if x["kind"]=="still"])],"videos":vids,"vvers":[(store.LIB/r["folder"]/f["name"]).stat().st_mtime_ns//1000000 for f in have if f["kind"]=="video"],"imgFiles":[f["name"] for f in have if f["kind"]=="image"],"dims":[[f.get("w"),f.get("h")] for f in (([x for x in have if x["kind"]=="image"]) or [x for x in have if x["kind"]=="still"])],"vidFiles":[f["name"] for f in have if f["kind"]=="video"],
          "summary":fm.get("summary") or (r.get("meta") or {}).get("caption") or "","hasVideo":bool(r.get("has_video")) and not vids and bool(r.get("video_url")),"auto":bool(r.get("auto_sorted")),"auto_at":r.get("auto_sorted_at") or "",
          "auto_from":r.get("auto_from") or "","confidence":r.get("confidence")})
    items.sort(key=lambda i:(i["added"],i["title"]),reverse=True)      # newest first
    if PUBLIC:
        keep=("id","title","category","tags","link","summary","price","images","vers","videos","vvers","ar","dims","added","color")
        items=[{**{k:i[k] for k in keep},"link":clean(i["link"]) if i["link"] else "","source_url":clean(i["source_url"]) if i["source_url"] and i["source_url"]!=i["link"] else ""} for i in items]
    return items

FAV=HOME/"inspo-data/favicons"
_FAVLOCK=threading.Lock()
def known_domains():
    out=set()
    for r in store.all_records():
        for u in (r.get("link"),r.get("source_url")):
            h=(urlparse(u or "").hostname or "").lower()
            if h: out.add(h.removeprefix("www."))
    return out
def get_favicon(domain):
    """Fetch a site's icon once (its own <link rel=icon>/apple-touch-icon, else /favicon.ico), store a 64px PNG; None if it has none.
    Only domains that actually appear on items are ever fetched, and only public addresses."""
    import socket, ipaddress, requests, io
    p=FAV/f"{domain}.png"; none=FAV/f"{domain}.none"
    if p.exists(): return p
    if none.exists() and none.stat().st_mtime>__import__("time").time()-7*86400: return None
    if domain not in known_domains(): return None
    with _FAVLOCK:
        if p.exists(): return p
        FAV.mkdir(parents=True,exist_ok=True)
        UA={"User-Agent":"Mozilla/5.0"}
        def public(h):
            try: return ipaddress.ip_address(socket.gethostbyname(h)).is_global
            except Exception: return False
        def to_png(b,ctype,url):
            if b[:5]==b"<?xml" or b[:4]==b"<svg" or "svg" in ctype or url.split("?")[0].endswith(".svg"):
                import cairosvg; b=cairosvg.svg2png(bytestring=b,output_width=128,output_height=128)
            im=Image.open(io.BytesIO(b)); im.load()
            if getattr(im,"n_frames",1)>1 and im.format=="ICO":                      # .ico: take the largest size inside
                best=max(im.ico.sizes()) if hasattr(im,"ico") else None
                if best: im.size=best; im=im.ico.getimage(best)
            im=im.convert("RGBA"); im.thumbnail((64,64)); out=io.BytesIO(); im.save(out,"PNG"); return out.getvalue()
        for host in (domain,"www."+domain):
            if not public(host): continue
            base=f"https://{host}/"; cands=[]
            try:
                html=requests.get(base,headers=UA,timeout=8).text[:400000]
                for tag in re.findall(r"<link[^>]+>",html,re.I):
                    if not re.search(r'rel=["\'][^"\']*icon',tag,re.I): continue
                    m=re.search(r'href=["\']([^"\']+)',tag,re.I)
                    if not m: continue
                    sz=re.search(r'sizes=["\'](\d+)x',tag,re.I); w=int(sz.group(1)) if sz else (180 if "apple-touch" in tag.lower() else 32)
                    cands.append((w,__import__("urllib.parse",fromlist=["urljoin"]).urljoin(base,_html.unescape(m.group(1)))))
            except Exception: pass
            cands=[u for _,u in sorted(cands,key=lambda x:-min(x[0],256))][:4]+[base+"favicon.ico"]
            for u in cands:
                try:
                    r=requests.get(u,headers=UA,timeout=8)
                    if r.ok and len(r.content)>80:
                        p.write_bytes(to_png(r.content,r.headers.get("content-type",""),u)); return p
                except Exception: continue
        none.write_text("no icon found"); return None

_T={}
def activity():
    """What the Pi is working on right now: filings, the Instagram import, the classifier queue, iCloud syncing and the iCloud watcher."""
    import time as _t
    jobs=[]
    ps=subprocess.run(["ps","-eo","etimes,args"],capture_output=True,text=True).stdout.splitlines()
    ig=any("ig_ingest.py" in l for l in ps)
    for l in ps:
        parts=l.strip().split(None,1)
        if len(parts)<2: continue
        age,cmd=parts
        if "grep" in cmd: continue
        if "filer.py" in cmd and (" url " in cmd or " file " in cmd or " note " in cmd):
            if ig and "--meta-json" in cmd: continue                          # that one is part of the import, shown below
            m=re.search(r"filer\.py\s+(url|file|note)\s+(\S+)",cmd); what=m.group(2) if m else ""
            label=(urlparse(what).hostname or "").removeprefix("www.") if what.startswith("http") else os.path.basename(what)[:40]
            jobs.append({"kind":"filing","label":"Filing "+(label or "item"),"detail":f"{age}s"})
        elif "video_attach.py" in cmd: jobs.append({"kind":"video","label":"Adding a video","detail":f"{age}s"})
        elif "share_worker.py" in cmd: jobs.append({"kind":"share","label":"Filing shared links","detail":f"{age}s"})
    if ig:
        prog=""
        try:
            for ln in reversed((HOME/"inspo-data/ig-run.log").read_text().splitlines()[-40:]):
                m=re.match(r"\[([^\]]+?) (\d+)/(\d+)\]",ln)
                if m: prog=f"{m.group(1)} {m.group(2)} of {m.group(3)}"; break
        except Exception: pass
        jobs.append({"kind":"import","label":"Instagram import","detail":prog})
    try:
        q=len(list((HOME/"inspo-media/classify-queue").glob("*.req.json")))
        if q: jobs.append({"kind":"classify","label":"Sorting images","detail":f"{q} waiting"})
    except Exception: pass
    # the visual sorter runs for ever: it counts as working while it has just logged an item, and "left" is what it has not looked at yet
    try:
        ts=subprocess.run(["journalctl","-u","inspo-visual","-n","1","-o","short-unix","--no-pager"],capture_output=True,text=True,timeout=5).stdout.strip()
        m=re.match(r"(\d+)\.\d+",ts)
        if m and _t.time()-int(m.group(1))<45:
            if _T.get("v",0)<_t.time()-15:
                _T["v"]=_t.time(); _T["left"]=sum(1 for r in store.all_records() if not r.get("visual"))
            jobs.append({"kind":"visual","label":"Sorting with the image model","detail":(f"{_T['left']} left" if _T.get("left") else "finishing")})
    except Exception: pass
    if any(("icloud_sync.py" in l or "rclone sync" in l or "bin/push.sh" in l) for l in ps): jobs.append({"kind":"sync","label":"Syncing with iCloud","detail":""})
    try:
        st=json.loads((HOME/"inspo-data/watch-status.json").read_text())
        if st.get("state") not in (None,"idle") and _t.time()-st.get("at",0)<900: jobs.append({"kind":"watch","label":st.get("label","iCloud watcher"),"detail":st.get("detail","")})
    except Exception: pass
    return {"count":len(jobs),"jobs":jobs}

# -- ingest mode throttling: lock out a source after repeated bad tokens, and cap accepted requests overall
_FAIL={}; _OK=[]; _TL=threading.Lock()
FAILS=int(os.environ.get("INSPO_INGEST_FAILS","8")); LOCK_S=int(os.environ.get("INSPO_INGEST_LOCK","900")); PER_MIN=int(os.environ.get("INSPO_INGEST_PER_MIN","20"))
def _src(h):
    return (h.headers.get("X-Forwarded-For","").split(",")[0].strip() or h.client_address[0])
def ingest_gate(h,ok):
    """Returns an HTTP status to refuse with, or None to let the request through. `ok` says whether the token was right."""
    now=__import__("time").time(); k=_src(h)
    with _TL:
        f=_FAIL.get(k,[])
        f=[t for t in f if now-t<LOCK_S]
        if len(f)>=FAILS: _FAIL[k]=f; return 429
        if not ok:
            f.append(now); _FAIL[k]=f; return 401
        _OK[:]=[t for t in _OK if now-t<60]
        if len(_OK)>=PER_MIN: return 429
        _OK.append(now); return None

class H(BaseHTTPRequestHandler):
    def log_message(self,*a): pass
    def log_request(self,code="-",size="-"):
        """Share attempts leave a line (time, result, content type, size, who) so a failing Shortcut can be diagnosed; no content is logged."""
        if self.command=="POST" and self.path.startswith("/api/"):
            try:
                with open(HOME/"inspo-data/requests.log","a") as f:
                    f.write(f"{__import__('datetime').datetime.now().isoformat(timespec='seconds')} {redact(self.path)} -> {code} | {self.headers.get('Content-Type','-')} | {self.headers.get('Content-Length','-')}B | {(self.headers.get('Tailscale-User-Login') or 'no-tailnet-identity')}\n")
            except Exception: pass
    def send(self,code,body,ct="application/json",extra=None):
        b=body if isinstance(body,bytes) else body.encode()
        self.send_response(code); self.send_header("Content-Type",ct); self.send_header("Content-Length",str(len(b)))
        for k,v in (extra or {}).items(): self.send_header(k,v)
        self.end_headers(); self.wfile.write(b)
    def file(self,p,ct,cache=True):
        self.send(200,p.read_bytes(),ct,{"Cache-Control":"max-age=3600"} if cache else {"Cache-Control":"no-cache"})
    def do_GET(self):
        if INGEST: return self.send(404,"{}")
        u=urlparse(self.path); path=unquote(u.path)
        if path.startswith("/fav/"):
            d=path[5:].removesuffix(".png").lower()
            if not re.fullmatch(r"[a-z0-9.-]+",d): return self.send(404,"{}")
            fp=get_favicon(d)
            if not fp: return self.send(404,"{}")
            return self.send(200,fp.read_bytes(),"image/png",{"Cache-Control":"max-age=86400"})
        if path=="/api/ingest-config":
            if PUBLIC or not self.headers.get("Tailscale-User-Login"): return self.send(403,'{"error":"tailnet only"}')
            return self.send(200,json.dumps({"url":"https://raspberrypi.olm-atria.ts.net/inspo-in/"+(HOME/".config/inspo/ingest-token").read_text().strip()+"/api/share","token":(HOME/".config/inspo/ingest-token").read_text().strip()}),extra={"Cache-Control":"no-store"})
        if path=="/api/activity":
            if PUBLIC: return self.send(404,"{}")
            return self.send(200,json.dumps(activity()),extra={"Cache-Control":"no-store"})
        if path=="/api/config": return self.send(200,json.dumps({"public":PUBLIC}))
        if PUBLIC and path.startswith("/api/") and path!="/api/items": return self.send(404,"{}")
        if path=="/api/categories": return self.send(200,json.dumps(cats()))
        if path=="/api/moves":
            lg=store.LOG; rows=[json.loads(l) for l in lg.read_text().splitlines()[-200:]] if lg.exists() else []
            return self.send(200,json.dumps(rows[::-1]))
        if path=="/api/items": return self.send(200,json.dumps(load()))
        if path.startswith("/thumb/"):
            rel=path[7:]
            if not rel.endswith(".webp"): return self.send(404,"{}")
            try:
                q=parse_qs(u.query); wq=q.get("w",["640"])[0]; w=int(wq) if wq.isdigit() else 640
                return self.send(200,thumb(rel,w).read_bytes(),"image/webp",{"Cache-Control":"public, max-age=31536000, immutable" if "v" in q else "max-age=3600"})
            except Exception: return self.send(404,"{}")
        if path.startswith("/media/"):
            p=(LIB/path[7:]).resolve()
            if LIB in p.parents and p.is_file() and p.suffix in (".webp",".mp4"):
                ct={"webp":"image/webp","mp4":"video/mp4"}.get(p.suffix[1:],"application/octet-stream")
                cc="public, max-age=31536000, immutable" if "v" in parse_qs(u.query) else "max-age=3600"
                size=p.stat().st_size; rg=self.headers.get("Range","")
                m=re.fullmatch(r"bytes=(\d*)-(\d*)",rg.strip()) if rg else None
                if m and (m.group(1) or m.group(2)):                        # iOS Safari will not play video without byte-range support
                    a0=int(m.group(1)) if m.group(1) else max(0,size-int(m.group(2))); b0=int(m.group(2)) if (m.group(1) and m.group(2)) else size-1
                    b0=min(b0,size-1)
                    if a0>b0 or a0>=size: return self.send(416,"",ct,{"Content-Range":f"bytes */{size}"})
                    with open(p,"rb") as fh: fh.seek(a0); chunk=fh.read(b0-a0+1)
                    return self.send(206,chunk,ct,{"Content-Range":f"bytes {a0}-{b0}/{size}","Accept-Ranges":"bytes","Cache-Control":cc})
                return self.send(200,p.read_bytes(),ct,{"Cache-Control":cc,"Accept-Ranges":"bytes"})
            return self.send(404,"{}")
        if path in("/","/index.html"):
            page=(STATIC/"index.html").read_text(); qs=parse_qs(u.query); og=""
            if qs.get("item"):
                it=next((i for i in load() if i["id"]==qs["item"][0]),None)
                if it:
                    host=self.headers.get("Host","localhost"); base=f"https://{host}{PREFIX}"
                    img=f'<meta property="og:image" content="{base}/thumb/{quote(it["images"][0])}">' if it["images"] else ""
                    og=f'<meta property="og:title" content="{_html.escape(it["title"])} · inspo"><meta property="og:description" content="{_html.escape(it["category"]+": "+", ".join(it["tags"][:6]))}">{img}'
            if not og or "og:image" not in og:
                host=self.headers.get("Host","localhost"); b=f"https://{host}{PREFIX}"
                og=og or f'<meta property="og:title" content="inspo">'
                og+=f'<meta property="og:image" content="{b}/og-default.png?v={version()}">'
            return self.send(200,page.replace("<!--OG-->",og).replace("{{V}}",version()),"text/html; charset=utf-8",{"Cache-Control":"no-cache"})
        f=(STATIC/path.lstrip("/")).resolve() if path.count("/")==1 else None
        if f and STATIC in f.parents and f.is_file() and f.suffix in (".svg",".png",".ico",".json",".js",".woff2",".txt"):
            ct={".svg":"image/svg+xml",".png":"image/png",".ico":"image/x-icon",".json":"application/manifest+json",".js":"text/javascript",".woff2":"font/woff2",".txt":"text/plain"}[f.suffix]
            if f.suffix in (".json",): return self.send(200,f.read_text().replace("{{V}}",version()),ct,{"Cache-Control":"no-cache"})
            return self.file(f,ct,cache=(f.suffix==".woff2"))
        self.send(404,"{}")
    def do_POST(self):
        if INGEST:
            ip=urlparse(self.path).path; m=re.fullmatch(r"/([A-Za-z0-9_-]{20,})/api/share",ip)
            if not m and ip!="/api/share": return self.send(404,"{}")
            auth=m.group(1) if m else self.headers.get("Authorization","").removeprefix("Bearer ")
            self.path="/api/share"                                     # the rest of the handler sees the plain path; the secret is never logged
            bad=ingest_gate(self,hmac.compare_digest(auth,TOKEN))
            if bad:
                if bad==401: __import__("time").sleep(1)                  # slow down guessing
                return self.send(bad,'{"error":"refused"}',extra={"Retry-After":"60"} if bad==429 else None)
            self._authed=True                                          # the gate has verified the secret (path or header)
        if self.path.startswith("/api/") and not PUBLIC:      # logged on arrival too, so an upload that stalls is still visible
            try:
                with open(HOME/"inspo-data/requests.log","a") as f:
                    f.write(f"{__import__('datetime').datetime.now().isoformat(timespec='seconds')} {redact(self.path)} ARRIVED | {self.headers.get('Content-Type','-')} | {self.headers.get('Content-Length','-')}B | te={self.headers.get('Transfer-Encoding','-')} | {(self.headers.get('Tailscale-User-Login') or 'no-tailnet-identity')}\n")
            except Exception: pass
        if PUBLIC: return self.send(404,"{}")
        pp=urlparse(self.path).path
        if pp in("/api/undo","/api/edit"):
            # UI writes: only via tailscale serve (which stamps the signed-in tailnet user); loopback-only otherwise
            if not self.headers.get("Tailscale-User-Login"): return self.send(403,'{"error":"tailnet only"}')
            d=json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")
            try:
                new=moves.undo(d["id"]) if pp=="/api/undo" else moves.edit(d["id"],category=d.get("category"),tags=d.get("tags"),name=d.get("name"),by=self.headers["Tailscale-User-Login"].split("@")[0])
                return self.send(200,json.dumps({"id":new}))
            except Exception as e: return self.send(400,json.dumps({"error":str(e)}))
        if pp=="/api/delete-file":
            if not self.headers.get("Tailscale-User-Login"): return self.send(403,'{"error":"tailnet only"}')
            try:
                d=json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")
                r=store.delete_file(d["id"],d["file"],by=self.headers["Tailscale-User-Login"].split("@")[0])
                return self.send(200,json.dumps({"deleted":True,"item_removed":r is None}))
            except Exception as e: return self.send(400,json.dumps({"error":str(e)}))
        if pp=="/api/cover":
            if not self.headers.get("Tailscale-User-Login"): return self.send(403,'{"error":"tailnet only"}')
            try:
                d=json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")
                store.set_cover(d["id"],d["file"],by=self.headers["Tailscale-User-Login"].split("@")[0]); return self.send(200,'{"ok":true}')
            except Exception as e: return self.send(400,json.dumps({"error":str(e)}))
        if pp=="/api/video":
            if not self.headers.get("Tailscale-User-Login"): return self.send(403,'{"error":"tailnet only"}')
            try: rid=json.loads(self.rfile.read(int(self.headers.get("Content-Length",0))) or b"{}")["id"]
            except Exception: return self.send(400,'{"error":"id"}')
            if not store.rec_load(rid): return self.send(404,'{"error":"unknown item"}')
            subprocess.Popen([str(PY),"-I",str(HOME/"inspo/video_attach.py"),rid],stdout=open(HOME/"inspo-media/share.log","a"),stderr=subprocess.STDOUT)
            return self.send(202,'{"queued":true}')
        if pp!="/api/share": return self.send(404,"{}")
        auth=self.headers.get("Authorization","").removeprefix("Bearer ")
        # your own devices on the tailnet are trusted (tailscale serve stamps the identity); the token still works for anything else
        if not (getattr(self,"_authed",False) or hmac.compare_digest(auth,TOKEN) or (self.headers.get("Tailscale-User-Login") and not INGEST)): return self.send(401,'{"error":"not signed in to the tailnet"}')
        n=int(self.headers.get("Content-Length",0))
        if n<=0: return self.send(400,'{"error":"empty request"}')
        if n>60_000_000: return self.send(413,'{"error":"too large"}')
        data=self.rfile.read(n); ct=(self.headers.get("Content-Type") or "").split(";")[0].strip().lower(); head=data[:32]
        log=open(HOME/"inspo-media/share.log","a")
        inbox=HOME/"inspo-media/inbox"; inbox.mkdir(parents=True,exist_ok=True); stamp=int(__import__("time").time()*1000)
        def queue_file(fp): subprocess.Popen(["sh","-c",'"$0" -I "$1" file "$2"; rm -f "$2"',str(PY),str(FILER),str(fp)],stdout=log,stderr=subprocess.STDOUT)   # the upload is deleted once filed
        # -- what is it? the bytes decide, not the Content-Type a Shortcut happened to send
        img={b"\x89PNG":".png",b"\xff\xd8\xff":".jpg",b"GIF8":".gif",b"II*\x00":".tif",b"MM\x00*":".tif",b"BM":".bmp"}
        ext=next((v for k,v in img.items() if head.startswith(k)),None)
        if not ext and head[:4]==b"RIFF" and head[8:12]==b"WEBP": ext=".webp"
        if not ext and head[4:8]==b"ftyp":
            brand=head[8:12]
            if brand in (b"heic",b"heix",b"mif1",b"heim",b"heis",b"hevc",b"hevx",b"msf1"): ext=".heic"
            elif brand in (b"avif",b"avis"): ext=".avif"
            else: ext=".mov" if brand==b"qt  " else ".mp4"                   # a shared video: its cover becomes the item, the original stays on the Pi
        if not ext and ct.startswith("video/"): ext=".mp4"
        if ext:                                                              # screenshot or photo: the image itself
            fp=inbox/f"share-{stamp}{ext}"; fp.write_bytes(data); queue_file(fp)
            return self.send(202,'{"queued":true,"kind":"image"}')
        if head.startswith(b"%PDF"):                                         # PDF: its first page becomes the picture
            pdf=inbox/f"share-{stamp}.pdf"; pdf.write_bytes(data)
            r=subprocess.run(["pdftoppm","-png","-r","150","-f","1","-l","1",str(pdf),str(inbox/f"share-{stamp}-p")],capture_output=True)
            pngs=sorted(inbox.glob(f"share-{stamp}-p*.png")); pdf.unlink(missing_ok=True)
            if not pngs: return self.send(422,'{"error":"could not read that PDF"}')
            queue_file(pngs[0]); return self.send(202,'{"queued":true,"kind":"pdf-page"}')
        # -- otherwise links: a JSON body, plain text, rich text, a .url/.webloc, anything with links in it
        texts=[]
        try:
            def walk(v):
                if isinstance(v,str): texts.append(v)
                elif isinstance(v,dict): [walk(x) for x in v.values()]
                elif isinstance(v,list): [walk(x) for x in v]
            walk(json.loads(data.decode("utf-8","ignore")))
        except Exception: texts.append(data.decode("utf-8","ignore"))
        import ipaddress
        urls=[]
        for t in texts:
            for u in re.findall(r"https?://[^\s<>\"'\\]+",t):
                u=u.rstrip(".,;:!?)]}")
                h=(urlparse(u).hostname or "")
                try: private=ipaddress.ip_address(h).is_private
                except ValueError: private=h in("localhost",) or h.endswith(".local")
                if h and not private and u not in urls: urls.append(u)
        if not urls: return self.send(400,'{"error":"no link or image found"}')
        urls=urls[:8]
        subprocess.Popen([str(PY),"-I",str(HOME/"inspo/share_worker.py"),*urls],stdout=log,stderr=subprocess.STDOUT)
        return self.send(202,json.dumps({"queued":True,"kind":"links","count":len(urls)}))
if not (PUBLIC or INGEST): threading.Thread(target=warm_thumbs,daemon=True).start()
ThreadingHTTPServer(("127.0.0.1",PORT),H).serve_forever()
