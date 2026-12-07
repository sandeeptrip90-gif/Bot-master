#!/usr/bin/env python3
"""TEMP: detailed failure list from transfer_progress.json."""
import json, sys, collections
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
d = json.load(open("transfer_progress.json", encoding="utf-8"))
groups = collections.defaultdict(list)
for g in d["groups"]:
    r = g.get("result", "")
    key = r.split(":", 1)[0] if r else "(empty)"
    groups[key].append((g["owner_phone"], g["chat_id"], g.get("title", ""), r[:150], g.get("steps", {})))
for key, items in sorted(groups.items(), key=lambda x: -len(x[1])):
    print(f"\n=== {key} ({len(items)}) ===")
    for ph, cid, title, r, steps in items:
        print(f"  {ph} | {cid} | {title[:40]} | steps={steps} | {r}")
