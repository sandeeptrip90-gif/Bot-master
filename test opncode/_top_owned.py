import json, sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
d = json.load(open("scan_group_access_ranked.json", encoding="utf-8"))
owners = [a for a in d["accounts"] if a["owned_groups_count"] > 0]
owners.sort(key=lambda x: (-x["owned_members_total"], -x["owned_groups_count"]))
print("top owned accounts:")
for x in owners[:10]:
    print(x["rank"], x["phone"], x["name"], "owned_members", x["owned_members_total"], "owned_groups", x["owned_groups_count"])
print()
print("total accessible ranking top5:")
for a in d["accounts"][:5]:
    print(a["phone"], a["total_members"], "owned", a["owned_members_total"], "admin", a["admin_members_total"])
