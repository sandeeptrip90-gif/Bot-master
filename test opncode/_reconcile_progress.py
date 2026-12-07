#!/usr/bin/env python3
"""TEMP: reconcile verified transfer into progress file."""
import json, sys
from datetime import datetime, timezone
p = "transfer_progress.json"
d = json.load(open(p, encoding="utf-8"))
changed = 0
for g in d["groups"]:
    if str(g["chat_id"]) == "-4528681640":
        g["status"] = "ok"
        g["step"] = "done (verified live)"
        g["result"] = "ownership transferred; verified owner creator=False, target creator=True"
        g["updated"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        changed += 1
d["ok"] = sum(1 for g in d["groups"] if g.get("status") == "ok")
d["failed"] = sum(1 for g in d["groups"] if g.get("status") == "failed")
d["finished"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
d["mode"] = "final"
json.dump(d, open(p, "w", encoding="utf-8"), ensure_ascii=False, indent=2)
print("marked ok:", changed, "| ok:", d["ok"], "failed:", d["failed"], "total:", d["total"])
