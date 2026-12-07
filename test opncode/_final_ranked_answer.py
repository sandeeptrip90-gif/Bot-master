import json, sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
d = json.load(open("scan_group_access_ranked.json", encoding="utf-8"))
print("account_with_most_members:", json.dumps(d["account_with_most_members"], ensure_ascii=False))
print("most_active_group:", json.dumps(d["most_active_group"], ensure_ascii=False))
print("groups[0]:", json.dumps(d["groups"][0], ensure_ascii=False))
owned = sorted([a for a in d["accounts"] if a["owned_groups_count"] > 0], key=lambda x: -x["owned_members_total"])
print("owner_account_most_members:", json.dumps(owned[0], ensure_ascii=False))
