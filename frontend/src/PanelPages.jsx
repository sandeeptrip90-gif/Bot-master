import { useEffect, useMemo, useState } from "react";
import { maskPhone } from "./api";

const PAGE_SIZE = 40;

function Field({ label, children }) {
  return (
    <label className="field">
      <span>{label}</span>
      {children}
    </label>
  );
}

export function Toggle({ on, disabled, onChange, label }) {
  return (
    <div className="toggle-row">
      <span>{label}</span>
      <button
        type="button"
        className={`toggle ${on ? "on" : ""}`}
        disabled={disabled}
        aria-pressed={on}
        onClick={() => onChange(!on)}
      >
        <i />
      </button>
    </div>
  );
}

export function statusOf(account) {
  return String(account?.status || "pending").toLowerCase();
}

export function StatusBadge({ status }) {
  return <em className={`badge ${status}`}>{status}</em>;
}

const WORKSPACES = [
  ["accounts", "Accounts", "Login, search, explorer, reload, health, restore"],
  ["extraction", "Extraction", "Scrape modes, contacts, address book, clear pool"],
  ["campaigns", "Campaigns", "Adder, floodcheck, DMs, voice, operations"],
  ["monitoring", "Monitoring", "Auditor, live, OTP, proxies"],
];

export function OverviewPage({ accounts, stats, account, suite, onNavigate }) {
  const active = accounts.filter((a) => statusOf(a) === "active").length;
  const attention = Math.max(0, accounts.length - active);
  const counts = suite?.counts || {};
  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Overview</h1>
          <p>Telegram Console workspaces. Inbox still opens a live session; the rest talks to the same engines as /start. Worker {suite?.worker || "—"}.</p>
        </div>
        <div className="toolbar">
          <button className="btn primary" type="button" onClick={() => onNavigate("inbox")}>Open inbox</button>
          <button className="btn ghost" type="button" onClick={() => onNavigate("campaigns")}>Campaigns</button>
        </div>
      </header>
      <div className="stats">
        <div className="stat"><span>Accounts</span><b>{suite?.total_accounts ?? stats.total_accounts ?? accounts.length}</b></div>
        <div className="stat"><span>Active</span><b>{counts.active ?? stats.active_accounts ?? active}</b></div>
        <div className="stat"><span>Needs attention</span><b>{attention}</b></div>
        <div className="stat"><span>Scraped</span><b>{suite?.scraped ?? stats.total_groups ?? 0}</b></div>
      </div>
      <div className="stats">
        <div className="stat"><span>SpamBot</span><b>{counts.spam ?? 0}</b></div>
        <div className="stat"><span>Adder rest</span><b>{counts.adder_spam ?? 0}</b></div>
        <div className="stat"><span>DM rest</span><b>{counts.dm_spam ?? 0}</b></div>
        <div className="stat"><span>Revoked</span><b>{counts.revoked ?? 0}</b></div>
        <div className="stat"><span>Pending</span><b>{counts.pending ?? 0}</b></div>
      </div>
      <div className="workspace-grid">
        {WORKSPACES.map(([id, title, copy]) => (
          <button key={id} className="workspace-card" type="button" onClick={() => onNavigate(id)}>
            <b>{title}</b>
            <span>{copy}</span>
          </button>
        ))}
      </div>
      <div className="split" style={{ marginTop: 12 }}>
        <section className="card">
          <h2>Selected account</h2>
          {account ? (
            <>
              <p><b>{account.first_name || "Account"}</b></p>
              <p>+{account.phone}{account.username ? ` · @${account.username}` : ""}</p>
              <p>Status <StatusBadge status={statusOf(account)} /></p>
              <div className="toolbar">
                <button className="btn primary small" type="button" onClick={() => onNavigate("inbox")}>Load chats</button>
                <button className="btn ghost small" type="button" onClick={() => onNavigate("accounts")}>All accounts</button>
              </div>
            </>
          ) : (
            <p>No account selected yet. Choose one from Accounts.</p>
          )}
        </section>
        <section className="card">
          <h2>Engines</h2>
          <p>Adder {suite?.engines?.adder ? "running" : "idle"} · DM {suite?.engines?.dm ? "running" : "idle"} · Voice {suite?.engines?.voice ? "running" : "idle"}</p>
          <p>Auditor {suite?.auditor || "unknown"} · Proxy {suite?.proxy?.provider || "—"} ({suite?.proxy?.healthy ?? 0} healthy)</p>
          <p>Auditor {suite?.auditor_on ? "on" : "paused"} · Live {suite?.live_on ? "on" : "off"}</p>
          <button className="btn ghost" type="button" onClick={() => onNavigate("monitoring")}>Open monitoring</button>
        </section>
      </div>
    </div>
  );
}

export function AccountsPage({
  accounts, phone, busyPhone, liveProfile, busy, login, setLogin, tools = { detailsPhone: "", logoutPhone: "" }, setTools, suite,
  onUse, onToggle, onReport, onDelete, onProfile, onLogin, onVerify, onVerify2FA,
  onReload, onClean, onHealth, onShuffle, onRefreshAccounts, onRestore, onDetails, onLogoutAccount,
  lookupQ, setLookupQ, lookupHit, onLookup,
}) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const [page, setPage] = useState(0);
  const filtered = useMemo(() => {
    const q = query.trim().toLowerCase();
    return accounts.filter((account) => {
      const status = statusOf(account);
      if (filter === "active" && (status !== "active" || account.spam_bot)) return false;
      if (filter === "attention" && status === "active" && !account.spam_bot) return false;
      if (filter === "spam" && !account.spam_bot) return false;
      if (filter === "adder_spam" && !account.adder_spam) return false;
      if (filter === "dm_spam" && !account.dm_spam) return false;
      if (filter === "revoked" && !["revoked", "banned", "deactivated", "invalid"].includes(status)) return false;
      if (filter === "pending" && !["pending", "twofa_required"].includes(status)) return false;
      if (filter === "today" && !account.today) return false;
      if (!q) return true;
      return `${account.first_name || ""} ${account.phone || ""} ${account.username || ""} ${status}`.toLowerCase().includes(q);
    });
  }, [accounts, query, filter]);
  useEffect(() => { setPage(0); }, [query, filter]);
  const pages = Math.max(1, Math.ceil(filtered.length / PAGE_SIZE));
  const rows = filtered.slice(page * PAGE_SIZE, page * PAGE_SIZE + PAGE_SIZE);
  const active = accounts.filter((a) => statusOf(a) === "active").length;

  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Accounts</h1>
          <p>{accounts.length} loaded · {active} active · {accounts.length - active} need attention</p>
        </div>
        <input className="bare" style={{ maxWidth: 280 }} value={query} placeholder="Search name, phone, status" onChange={(e) => setQuery(e.target.value)} />
      </header>
      <div className="split" style={{ marginBottom: 12 }}>
        <section className="card stack">
          <h2>Login</h2>
          <Field label="Phone">
            <input value={login.phone} placeholder="+91..." onChange={(e) => setLogin({ ...login, phone: e.target.value })} />
          </Field>
          {login.stage === "otp" ? (
            <Field label="OTP code">
              <input value={login.code} onChange={(e) => setLogin({ ...login, code: e.target.value })} />
            </Field>
          ) : null}
          {login.stage === "2fa" ? (
            <Field label="2FA password">
              <input type="password" value={login.password} onChange={(e) => setLogin({ ...login, password: e.target.value })} />
            </Field>
          ) : null}
          <div className="toolbar">
            <button className="btn primary" type="button" disabled={busy} onClick={onLogin}>Send OTP</button>
            {login.stage === "otp" ? <button className="btn ghost" type="button" disabled={busy} onClick={onVerify}>Verify code</button> : null}
            {login.stage === "2fa" ? <button className="btn ghost" type="button" disabled={busy} onClick={onVerify2FA}>Submit 2FA</button> : null}
          </div>
        </section>
        <section className="card stack">
          <h2>Lookup / logout</h2>
          <Field label="Details phone">
            <input value={tools.detailsPhone} placeholder="+91..." onChange={(e) => setTools({ ...tools, detailsPhone: e.target.value })} />
          </Field>
          <button className="btn ghost" type="button" disabled={busy} onClick={onDetails}>Load details</button>
          <Field label="Logout phone">
            <input value={tools.logoutPhone} placeholder="+91..." onChange={(e) => setTools({ ...tools, logoutPhone: e.target.value })} />
          </Field>
          <button className="btn danger" type="button" disabled={busy} onClick={onLogoutAccount}>Logout and remove</button>
        </section>
      </div>
      <div className="split" style={{ marginBottom: 12 }}>
        <section className="card stack">
          <h2>Pool actions</h2>
          <div className="toolbar">
            <button className="btn ghost small" type="button" disabled={busy} onClick={onReload}>Reload sessions</button>
            <button className="btn ghost small" type="button" disabled={busy} onClick={onRefreshAccounts}>Refresh / migrate</button>
            <button className="btn ghost small" type="button" disabled={busy} onClick={onClean}>Clean banned</button>
            <button className="btn ghost small" type="button" disabled={busy} onClick={onRestore}>Restore spam-banned</button>
            <button className="btn ghost small" type="button" disabled={busy} onClick={onHealth}>Health scan</button>
            <button className="btn ghost small" type="button" disabled={busy} onClick={onShuffle}>Shuffle devices</button>
          </div>
        </section>
        <section className="card stack">
          <h2>Search account</h2>
          <Field label="Phone, @username, or id">
            <input value={lookupQ} placeholder="Phone, @username, or id" onChange={(e) => setLookupQ(e.target.value)} onKeyDown={(e) => { if (e.key === "Enter") onLookup(); }} />
          </Field>
          <button className="btn primary" type="button" disabled={busy} onClick={onLookup}>{busy ? "Searching…" : "Lookup"}</button>
          {lookupHit?.account ? (
            <>
              <p><b>{lookupHit.account.first_name || "Account"}</b> · +{lookupHit.account.phone}{lookupHit.account.username ? ` · @${lookupHit.account.username}` : ""}</p>
              <p>Status <StatusBadge status={statusOf(lookupHit.account)} /> {lookupHit.account.spam_block || ""}</p>
              <p>{lookupHit.account.device_model} · {lookupHit.account.system_version} · {lookupHit.account.app_version}</p>
              <p>{lookupHit.account.last_error || ""}</p>
              {lookupHit.account.session_preview ? <p>Session `{lookupHit.account.session_preview}`</p> : null}
              <button className="btn ghost" type="button" onClick={() => onUse(lookupHit.account.phone)}>Use this account</button>
            </>
          ) : <p>No match yet.</p>}
        </section>
      </div>
      <div className="chips" style={{ marginBottom: 12 }}>
        {[
          ["all", "All", accounts.length],
          ["active", "Active", accounts.filter((a) => statusOf(a) === "active" && !a.spam_bot).length],
          ["spam", "SpamBot", accounts.filter((a) => a.spam_bot).length],
          ["adder_spam", "Adder rest", accounts.filter((a) => a.adder_spam).length],
          ["dm_spam", "DM rest", accounts.filter((a) => a.dm_spam).length],
          ["revoked", "Revoked", accounts.filter((a) => ["revoked", "banned", "deactivated", "invalid"].includes(statusOf(a))).length],
          ["pending", "Pending", accounts.filter((a) => ["pending", "twofa_required"].includes(statusOf(a))).length],
          ["today", "Today", accounts.filter((a) => a.today).length],
        ].map(([key, label, count]) => (
          <button key={key} type="button" className={`chip ${filter === key ? "active" : ""}`} onClick={() => setFilter(key)}>
            {label}<b>{count}</b>
          </button>
        ))}
      </div>
      {liveProfile ? (
        <section className="card" style={{ marginBottom: 12 }}>
          <h2>{liveProfile.full_name || "Profile"}</h2>
          <p>+{liveProfile.phone || ""}{liveProfile.username ? ` · @${liveProfile.username}` : ""}</p>
          <p>Data center {liveProfile.dc_id || "—"} · {liveProfile.restricted || "No health note"}</p>
          <p>{liveProfile.restriction_details || ""}</p>
        </section>
      ) : null}
      <div className="table-wrap">
        <table className="grid">
          <thead>
            <tr>
              <th className="num-col">#</th>
              <th>Account</th>
              <th>Phone</th>
              <th>Status</th>
              <th></th>
            </tr>
          </thead>
          <tbody>
            {!rows.length ? (
              <tr><td colSpan={5}><div className="empty">No accounts match this filter.</div></td></tr>
            ) : null}
            {rows.map((account, i) => {
              const status = statusOf(account);
              const busy = busyPhone === account.phone;
              const n = accounts.findIndex((item) => item.phone === account.phone) + 1 || page * PAGE_SIZE + i + 1;
              return (
                <tr key={account.phone} className={phone === account.phone ? "active" : ""}>
                  <td className="num-col">{n}</td>
                  <td>
                    <b>{account.first_name || "Account"}</b>
                    <span className="sub">{account.username ? `@${account.username}` : "No username"}{account.dc_id ? ` · DC ${account.dc_id}` : ""}</span>
                  </td>
                  <td>+{account.phone}</td>
                  <td>
                    <StatusBadge status={status} />
                    {account.spam_bot ? <em className="badge restricted">spam</em> : null}
                    {account.adder_spam ? <em className="badge restricted">adder</em> : null}
                    {account.dm_spam ? <em className="badge restricted">dm</em> : null}
                  </td>
                  <td>
                    <div className="row-actions">
                      <button className="btn small primary" type="button" onClick={() => onUse(account.phone)}>Use</button>
                      <button className="btn small ghost" type="button" disabled={busy} onClick={() => onProfile(account)}>Profile</button>
                      <button className="btn small ghost" type="button" disabled={busy} onClick={() => onToggle(account)}>
                        {status === "active" ? "Disable" : "Enable"}
                      </button>
                      <button className="btn small ghost" type="button" disabled={busy} onClick={() => onReport(account)}>Report</button>
                      <button className="btn small danger" type="button" disabled={busy} onClick={() => onDelete(account)}>Remove</button>
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>
      <div className="pager">
        <span>{filtered.length} shown · page {page + 1} of {pages}</span>
        <div className="toolbar">
          <button className="btn small ghost" type="button" disabled={page === 0} onClick={() => setPage((p) => p - 1)}>Previous</button>
          <button className="btn small ghost" type="button" disabled={page + 1 >= pages} onClick={() => setPage((p) => p + 1)}>Next</button>
        </div>
      </div>
    </div>
  );
}

function AddressBook({ phone, contacts, loading, error, onRefresh, onOpen }) {
  const [query, setQuery] = useState("");
  const q = query.trim().toLowerCase();
  const rows = contacts.filter((contact) => {
    if (!q) return true;
    const name = `${contact.first_name || ""} ${contact.last_name || ""} ${contact.username || ""} ${contact.phone || ""}`.toLowerCase();
    return name.includes(q);
  });
  return (
    <div style={{ marginTop: 12 }}>
      <header className="page-head">
        <div>
          <h2>Contacts</h2>
          <p>{phone ? `Live address book for +${maskPhone(phone)}` : "Select an account to load contacts."}</p>
        </div>
        <div className="toolbar">
          <input className="bare" style={{ maxWidth: 240 }} value={query} placeholder="Filter contacts" onChange={(e) => setQuery(e.target.value)} />
          <button className="btn ghost" type="button" disabled={!phone || loading} onClick={onRefresh}>{loading ? "Loading…" : "Reload"}</button>
        </div>
      </header>
      {!phone ? <div className="card"><p>Choose an account in the header, then reload.</p></div> : null}
      {error ? <div className="banner" style={{ margin: "0 0 12px" }}>{error}</div> : null}
      <div className="card list-block">
        {phone && loading ? <div className="empty">Loading contacts from Telegram…</div> : null}
        {phone && !loading && !rows.length ? <div className="empty">No contacts returned.</div> : null}
        {rows.map((contact) => {
          const name = `${contact.first_name || ""} ${contact.last_name || ""}`.trim() || contact.username || "Unknown";
          return (
            <button key={contact.id} className="hit" type="button" onClick={() => onOpen(contact, name)}>
              <span className="avatar">{name.slice(0, 1).toUpperCase()}</span>
              <span>
                <b>{name}</b>
                <span className="sub">{contact.username ? `@${contact.username}` : contact.phone ? `+${maskPhone(contact.phone)}` : "No handle"}</span>
              </span>
            </button>
          );
        })}
      </div>
    </div>
  );
}

export function GroupsPage({ phone, groups, loading, busy, onScan, onJoin, onLeave, onOpen }) {
  const [query, setQuery] = useState("");
  const [target, setTarget] = useState("");
  const [limit, setLimit] = useState("5");
  const [bulk, setBulk] = useState(false);
  const q = query.trim().toLowerCase();
  const rows = groups.filter((group) => !q || `${group.title} ${group.username} ${group.phone}`.toLowerCase().includes(q)).slice(0, 200);
  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Groups</h1>
          <p>{groups.length} indexed. Scan reads live dialogs from active accounts and stores the list.</p>
        </div>
        <button className="btn primary" type="button" disabled={busy} onClick={onScan}>{busy ? "Scanning…" : "Scan live sessions"}</button>
      </header>
      <div className="split">
        <section className="card stack">
          <h2>{bulk ? "Bulk action" : `Selected account +${phone ? maskPhone(phone) : "none"}`}</h2>
          <Field label="Group, channel, or username">
            <input value={target} placeholder="@name or https://t.me/..." onChange={(e) => setTarget(e.target.value)} />
          </Field>
          <label className="field" style={{ flexDirection: "row", alignItems: "center" }}>
            <input type="checkbox" checked={bulk} onChange={(e) => setBulk(e.target.checked)} />
            <span>Run across active accounts</span>
          </label>
          {bulk ? (
            <Field label="Account limit">
              <input type="number" min="1" max="100" value={limit} onChange={(e) => setLimit(e.target.value)} />
            </Field>
          ) : null}
          <div className="toolbar">
            <button className="btn primary" type="button" disabled={busy} onClick={() => onJoin(target.trim(), bulk, Number(limit) || 1)}>Join</button>
            <button className="btn ghost" type="button" disabled={busy} onClick={() => onLeave(target.trim(), bulk, Number(limit) || 1)}>Leave</button>
          </div>
        </section>
        <section className="card">
          <h2>Index</h2>
          <Field label="Filter">
            <input value={query} placeholder="Title or username" onChange={(e) => setQuery(e.target.value)} />
          </Field>
        </section>
      </div>
      <div className="table-wrap" style={{ marginTop: 12 }}>
        <table className="grid">
          <thead><tr><th>Title</th><th>Username</th><th>Seen on</th><th></th></tr></thead>
          <tbody>
            {loading ? <tr><td colSpan={4}><div className="empty">Loading index…</div></td></tr> : null}
            {!loading && !rows.length ? <tr><td colSpan={4}><div className="empty">No groups indexed yet. Run a scan.</div></td></tr> : null}
            {rows.map((group) => (
              <tr key={`${group.phone}-${group.id}`}>
                <td>{group.title}</td>
                <td>{group.username ? `@${group.username}` : "—"}</td>
                <td>+{maskPhone(group.phone)}</td>
                <td><button className="btn small ghost" type="button" onClick={() => onOpen(group)}>Open</button></td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

const TOOLS = [
  { id: "send_pv", label: "Private message" },
  { id: "comment", label: "Comment" },
  { id: "reaction", label: "Reaction" },
  { id: "poll", label: "Poll vote" },
  { id: "block", label: "Block user" },
];

function OperationsSection({ phone, ops, setOps, busy, onRun, keywords, ignored, keywordDraft, setKeywordDraft, ignoreDraft, setIgnoreDraft, onAddKeyword, onRemoveKeyword, onAddIgnored, onRemoveIgnored }) {
  const needsLink = ops.op === "reaction" || ops.op === "poll" || ops.op === "comment";
  const needsTarget = ops.op === "send_pv" || ops.op === "block";
  const needsText = ops.op === "send_pv" || ops.op === "comment";
  const patch = (key, value) => setOps((current) => ({ ...current, [key]: value }));
  return (
    <div style={{ marginTop: 12 }}>
      <header className="page-head">
        <div>
          <h2>Operations</h2>
          <p>{ops.bulk ? "Bulk runs on active accounts only." : `Runs on +${phone ? maskPhone(phone) : "no account selected"}.`}</p>
        </div>
      </header>
      <div className="split">
        <section className="card stack">
          <Field label="Operation">
            <select value={ops.op} onChange={(e) => patch("op", e.target.value)}>
              {TOOLS.map((tool) => <option key={tool.id} value={tool.id}>{tool.label}</option>)}
            </select>
          </Field>
          <label className="field" style={{ flexDirection: "row", alignItems: "center" }}>
            <input type="checkbox" checked={ops.bulk} onChange={(e) => patch("bulk", e.target.checked)} />
            <span>Bulk across active accounts</span>
          </label>
          {needsLink ? (
            <Field label="Message link">
              <input value={ops.link} placeholder="https://t.me/name/123" onChange={(e) => patch("link", e.target.value)} />
            </Field>
          ) : null}
          {ops.op === "reaction" ? (
            <Field label="Reaction">
              <select value={ops.reaction} onChange={(e) => patch("reaction", e.target.value)}>
                {["👍", "❤️", "😂", "😮", "😢", "😡"].map((emoji) => <option key={emoji} value={emoji}>{emoji}</option>)}
              </select>
            </Field>
          ) : null}
          {ops.op === "poll" ? (
            <Field label="Option number">
              <input type="number" min="1" max="20" value={ops.option} onChange={(e) => patch("option", e.target.value)} />
            </Field>
          ) : null}
          {needsTarget ? (
            <Field label={ops.op === "block" || ops.op === "send_pv" ? "User" : "Group or channel"}>
              <input value={ops.target} placeholder="@username or https://t.me/..." onChange={(e) => patch("target", e.target.value)} />
            </Field>
          ) : null}
          {needsText ? (
            <Field label={ops.op === "comment" ? "Comment" : "Message"}>
              <textarea value={ops.message} placeholder="Text sent to Telegram" onChange={(e) => patch("message", e.target.value)} />
            </Field>
          ) : null}
          {ops.bulk ? (
            <Field label="Account limit">
              <input type="number" min="1" max="100" value={ops.limit} onChange={(e) => patch("limit", e.target.value)} />
            </Field>
          ) : null}
          <button className="btn primary" type="button" disabled={busy} onClick={onRun}>{busy ? "Running…" : "Run"}</button>
          {ops.result ? <div className="result">{ops.result}</div> : null}
        </section>
        <section className="card stack">
          <h2>Monitor keywords</h2>
          <div className="toolbar">
            <input className="bare" value={keywordDraft} placeholder="Keyword" onChange={(e) => setKeywordDraft(e.target.value)} />
            <button className="btn primary" type="button" onClick={onAddKeyword}>Add</button>
          </div>
          <div className="tag-list">
            {keywords.map((word) => (
              <span className="tag" key={word}>{word}<button type="button" onClick={() => onRemoveKeyword(word)} aria-label={`Remove ${word}`}>×</button></span>
            ))}
            {!keywords.length ? <span className="sub">None saved.</span> : null}
          </div>
          <h2>Ignored users</h2>
          <div className="toolbar">
            <input className="bare" value={ignoreDraft} placeholder="User id or username" onChange={(e) => setIgnoreDraft(e.target.value)} />
            <button className="btn primary" type="button" onClick={onAddIgnored}>Ignore</button>
          </div>
          <div className="tag-list">
            {ignored.map((user) => (
              <span className="tag" key={user}>{user}<button type="button" onClick={() => onRemoveIgnored(user)} aria-label={`Remove ${user}`}>×</button></span>
            ))}
            {!ignored.length ? <span className="sub">None saved.</span> : null}
          </div>
        </section>
      </div>
    </div>
  );
}

function isErrorResult(result) {
  const value = String(result || "").toLowerCase();
  if (value.includes("error") || value === "failed") return true;
  const code = Number(value);
  return Number.isFinite(code) && code >= 400;
}

function isSuccessResult(result) {
  const value = String(result || "").toLowerCase();
  if (value.startsWith("success") || value === "started") return true;
  const code = Number(value);
  return Number.isFinite(code) && code >= 200 && code < 400;
}

function resultClass(result) {
  if (isErrorResult(result)) return "failed";
  if (isSuccessResult(result)) return "active";
  return "";
}

export function LogsPage({ events, jobs, loading }) {
  const [query, setQuery] = useState("");
  const [filter, setFilter] = useState("all");
  const q = query.trim().toLowerCase();
  const rows = events.filter((event) => {
    const result = String(event.result || "").toLowerCase();
    if (filter === "errors" && !isErrorResult(result)) return false;
    if (filter === "success" && !isSuccessResult(result)) return false;
    if (!q) return true;
    return `${event.action} ${event.target} ${event.result} ${event.detail} ${event.error}`.toLowerCase().includes(q);
  });
  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Logs</h1>
          <p>Live console activity. This page refreshes every few seconds and does not open a Telegram session.</p>
        </div>
        <input className="bare" style={{ maxWidth: 260 }} value={query} placeholder="Filter action, target, error" onChange={(e) => setQuery(e.target.value)} />
      </header>
      <div className="chips" style={{ marginBottom: 12 }}>
        {["all", "success", "errors"].map((key) => (
          <button key={key} type="button" className={`chip ${filter === key ? "active" : ""}`} onClick={() => setFilter(key)}>
            {key[0].toUpperCase() + key.slice(1)}
          </button>
        ))}
        <span className="sub">{loading ? "Refreshing…" : `${rows.length} lines`}</span>
      </div>
      {jobs.length ? (
        <section className="card" style={{ marginBottom: 12 }}>
          <h2>Background jobs</h2>
          {jobs.map((job) => (
            <p key={job.id}>{job.type} · {job.target || "—"} · {job.state}{job.success_count != null ? ` · ${job.success_count} ok` : ""}{job.fail_count != null ? ` · ${job.fail_count} failed` : ""}{job.error ? ` · ${job.error}` : ""}</p>
          ))}
        </section>
      ) : null}
      <div className="table-wrap">
        <table className="grid">
          <thead>
            <tr>
              <th>Time</th>
              <th>Action</th>
              <th>Target</th>
              <th>Result</th>
              <th>Detail</th>
            </tr>
          </thead>
          <tbody>
            {!rows.length ? <tr><td colSpan={5}><div className="empty">No log lines yet. Use the console and they will show up here.</div></td></tr> : null}
            {rows.map((event, index) => (
              <tr key={`${event.time}-${event.action}-${index}`}>
                <td>{event.time}</td>
                <td>{event.action}</td>
                <td>{event.target}</td>
                <td><em className={`badge ${resultClass(event.result)}`}>{event.result}</em></td>
                <td>{event.detail || event.error || (event.duration_ms ? `${event.duration_ms} ms` : "")}</td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );
}

export function SettingsPage({
  templates, draft, setDraft, onSave, onUse, onRemove, accounts, phone,
  sendEnter, time12h, notifyOn, sessions, onSendEnter, onTime12h, onNotify, onClearCache, onLoadSessions,
}) {
  const tokenReady = Boolean(window.__WEB_API_TOKEN__ || localStorage.getItem("tg_api_token"));
  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Settings</h1>
          <p>Console preferences stored in this browser. Account data stays on the server.</p>
        </div>
      </header>
      <div className="split">
        <section className="card stack">
          <h2>Reply templates</h2>
          <Field label="New template">
            <textarea value={draft} placeholder="Saved text you can send from a chat" onChange={(e) => setDraft(e.target.value)} />
          </Field>
          <button className="btn primary" type="button" onClick={onSave}>Save template</button>
          {templates.map((template, index) => (
            <div className="toolbar" key={`${index}-${template.slice(0, 12)}`}>
              <button className="btn ghost" type="button" onClick={() => onUse(template)}>{template}</button>
              <button className="btn small danger" type="button" onClick={() => onRemove(index)}>Remove</button>
            </div>
          ))}
          {!templates.length ? <p>No templates yet.</p> : null}
        </section>
        <section className="card">
          <h2>Connection</h2>
          <p>API token {tokenReady ? "is loaded for this browser." : "is missing. Open /dashboard/ after the bot starts."}</p>
          <p>{accounts} accounts in the catalog. Selected +{phone ? maskPhone(phone) : "none"}.</p>
          <p>Logout in the sidebar only clears the selected account in this browser. It does not delete a session.</p>
        </section>
      </div>
      <div className="split" style={{ marginTop: 16 }}>
        <section className="card stack">
          <h2>Chat</h2>
          <Toggle on={Boolean(sendEnter)} onChange={(value) => onSendEnter?.(value)} label="Send with Enter (Shift+Enter for a new line)" />
          <Toggle on={Boolean(time12h)} onChange={(value) => onTime12h?.(value)} label="12-hour time" />
        </section>
        <section className="card stack">
          <h2>Notifications</h2>
          <Toggle on={Boolean(notifyOn)} onChange={(value) => onNotify?.(value)} label="Browser notifications and unread title badge" />
          <h2>Data</h2>
          <button className="btn ghost" type="button" onClick={onClearCache}>Clear media cache</button>
        </section>
      </div>
      <section className="card stack" style={{ marginTop: 16 }}>
        <h2>Sessions</h2>
        <p>Read-only list of active Telegram authorizations for the selected account.</p>
        <button className="btn ghost" type="button" onClick={onLoadSessions}>Load sessions</button>
        {(sessions || []).map((item) => (
          <div className="toolbar" key={item.hash || `${item.device}-${item.ip}`}>
            <span>{item.current ? "This device" : item.device || "Session"} · {item.platform} · {item.ip} · {item.country}</span>
          </div>
        ))}
      </section>
    </div>
  );
}

const SCRAPE_MODES = [
  ["all", "All members"],
  ["group_id", "By group id"],
  ["24h", "Active 24h"],
  ["weekly", "Weekly"],
  ["hidden", "Hidden"],
  ["voicechat", "Voice chat"],
  ["specific_phone", "Specific account"],
];

export function ExtractionPage({ phone, suite, busy, job, form, setForm, onScrape, onClear, onContacts, contacts, contactsLoading, contactsError, onRefreshContacts, onOpenContact }) {
  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Extraction</h1>
          <p>{suite?.scraped ?? 0} scraped profiles. Same scrapers as the Telegram Console.</p>
        </div>
        <button className="btn ghost" type="button" disabled={busy} onClick={onClear}>Clear scraped</button>
      </header>
      <div className="split">
        <section className="card stack">
          <h2>Scrape a group</h2>
          <Field label="Group link or id">
            <input value={form.target} placeholder="https://t.me/group or -100..." onChange={(e) => setForm({ ...form, target: e.target.value })} />
          </Field>
          <Field label="Mode">
            <select value={form.mode} onChange={(e) => setForm({ ...form, mode: e.target.value })}>
              {SCRAPE_MODES.map(([id, label]) => <option key={id} value={id}>{label}</option>)}
            </select>
          </Field>
          {form.mode === "specific_phone" ? (
            <Field label="Account phone">
              <input value={form.scrapePhone || ""} placeholder={phone || "+91..."} onChange={(e) => setForm({ ...form, scrapePhone: e.target.value })} />
            </Field>
          ) : null}
          <button className="btn primary" type="button" disabled={busy} onClick={onScrape}>{busy ? "Starting…" : "Start scrape"}</button>
          {job?.type === "scrape" ? <p>Job {String(job.id || "").slice(0, 8)} · {job.state}{job.extracted != null ? ` · ${job.extracted} saved` : ""}</p> : null}
        </section>
        <section className="card stack">
          <h2>Contact scrape</h2>
          <Field label="Phone">
            <input value={form.contactPhone || ""} placeholder={phone || "+91..."} onChange={(e) => setForm({ ...form, contactPhone: e.target.value })} />
          </Field>
          <button className="btn ghost" type="button" disabled={busy} onClick={onContacts}>Export contacts</button>
          {Array.isArray(form.contacts) && form.contacts.length ? (
            <div className="log">{form.contacts.slice(0, 40).map((row) => `${row.name} ${row.username ? `@${row.username}` : row.phone || ""}`).join("\n")}</div>
          ) : null}
        </section>
      </div>
      <AddressBook phone={phone} contacts={contacts} loading={contactsLoading} error={contactsError} onRefresh={onRefreshContacts} onOpen={onOpenContact} />
    </div>
  );
}

export function CampaignsPage({
  suite, busy, job, form, setForm, dmReport,
  onAdd, onHaltAdd, onDm, onHaltDm, onVoice, onHaltVoice, onFlood, onDmStatus, operations,
}) {
  const engines = suite?.engines || {};
  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Campaigns</h1>
          <p>Adder {engines.adder ? "running" : "idle"} · DM {engines.dm ? "running" : "idle"} · Voice {engines.voice ? "running" : "idle"}</p>
        </div>
      </header>
      <div className="split">
        <section className="card stack">
          <h2>Add members</h2>
          <Field label="Target group">
            <input value={form.addTarget} placeholder="https://t.me/group" onChange={(e) => setForm({ ...form, addTarget: e.target.value })} />
          </Field>
          <Field label="Workers (optional)">
            <input type="number" min="1" max="200" value={form.workers} onChange={(e) => setForm({ ...form, workers: e.target.value })} />
          </Field>
          <Toggle label="Direct-fall (no proxy, one by one)" on={Boolean(form.directfall)} disabled={busy} onChange={(on) => setForm({ ...form, directfall: on })} />
          <div className="toolbar">
            <button className="btn primary" type="button" disabled={busy} onClick={onAdd}>Start adder</button>
            <button className="btn danger" type="button" disabled={busy} onClick={onHaltAdd}>Halt adder</button>
          </div>
          <Field label="Floodcheck link">
            <input value={form.floodTarget || ""} placeholder="https://t.me/group" onChange={(e) => setForm({ ...form, floodTarget: e.target.value })} />
          </Field>
          <button className="btn ghost" type="button" disabled={busy} onClick={onFlood}>Run floodcheck</button>
          {job?.type === "floodcheck" && Array.isArray(job.results) ? (
            <div className="log">{job.results.map((row) => `+${row.phone} → ${row.verdict}`).join("\n")}</div>
          ) : null}
        </section>
        <section className="card stack">
          <h2>Voice cluster</h2>
          <Field label="Target group">
            <input value={form.voiceTarget} placeholder="https://t.me/group" onChange={(e) => setForm({ ...form, voiceTarget: e.target.value })} />
          </Field>
          <Field label="Account count">
            <input type="number" min="1" max="200" value={form.voiceCount} onChange={(e) => setForm({ ...form, voiceCount: e.target.value })} />
          </Field>
          <div className="toolbar">
            <button className="btn primary" type="button" disabled={busy} onClick={onVoice}>Start voice</button>
            <button className="btn danger" type="button" disabled={busy} onClick={onHaltVoice}>Stop voice</button>
          </div>
        </section>
      </div>
      <section className="card stack" style={{ marginTop: 12 }}>
        <h2>Direct messages</h2>
        <Toggle label="All scraped groups" on={Boolean(form.dmAll)} disabled={busy} onChange={(on) => setForm({ ...form, dmAll: on, dmGroup: on ? "" : form.dmGroup })} />
        {!form.dmAll ? (
          <Field label="Scraped group name or @username">
            <input value={form.dmGroup || ""} placeholder="Group name from scrape, or @user" onChange={(e) => setForm({ ...form, dmGroup: e.target.value })} />
          </Field>
        ) : null}
        <Field label="Message">
          <textarea value={form.dmText} placeholder="Campaign text" onChange={(e) => setForm({ ...form, dmText: e.target.value })} />
        </Field>
        <Field label="Limit">
          <input type="number" min="1" max="5000" value={form.dmLimit} onChange={(e) => setForm({ ...form, dmLimit: e.target.value })} />
        </Field>
        <div className="toolbar">
          <button className="btn primary" type="button" disabled={busy} onClick={onDm}>Start DMs</button>
          <button className="btn danger" type="button" disabled={busy} onClick={onHaltDm}>Halt DMs</button>
          <button className="btn ghost" type="button" disabled={busy} onClick={onDmStatus}>DM status</button>
        </div>
        {dmReport ? <div className="log">{dmReport}</div> : null}
        {job && ["adder", "dm", "voice", "floodcheck"].includes(job.type) ? <p>Job {String(job.id || "").slice(0, 8)} · {job.type} · {job.state}</p> : null}
      </section>
      <OperationsSection {...operations} />
    </div>
  );
}

export function MonitoringPage({
  phone, busy, onRefresh, suite, otp, setOtp, onOtp, onWaitOtp, onAuditor, onScanProxies, onUseProxy, onLive, onProxyModule,
  freeProxy, onRefreshFreeProxies,
}) {
  const progress = freeProxy?.progress || suite?.proxy?.free?.progress || {};
  const healthy = freeProxy?.healthy ?? suite?.proxy?.free?.healthy ?? suite?.proxy?.healthy ?? 0;
  const status = String(progress.status || "idle");
  const refreshing = ["scraping", "testing", "saving"].includes(status);
  const tested = Number(progress.tested || 0);
  const total = Number(progress.total || 0);
  const pct = total > 0 ? Math.max(tested > 0 ? 1 : 0, Math.min(100, Math.round(Number(progress.percent || 0)))) : 0;
  const log = Array.isArray(progress.log) ? progress.log : [];
  return (
    <div className="page">
      <header className="page-head">
        <div>
          <h1>Monitoring</h1>
          <p>Auditor {suite?.auditor_on ? "on" : "paused"} · Live {suite?.live_on ? "on" : "off"} · Proxy {suite?.proxy?.provider || "—"}</p>
        </div>
        <button className="btn ghost" type="button" onClick={onRefresh}>Refresh</button>
      </header>
      <div className="split">
        <section className="card stack">
          <h2>Toggles</h2>
          <Toggle label="Auditor / health checks" on={Boolean(suite?.auditor_on)} disabled={busy} onChange={(on) => onAuditor(!on)} />
          <Toggle label="Live monitor (5s refresh)" on={Boolean(suite?.live_on)} disabled={busy} onChange={onLive} />
          <Toggle
            label={suite?.proxy?.provider === "free" ? "Using free proxies" : "Using Decodo"}
            on={suite?.proxy?.provider === "decodo"}
            disabled={busy}
            onChange={(on) => onUseProxy(on ? "decodo" : "free")}
          />
          <button className="btn ghost" type="button" disabled={busy} onClick={onScanProxies}>Scan proxies</button>
          {suite?.live_on && suite?.live_bar ? <div className="log">{suite.live_bar}</div> : null}
        </section>
        <section className="card stack">
          <h2>OTP</h2>
          <Field label="Phone">
            <input value={otp.phone} placeholder={phone || "+91..."} onChange={(e) => setOtp({ ...otp, phone: e.target.value })} />
          </Field>
          <Field label="Wait seconds">
            <input type="number" min="5" max="180" value={otp.duration || "30"} onChange={(e) => setOtp({ ...otp, duration: e.target.value })} />
          </Field>
          <div className="toolbar">
            <button className="btn ghost" type="button" disabled={busy} onClick={onOtp}>Latest log</button>
            <button className="btn ghost" type="button" disabled={busy} onClick={onWaitOtp}>Wait for new</button>
          </div>
          {otp.result ? <p>{otp.result}</p> : null}
        </section>
      </div>
      <section className="card stack" style={{ marginTop: 12 }}>
        <div className="page-head">
          <div>
            <h2>Free proxy pool</h2>
            <p>{progress.phase || (status === "cached" ? "Loaded from the saved pool" : "Idle")}</p>
          </div>
          <button className="btn primary" type="button" disabled={refreshing} onClick={onRefreshFreeProxies}>
            {refreshing ? "Refreshing…" : "Refresh free proxy pool"}
          </button>
        </div>
        <div className="stats">
          <div className="stat"><span>Working / saved</span><b>{progress.pool ?? progress.working ?? healthy}</b></div>
          <div className="stat"><span>Tested</span><b>{total ? `${tested}/${total}` : "—"}</b></div>
          <div className="stat"><span>Failed</span><b>{progress.failed ?? 0}</b></div>
          <div className="stat"><span>Scraped</span><b>{progress.scraped ?? 0}</b></div>
        </div>
        {total > 0 || refreshing ? (
          <div className={`load-bar${refreshing && !total ? " busy" : ""}`} role="progressbar" aria-valuemin={0} aria-valuemax={total || undefined} aria-valuenow={total ? tested : undefined}>
            <span>{status}{progress.sources_total ? ` · lists ${progress.sources_done || 0}/${progress.sources_total}` : ""}{total ? ` · ${pct}%` : ""}</span>
            <i><b style={total ? { width: `${pct}%` } : undefined} /></i>
          </div>
        ) : null}
        {progress.error ? <p>{progress.error}</p> : null}
        {log.length ? <div className="log" style={{ maxHeight: 280 }}>{log.join("\n")}</div> : null}
      </section>
      <section className="card stack" style={{ marginTop: 12 }}>
        <h2>Per-module proxy</h2>
        <div className="split">
          <Field label="Module">
            <input value={otp.module || ""} placeholder="adder, dmsender, scraper, videochat" onChange={(e) => setOtp({ ...otp, module: e.target.value })} />
          </Field>
          <Field label="Provider">
            <select value={otp.moduleAction || "decodo"} onChange={(e) => setOtp({ ...otp, moduleAction: e.target.value })}>
              <option value="decodo">decodo</option>
              <option value="free">free</option>
              <option value="reset">reset</option>
            </select>
          </Field>
        </div>
        <button className="btn ghost" type="button" disabled={busy} onClick={onProxyModule}>Apply override</button>
        <p>Default {suite?.proxy?.routing?.default_provider || suite?.proxy?.provider || "—"} · healthy {suite?.proxy?.healthy ?? 0}</p>
      </section>
    </div>
  );
}
