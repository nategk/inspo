#!/bin/bash
# iCloud is the source of truth. Around each mirror:
#   1. pull Finder-side changes down (deletes, renames, new files)  -> icloud_sync.py pre
#   2. reconcile (files <-> items by embedded ID) and apply the live subfolder rule
#   3. mirror the Pi's media tree up to iCloud Documents/Inspo (rclone sync, .webp/.mp4 only, deletions included)
#   4. record what iCloud now holds                                  -> icloud_sync.py post
# Guards: never act on a failed or empty listing, never mirror an empty tree, stop if a run would delete more than 100 files.
exec 9>/tmp/inspo-push.lock; flock -n 9 || exit 0
LIBDIR="$HOME/inspo-media/Inspo"; PY=/home/nate/.venvs/inspo/bin/python; LOG="$HOME/inspo-data/reconcile.log"
$PY -I /home/nate/inspo/icloud_sync.py pre >> "$LOG" 2>&1 || { echo "$(date -Is) iCloud pre-sync stopped; not mirroring (see $LOG)"; exit 1; }
$PY -I -c "import sys;sys.path.insert(0,'/home/nate/inspo');import store;store.reconcile();store.balance()" >> "$LOG" 2>&1
n=$(find "$LIBDIR" -type f \( -name '*.webp' -o -name '*.mp4' \) 2>/dev/null | wc -l)
if [ "$n" -eq 0 ]; then echo "$(date -Is) refusing to mirror: no media found in $LIBDIR"; exit 1; fi
rclone sync "$LIBDIR" iCloud:Documents/Inspo --include '*.webp' --include '*.mp4' --max-delete 100 --transfers 4 --log-level NOTICE || { echo "$(date -Is) mirror failed; manifest not updated"; exit 1; }
$PY -I /home/nate/inspo/icloud_sync.py post >> "$LOG" 2>&1
