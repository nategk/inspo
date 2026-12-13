#!/home/nate/.venvs/inspo/bin/python
"""Check the saved Instagram login in the Pi's browser profile and export its cookies for gallery-dl
(chmod 600, outside the brain). Read-only: it only loads the home page."""
import os
from pathlib import Path
from playwright.sync_api import sync_playwright
os.environ.setdefault("XDG_RUNTIME_DIR", "/run/user/1000"); os.environ.setdefault("WAYLAND_DISPLAY", "wayland-0")
out = Path.home()/".config/inspo/instagram.cookies.txt"
with sync_playwright() as pw:
    ctx = pw.chromium.launch_persistent_context(str(Path.home()/".config/inspo/browser"), executable_path="/usr/bin/chromium",
          headless=False, args=["--ozone-platform=wayland"], viewport={"width": 1200, "height": 850})
    pg = ctx.new_page(); pg.goto("https://www.instagram.com/", wait_until="domcontentloaded", timeout=60000); pg.wait_for_timeout(4000)
    ck = [c for c in ctx.cookies() if "instagram.com" in c["domain"]]
    names = {c["name"] for c in ck}
    logged = "sessionid" in names and "ds_user_id" in names
    print("logged in:", logged, "| title:", pg.title()[:50])
    if logged:
        with open(out, "w") as f:
            f.write("# Netscape HTTP Cookie File\n")
            for c in ck:
                f.write("\t".join([c["domain"], "TRUE" if c["domain"].startswith(".") else "FALSE", c["path"],
                                   "TRUE" if c["secure"] else "FALSE", str(int(c.get("expires") or 0)), c["name"], c["value"]]) + "\n")
        os.chmod(out, 0o600); print("cookies saved:", len(ck))
    ctx.close()
