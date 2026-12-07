import json, sys
sys.stdout.reconfigure(encoding="utf-8", errors="replace")
d = json.load(open("scan_group_access_ranked.json", encoding="utf-8"))
owned = [g for g in d["groups"] if g.get("owner_accounts")]
owned.sort(key=lambda g: -g["participants"])
print("highest member OWNED group:", json.dumps(owned[0], ensure_ascii=False))
print("top owned groups:")
for g in owned[:10]:
    print(g["participants"], g["title"], [a["phone"] for a in g["owner_accounts"]])
