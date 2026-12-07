import json, sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
d = json.load(open("scan_group_access.json", encoding="utf-8"))
groups = {}
for a in d["accounts"]:
    if not a.get("ok"):
        continue
    for role, key in (("owner", "owned_groups"), ("admin", "admin_groups")):
        for g in a.get(key) or []:
            cid = str(g.get("chat_id"))
            row = groups.setdefault(cid, {"title": g.get("title"), "participants": 0, "chat_id": g.get("chat_id"), "accounts": []})
            row["participants"] = max(row["participants"], int(g.get("participants") or 0))
            row["accounts"].append((a.get("phone"), a.get("name"), role))
groups = sorted(groups.values(), key=lambda x: -x["participants"])
print("highest member group:", json.dumps(groups[0], ensure_ascii=False))
owned = sorted([a for a in d["accounts"] if a.get("ok") and a.get("owned_members_total", 0)], key=lambda x: -x["owned_members_total"])
print("owner account most owned members:", json.dumps(owned[0], ensure_ascii=False)[:600])
acc = sorted([a for a in d["accounts"] if a.get("ok")], key=lambda x: -(x.get("owned_members_total", 0) + x.get("admin_members_total", 0)))
print("account most total members:", json.dumps(acc[0], ensure_ascii=False)[:600])
