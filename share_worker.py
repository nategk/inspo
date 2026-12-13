#!/home/nate/.venvs/inspo/bin/python
"""Process shared links one after another (paced), each through the normal filer. usage: share_worker.py <url> [<url> ...]"""
import subprocess, sys, time
from pathlib import Path
FILER = Path(__file__).with_name("filer.py"); PY = "/home/nate/.venvs/inspo/bin/python"
for i, u in enumerate(sys.argv[1:]):
    if i: time.sleep(6)
    print(f"--- {u}", flush=True)
    subprocess.run([PY, "-I", str(FILER), "url", u], timeout=2400)
