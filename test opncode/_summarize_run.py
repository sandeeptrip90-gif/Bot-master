#!/usr/bin/env python3
"""TEMP: summarize the last transfer run's failures."""
import json, sys, collections
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
d = json.load(open("transfer_progress.json", encoding="utf-8"))
print("mode", d.get("mode"), "total", d.get("total"), "ok", d.get("ok"),
      "failed", d.get("failed"), "finished", d.get("finished"))
by_err = collections.Counter()
by_phone = collections.Counter()
for g in d["groups"]:
    r = g.get("result", "")
    key = r.split(":", 1)[0] if r else "(empty)"
    by_err[key] += 1
    if g.get("status") != "ok":
        by_phone[g.get("owner_phone")] += 1
print("\nERROR TYPES:")
for k, v in by_err.most_common():
    print(f"  {v:3d}  {k}")
print("\nSAMPLE FULL ERRORS:")
seen = set()
for g in d["groups"]:
    r = g.get("result", "")
    k = r.split(":", 1)[0]
    if r and k not in seen:
        seen.add(k)
        print(f"  {g['chat_id']}: {r[:220]}")
print("\nFAILED BY OWNER:")
for k, v in by_phone.most_common():
    print(f"  {v:3d}  {k}")
