#!/usr/bin/env python3
"""TEMP: print the 14 groups blocked by unknown 2FA password."""
import json, sys
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
d = json.load(open("transfer_progress.json", encoding="utf-8"))
xs = [g for g in d["groups"] if g["owner_phone"] in {"919198168397", "919735397175"}]
print("TOTAL:", len(xs))
for i, g in enumerate(xs, 1):
    print(f"{i:2d}. owner {g['owner_phone']} | {g['title']} | chat {g['chat_id']} | {g.get('link') or '-'}")
