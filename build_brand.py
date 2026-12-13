#!/home/nate/.venvs/inspo/bin/python
"""Rebuild the app's brand assets from the two Figma exports in app/static (wordmark-original.svg, logo-original.svg).
Removes only the Figma frame/section backgrounds; paths and fills are untouched."""
import re, io, cairosvg
from PIL import Image
S = "/home/nate/inspo/app/static/"
def clean(n):
    s = open(S+f"{n}-original.svg").read()
    s = re.sub(r'<rect [^>]*fill="#F5F5F5"/>\n?', '', s)
    s = re.sub(r'<g id="Branding">\n(?:<path [^>]*/?>\n){2}', '<g id="Branding">\n', s)        # section background + outline exported with the frame
    open(S+f"{n}.svg", "w").write(s); return s
wm, lg = clean("wordmark"), clean("logo")
body = re.search(r'<g id="Icon">(.*?)</g>', lg, re.S).group(1)
vb = 'viewBox="77 77 358 358" fill="none"'
fav = f'<svg xmlns="http://www.w3.org/2000/svg" {vb}><style>:root{{color:#000}}@media (prefers-color-scheme:dark){{:root{{color:#fff}}}}</style>' + body.replace('stroke="black"','stroke="currentColor"').replace('fill="black"','fill="currentColor"') + '</svg>\n'
open(S+"favicon.svg","w").write(fav)
solid = lambda c: f'<svg xmlns="http://www.w3.org/2000/svg" {vb}>' + body.replace('stroke="black"',f'stroke="{c}"').replace('fill="black"',f'fill="{c}"') + '</svg>'
blk, wht = solid("black").encode(), solid("white").encode()
open(S+"mark-black.svg","wb").write(blk); open(S+"mark-white.svg","wb").write(wht)
for n, px in (("favicon-16.png",16),("favicon-32.png",32),("icon-192.png",192),("icon-512.png",512)):
    cairosvg.svg2png(bytestring=blk, write_to=S+n, output_width=px, output_height=px)
m = Image.open(io.BytesIO(cairosvg.svg2png(bytestring=wht, output_width=120, output_height=120)))
a = Image.new("RGBA",(180,180),(0,0,0,0)); a.paste(m,(30,30),m); a.save(S+"apple-touch-icon.png")
Image.open(S+"favicon-32.png").save(S+"favicon.ico", sizes=[(16,16),(32,32)])
w = Image.open(io.BytesIO(cairosvg.svg2png(bytestring=wm.encode(), output_width=760))).convert("RGBA")
img = Image.new("RGB",(1200,630),"white"); img.paste(w,((1200-w.width)//2,(630-w.height)//2),w); img.save(S+"og-default.png")
print("brand assets rebuilt")
