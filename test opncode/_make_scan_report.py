#!/usr/bin/env python3
"""TEMP: build scan_group_access_report.html from scan_group_access.json."""
import json, sys
from pathlib import Path
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
data = json.loads(Path("scan_group_access.json").read_text(encoding="utf-8"))
accounts = data["accounts"]

def esc(s):
    return (str(s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;"))

total_owned_groups = sum(a.get("owned_groups_count", 0) for a in accounts if a.get("ok"))
total_admin_groups = sum(a.get("admin_groups_count", 0) for a in accounts if a.get("ok"))
total_owned_members = sum(a.get("owned_members_total", 0) for a in accounts if a.get("ok"))
total_admin_members = sum(a.get("admin_members_total", 0) for a in accounts if a.get("ok"))
with_access = [a for a in accounts if a.get("ok") and (a.get("owned_groups_count") or a.get("admin_groups_count"))]
failed = [a for a in accounts if not a.get("ok")]

def group_rows(items, kind):
    out = []
    for g in items or []:
        out.append(f"<li><b>{esc(g.get('title'))}</b> — {int(g.get('participants') or 0)} members — {esc(g.get('link') or 'no link')} — chat {esc(g.get('chat_id'))} ({kind})</li>")
    return "".join(out)

rows = []
for a in sorted(accounts, key=lambda x: -(x.get("owned_members_total", 0) + x.get("admin_members_total", 0) + x.get("owned_groups_count", 0) * 1000 + x.get("admin_groups_count", 0) * 500)):
    rows.append(f"""<tr class="{'ok' if a.get('ok') else 'fail'}">
<td><b>+{esc(a.get('phone'))}</b><br><span class="small">{esc(a.get('name'))}{(' @'+esc(a['username'])) if a.get('username') else ''}</span></td>
<td>{'ok' if a.get('ok') else 'failed'}<br><span class="small">{esc(a.get('error'))}</span></td>
<td>{a.get('owned_groups_count', 0)}<br><span class="small">{a.get('owned_members_total', 0)} members</span></td>
<td>{a.get('admin_groups_count', 0)}<br><span class="small">{a.get('admin_members_total', 0)} members</span></td>
<td><details><summary>owned</summary><ul>{group_rows(a.get('owned_groups'), 'owner')}</ul></details><details><summary>admin</summary><ul>{group_rows(a.get('admin_groups'), 'admin')}</ul></details></td></tr>""")

html = f"""<!DOCTYPE html><html lang="en"><head><meta charset="utf-8"><title>Scan group access — 153 active accounts</title>
<style>body{{background:#0d1117;color:#e6edf3;font:14px system-ui;padding:24px}}h1{{font-size:22px}}.cards{{display:flex;gap:12px;flex-wrap:wrap;margin:16px 0}}.card{{background:#161b22;border:1px solid #30363d;border-radius:10px;padding:12px 18px}}.card b{{display:block;font-size:22px}}.card span{{color:#8b949e;font-size:12px}}table{{border-collapse:collapse;width:100%;background:#161b22;border:1px solid #30363d}}th,td{{padding:8px 11px;border-bottom:1px solid #21262d;text-align:left;vertical-align:top}}th{{color:#8b949e;font-size:12px;text-transform:uppercase}}.small{{color:#8b949e;font-size:11px;overflow-wrap:anywhere}}.ok{{}}.fail{{background:#2a1d24}}details{{margin:3px 0}}ul{{margin:4px 0;padding-left:18px}}li{{margin:2px 0;font-size:11px}}</style></head><body>
<h1>Scan group access — {data.get('total')} active accounts</h1>
<p>Read-only live scan. Owner = account creator of group; admin = non-creator with admin rights. Channels counted separately and NOT included in group totals.</p>
<div class="cards">
<div class="card"><b>{data.get('total')}</b><span>active accounts</span></div>
<div class="card"><b>{data.get('ok')}</b><span>scanned ok</span></div>
<div class="card"><b>{data.get('failed')}</b><span>failed</span></div>
<div class="card"><b>{data.get('accounts_with_access', len(with_access))}</b><span>owner/admin accounts</span></div>
<div class="card"><b>{total_owned_groups}</b><span>owned groups</span></div>
<div class="card"><b>{total_owned_members}</b><span>owned members</span></div>
<div class="card"><b>{total_admin_groups}</b><span>admin groups</span></div>
<div class="card"><b>{total_admin_members}</b><span>admin members</span></div>
</div>
<table><thead><tr><th>Account</th><th>Status</th><th>Owned groups</th><th>Admin groups</th><th>Details</th></tr></thead><tbody>{''.join(rows)}</tbody></table>
</body></html>"""
Path("scan_group_access_report.html").write_text(html, encoding="utf-8")
print(f"accounts={len(accounts)} ok={data.get('ok')} failed={data.get('failed')} with_access={len(with_access)}")
print(f"owned_groups={total_owned_groups} owned_members={total_owned_members} admin_groups={total_admin_groups} admin_members={total_admin_members}")
print("failed accounts:", [(a['phone'], a['error']) for a in failed])
