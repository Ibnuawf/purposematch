/* PurposeMatch Admin dashboard — talks to /api/admin. */

const API = "/api/admin";
let token = sessionStorage.getItem("pm_admin_token");

const $ = (s) => document.querySelector(s);
const esc = (s) => String(s ?? "").replace(/[&<>"']/g, (c) =>
  ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));

function toast(msg) {
  const el = $("#toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  setTimeout(() => el.classList.add("hidden"), 2500);
}

async function api(path, opts = {}) {
  const res = await fetch(API + path, {
    ...opts,
    headers: { "Content-Type": "application/json", Authorization: `Bearer ${token}`, ...(opts.headers || {}) },
  });
  if (res.status === 401) { logout(); throw new Error("Session expired"); }
  if (!res.ok) throw new Error((await res.json().catch(() => ({}))).detail || `HTTP ${res.status}`);
  return res.json();
}

// ── Auth ────────────────────────────────────────────────────────────────────

function showDashboard() {
  $("#login-screen").classList.add("hidden");
  $("#dashboard").classList.remove("hidden");
  renderPage("overview");
}

function logout() {
  token = null;
  sessionStorage.removeItem("pm_admin_token");
  $("#dashboard").classList.add("hidden");
  $("#login-screen").classList.remove("hidden");
}

$("#login-btn").addEventListener("click", async () => {
  try {
    const res = await fetch(`${API}/login`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username: $("#login-user").value, password: $("#login-pass").value }),
    });
    if (!res.ok) throw new Error("Invalid credentials");
    token = (await res.json()).token;
    sessionStorage.setItem("pm_admin_token", token);
    showDashboard();
  } catch (e) {
    $("#login-error").textContent = e.message;
    $("#login-error").classList.remove("hidden");
  }
});
$("#login-pass").addEventListener("keydown", (e) => e.key === "Enter" && $("#login-btn").click());
$("#logout").addEventListener("click", logout);

document.querySelectorAll(".nav[data-page]").forEach((b) =>
  b.addEventListener("click", () => {
    document.querySelectorAll(".nav").forEach((n) => n.classList.remove("active"));
    b.classList.add("active");
    renderPage(b.dataset.page);
  })
);

const pages = {};
async function renderPage(page) {
  const el = $("#content");
  el.innerHTML = '<div class="spinner"></div>';
  try { el.innerHTML = await pages[page](); wire(page); }
  catch (e) { el.innerHTML = `<div class="card">Error: ${esc(e.message)}</div>`; }
}

// ── Overview ────────────────────────────────────────────────────────────────

pages.overview = async () => {
  const [o, cats, geo, queue] = await Promise.all([
    api("/analytics/overview"), api("/analytics/categories"), api("/analytics/geography"), api("/queue"),
  ]);
  const kpi = (v, label) => `<div class="card kpi"><b>${v}</b><span>${label}</span></div>`;
  return `
    <h2>Platform overview</h2>
    <div class="grid section">
      ${kpi(o.users.total, "Total users")}${kpi(o.users.dau, "DAU")}${kpi(o.users.wau, "WAU")}${kpi(o.users.mau, "MAU")}
      ${kpi(o.conversations_7d.total, "Chats (7d)")}
      ${kpi(o.conversations_7d.human_pct + "%", "Human match rate")}
      ${kpi(o.conversations_7d.ai_pct + "%", "AI fallback rate")}
      ${kpi(Math.round(o.conversations_7d.avg_length_seconds / 60) + "m", "Avg chat length")}
      ${kpi(o.safety.pending_reports, "Pending reports")}
      ${kpi(o.safety.blocks_7d, "Blocks (7d)")}
      ${kpi(o.premium.active_subscriptions, "Premium subs")}
      ${kpi(o.referrals_7d, "Referrals (7d)")}
    </div>
    <div class="section"><h2>Live queues</h2>
      ${Object.keys(queue.sizes).length === 0 ? '<p class="muted">All queues empty.</p>' :
        `<table><tr><th>Category</th><th>Waiting</th></tr>
         ${Object.entries(queue.sizes).map(([k, v]) => `<tr><td>${esc(k)}</td><td>${v}</td></tr>`).join("")}</table>`}
    </div>
    <div class="section"><h2>Category popularity (30d)</h2>
      <table><tr><th>Category</th><th>Conversations</th></tr>
      ${cats.map((c) => `<tr><td>${esc(c.icon)} ${esc(c.name)}</td><td>${c.conversations}</td></tr>`).join("") || "<tr><td colspan=2 class=muted>No data yet</td></tr>"}</table>
    </div>
    <div class="section"><h2>Top countries</h2>
      <table><tr><th>Country</th><th>Users</th></tr>
      ${geo.map((g) => `<tr><td>${esc(g.country)}</td><td>${g.users}</td></tr>`).join("") || "<tr><td colspan=2 class=muted>No data yet</td></tr>"}</table>
    </div>`;
};

// ── Users ───────────────────────────────────────────────────────────────────

pages.users = async (q = "") => {
  const users = await api(`/users?q=${encodeURIComponent(q)}`);
  const pill = (s) => s === "active" ? "ok" : s === "suspended" ? "warn" : "danger";
  return `
    <h2>Users</h2>
    <div class="toolbar">
      <input class="inline" id="user-q" placeholder="Search by tg id / username…" value="${esc(q)}"/>
      <button class="action primary" id="user-search">Search</button>
    </div>
    <table>
      <tr><th>ID</th><th>Name</th><th>@username</th><th>Status</th><th>Rep</th><th>Last active</th><th></th></tr>
      ${users.map((u) => `
      <tr>
        <td>${u.id}</td><td>${esc(u.display_name)}</td><td>${esc(u.tg_username || "—")}</td>
        <td><span class="pill ${pill(u.status)}">${u.status}</span>${u.deleted ? ' <span class="pill danger">deleted</span>' : ""}</td>
        <td>${u.reputation}</td>
        <td class="muted">${u.last_active_at ? new Date(u.last_active_at).toLocaleString() : "—"}</td>
        <td><button class="action" data-open="${u.id}">Open</button></td>
      </tr>`).join("")}
    </table>
    <div id="user-detail"></div>`;
};

async function openUser(id) {
  const d = await api(`/users/${id}`);
  const u = d.user;
  $("#user-detail").innerHTML = `
    <div class="card" style="margin-top:16px">
      <h2>${esc(u.display_name)} <span class="muted">#${u.id} · tg ${u.tg_id}</span></h2>
      <p class="muted">${esc(d.profile.country || "—")} · langs: ${d.profile.languages.map(esc).join(", ") || "—"} ·
        interests: ${d.profile.interests.map(esc).join(", ") || "—"}</p>
      <p class="muted">Chats: ${d.stats.conversations_total} · avg rating: ${d.stats.avg_rating ?? "—"} ·
        reports against: ${d.reports_against} · premium: ${d.is_premium ? "yes" : "no"}</p>
      <div class="toolbar" style="margin-top:10px">
        <select class="inline" id="s-type">
          <option value="warning">Warn</option><option value="mute">Mute</option>
          <option value="suspension">Suspend</option><option value="ban">Ban</option>
        </select>
        <input class="inline" id="s-reason" placeholder="Reason…"/>
        <input class="inline" id="s-days" type="number" placeholder="days" style="width:80px"/>
        <button class="action danger" data-sanction="${u.id}">Apply</button>
        <input class="inline" id="p-days" type="number" placeholder="premium days" style="width:120px"/>
        <button class="action ok" data-premium="${u.id}">Grant premium</button>
        ${u.deleted
          ? `<button class="action" data-restore="${u.id}">Restore</button>`
          : `<button class="action danger" data-delete="${u.id}">Soft-delete</button>`}
      </div>
      ${d.sanctions.length ? `<h3 style="margin-top:12px">Sanctions</h3>
        <table><tr><th>Type</th><th>Reason</th><th>Expires</th><th>Active</th><th></th></tr>
        ${d.sanctions.map((s) => `<tr><td>${s.type}</td><td>${esc(s.reason)}</td>
          <td>${s.expires_at ? new Date(s.expires_at).toLocaleDateString() : "—"}</td>
          <td>${s.active ? "✅" : "—"}</td>
          <td>${s.active ? `<button class="action" data-lift="${u.id}:${s.id}">Lift</button>` : ""}</td></tr>`).join("")}
        </table>` : ""}
    </div>`;
  wireUserDetail();
}

function wireUserDetail() {
  document.querySelectorAll("[data-sanction]").forEach((b) => b.onclick = async () => {
    const body = {
      type: $("#s-type").value, reason: $("#s-reason").value || "manual action",
      days: Number($("#s-days").value) || null,
    };
    await api(`/users/${b.dataset.sanction}/sanction`, { method: "POST", body: JSON.stringify(body) });
    toast("Sanction applied"); openUser(b.dataset.sanction);
  });
  document.querySelectorAll("[data-premium]").forEach((b) => b.onclick = async () => {
    await api(`/users/${b.dataset.premium}/premium`, {
      method: "POST", body: JSON.stringify({ days: Number($("#p-days").value) || 30 }),
    });
    toast("Premium granted"); openUser(b.dataset.premium);
  });
  document.querySelectorAll("[data-delete]").forEach((b) => b.onclick = async () => {
    if (!confirm("Soft-delete this user?")) return;
    await api(`/users/${b.dataset.delete}`, { method: "DELETE" });
    toast("User deleted"); renderPage("users");
  });
  document.querySelectorAll("[data-restore]").forEach((b) => b.onclick = async () => {
    await api(`/users/${b.dataset.restore}/restore`, { method: "POST" });
    toast("User restored"); openUser(b.dataset.restore);
  });
  document.querySelectorAll("[data-lift]").forEach((b) => b.onclick = async () => {
    const [uid, sid] = b.dataset.lift.split(":");
    await api(`/users/${uid}/lift/${sid}`, { method: "POST" });
    toast("Sanction lifted"); openUser(uid);
  });
}

// ── Reports ─────────────────────────────────────────────────────────────────

pages.reports = async () => {
  const [pending, resolved] = await Promise.all([
    api("/reports?status_filter=pending"), api("/reports?status_filter=resolved&limit=20"),
  ]);
  const row = (r) => `
    <tr>
      <td>#${r.id}</td><td>${r.reporter_id} → <b>${r.reported_id}</b></td>
      <td>${esc(r.reason)}</td>
      <td>${r.ai_verdict ? `<span class="pill ${r.ai_verdict.violation ? "danger" : "ok"}">
        AI: ${r.ai_verdict.violation ? "violation" : "clear"} ${(r.ai_verdict.confidence * 100 | 0)}%</span>` : '<span class="muted">no AI review</span>'}</td>
      <td class="muted">${new Date(r.created_at).toLocaleString()}</td>
      <td><button class="action" data-report="${r.id}">Open</button></td>
    </tr>`;
  return `
    <h2>Reports</h2>
    <div class="section"><h3 class="muted">Pending (${pending.length})</h3>
      <table><tr><th>ID</th><th>Who</th><th>Reason</th><th>AI verdict</th><th>Filed</th><th></th></tr>
      ${pending.map(row).join("") || "<tr><td colspan=6 class=muted>Nothing pending 🎉</td></tr>"}</table></div>
    <div id="report-detail"></div>
    <div class="section"><h3 class="muted">Recently resolved</h3>
      <table><tr><th>ID</th><th>Who</th><th>Reason</th><th>AI verdict</th><th>Filed</th><th></th></tr>
      ${resolved.map(row).join("") || "<tr><td colspan=6 class=muted>—</td></tr>"}</table></div>`;
};

async function openReport(id) {
  const r = await api(`/reports/${id}`);
  $("#report-detail").innerHTML = `
    <div class="card section">
      <h2>Report #${r.id} <span class="pill ${r.status === "pending" ? "warn" : "ok"}">${r.status}</span></h2>
      <p class="muted">Reason: <b>${esc(r.reason)}</b>${r.details ? " — " + esc(r.details) : ""}</p>
      ${r.ai_verdict ? `<p class="muted">🤖 AI: ${esc(r.ai_verdict.summary)} —
        recommends <b>${esc(r.ai_verdict.recommended_action)}</b>
        (${Math.round(r.ai_verdict.confidence * 100)}% confident)</p>` : ""}
      <div class="evidence">
        ${r.evidence.length === 0 ? '<span class="muted">No transcript captured.</span>' : ""}
        ${r.evidence.map((m) => `<div class="msg ${m.is_reported_user ? "reported" : ""}">
          <b>${m.is_reported_user ? "REPORTED" : "reporter"}:</b> ${esc(m.text || "[" + m.type + "]")}</div>`).join("")}
      </div>
      <div class="toolbar">
        <button class="action" data-ai="${r.id}">🤖 Run AI review</button>
        <select class="inline" id="r-sanction">
          <option value="">no sanction</option><option value="warning">warning</option>
          <option value="mute">mute</option><option value="suspension">suspension</option>
          <option value="ban">ban</option>
        </select>
        <button class="action danger" data-uphold="${r.id}">Uphold</button>
        <button class="action ok" data-reject="${r.id}">Reject</button>
      </div>
    </div>`;
  document.querySelectorAll("[data-ai]").forEach((b) => b.onclick = async () => {
    toast("Running AI review…");
    await api(`/reports/${b.dataset.ai}/ai-review`, { method: "POST" });
    openReport(b.dataset.ai);
  });
  document.querySelectorAll("[data-uphold]").forEach((b) => b.onclick = async () => {
    await api(`/reports/${b.dataset.uphold}/resolve`, {
      method: "POST",
      body: JSON.stringify({ upheld: true, sanction_type: $("#r-sanction").value || null }),
    });
    toast("Report upheld"); renderPage("reports");
  });
  document.querySelectorAll("[data-reject]").forEach((b) => b.onclick = async () => {
    await api(`/reports/${b.dataset.reject}/resolve`, {
      method: "POST", body: JSON.stringify({ upheld: false }),
    });
    toast("Report rejected"); renderPage("reports");
  });
}

// ── Appeals ─────────────────────────────────────────────────────────────────

pages.appeals = async () => {
  const appeals = await api("/appeals");
  return `
    <h2>Appeals</h2>
    <table><tr><th>ID</th><th>User</th><th>Text</th><th>Filed</th><th></th></tr>
    ${appeals.map((a) => `
      <tr><td>#${a.id}</td><td>${a.user_id}</td><td>${esc(a.text)}</td>
      <td class="muted">${new Date(a.created_at).toLocaleString()}</td>
      <td><button class="action ok" data-accept="${a.id}">Accept</button>
          <button class="action danger" data-deny="${a.id}">Deny</button></td></tr>`).join("")
      || "<tr><td colspan=5 class=muted>No pending appeals</td></tr>"}
    </table>`;
};

// ── Page-level saving ───────────────────────────────────────────────────────
// Categories, Settings and Templates each have ONE Save button. The server
// snapshot is kept in `loaded` so a save only sends the rows you actually
// touched — no needless writes, no audit-log noise.

const loaded = {};

function saveBar(label) {
  return `
    <div class="savebar" id="save-bar">
      <button class="action primary" id="save-page">💾 Save changes</button>
      <span class="status" id="save-status">${label}</span>
    </div>`;
}

function markDirty() {
  const bar = document.getElementById("save-bar");
  if (!bar || bar.classList.contains("dirty")) return;
  bar.classList.add("dirty");
  document.getElementById("save-status").textContent = "Unsaved changes";
}

/** Run per-item save calls, report once, then re-render with fresh data. */
async function commit(page, jobs) {
  if (!jobs.length) {
    toast("Nothing changed");
    return;
  }
  const btn = document.getElementById("save-page");
  btn.disabled = true;
  document.getElementById("save-status").textContent = `Saving ${jobs.length}…`;
  const results = await Promise.allSettled(jobs.map((j) => j()));
  const failed = results.filter((r) => r.status === "rejected");
  if (failed.length) {
    toast(`Saved ${results.length - failed.length}, ${failed.length} failed: ${failed[0].reason.message}`);
  } else {
    toast(`Saved ${results.length} change${results.length === 1 ? "" : "s"} ✅`);
  }
  renderPage(page);
}

// ── Categories ──────────────────────────────────────────────────────────────

pages.categories = async () => {
  const cats = await api("/categories");
  loaded.categories = cats;
  return `
    <h2>Categories</h2>
    ${saveBar("Edit any row, then save once")}
    <div class="toolbar">
      <input class="inline" id="c-slug" placeholder="slug-like-this"/>
      <input class="inline" id="c-name" placeholder="Display name"/>
      <input class="inline" id="c-icon" placeholder="🎯" style="width:70px"/>
      <button class="action" id="c-create">Add category</button>
    </div>
    <table>
      <tr><th>Order</th><th>Category</th><th>Slug</th><th>Enabled</th><th>Archived</th></tr>
      ${cats.map((c) => `
      <tr>
        <td><input class="inline" style="width:64px" type="number" value="${c.sort_order}" data-order="${c.id}"/></td>
        <td>${esc(c.icon)} <input class="inline" value="${esc(c.name)}" data-name="${c.id}"/></td>
        <td class="muted">${esc(c.slug)}</td>
        <td><label class="switch"><input type="checkbox" ${c.enabled ? "checked" : ""} data-enabled="${c.id}"/><span class="slider"></span></label></td>
        <td><label class="switch"><input type="checkbox" ${c.archived ? "checked" : ""} data-archived="${c.id}"/><span class="slider"></span></label></td>
      </tr>`).join("")}
    </table>`;
};

async function saveCategories() {
  const jobs = [];
  for (const c of loaded.categories || []) {
    const name = document.querySelector(`[data-name="${c.id}"]`).value.trim();
    const sort_order = Number(document.querySelector(`[data-order="${c.id}"]`).value);
    const enabled = document.querySelector(`[data-enabled="${c.id}"]`).checked;
    const archived = document.querySelector(`[data-archived="${c.id}"]`).checked;
    if (name.length < 2) {
      toast(`"${c.slug}" needs a name of at least 2 characters`);
      return;
    }
    if (name !== c.name || sort_order !== c.sort_order ||
        enabled !== c.enabled || archived !== c.archived) {
      jobs.push(() => api(`/categories/${c.id}`, {
        method: "PATCH",
        body: JSON.stringify({ name, sort_order, enabled, archived }),
      }));
    }
  }
  await commit("categories", jobs);
}

// ── Feature flags ───────────────────────────────────────────────────────────

pages.flags = async () => {
  const flags = await api("/flags");
  return `
    <h2>Feature toggles</h2>
    <p class="muted section">Changes apply platform-wide within ~30 seconds. No restart needed.</p>
    <table><tr><th>Feature</th><th>Description</th><th>On</th></tr>
    ${flags.map((f) => `
      <tr><td><b>${esc(f.key)}</b></td><td class="muted">${esc(f.description)}</td>
      <td><label class="switch"><input type="checkbox" ${f.enabled ? "checked" : ""} data-flag="${esc(f.key)}"/><span class="slider"></span></label></td></tr>`).join("")}
    </table>`;
};

// ── Settings ────────────────────────────────────────────────────────────────

pages.settings = async () => {
  const settings = await api("/settings");
  loaded.settings = settings;
  const groups = {};
  settings.forEach((s) => {
    const g = s.key.split(".")[0];
    (groups[g] = groups[g] || []).push(s);
  });
  return `
    <h2>Runtime settings</h2>
    <p class="muted">Queue, matching weights, safety thresholds, AI prompts — all live-editable.
      Values are JSON: numbers plain, text in "quotes", lists in [brackets].</p>
    ${saveBar("Edit any value, then save once")}
    ${Object.entries(groups).map(([g, items]) => `
      <div class="card section"><h3 style="margin-bottom:10px">${esc(g)}</h3>
      ${items.map((s) => `
        <div style="margin:8px 0">
          <div class="muted">${esc(s.key)} — ${esc(s.description)}</div>
          <textarea class="inline" style="width:100%;min-height:34px" data-setting="${esc(s.key)}">${esc(JSON.stringify(s.value))}</textarea>
        </div>`).join("")}
      </div>`).join("")}`;
};

async function saveSettings() {
  const jobs = [];
  const invalid = [];
  for (const s of loaded.settings || []) {
    const field = document.querySelector(`[data-setting="${CSS.escape(s.key)}"]`);
    if (!field) continue;
    field.style.borderColor = "";
    let value;
    try {
      value = JSON.parse(field.value);
    } catch {
      invalid.push(s.key);
      field.style.borderColor = "var(--danger)";
      continue;
    }
    if (JSON.stringify(value) !== JSON.stringify(s.value)) {
      jobs.push(() => api(`/settings/${encodeURIComponent(s.key)}`, {
        method: "PUT",
        body: JSON.stringify({ value }),
      }));
    }
  }
  if (invalid.length) {
    toast(`Invalid JSON in ${invalid.length} field(s): ${invalid[0]}`);
    return;
  }
  await commit("settings", jobs);
}

// ── Templates ───────────────────────────────────────────────────────────────

pages.templates = async () => {
  const templates = await api("/templates");
  loaded.templates = templates;
  return `
    <h2>Notification templates</h2>
    <p class="muted">Placeholders in {braces} are filled in when the message is sent.
      Turning one off stops that notification platform-wide.</p>
    ${saveBar("Edit any template, then save once")}
    ${templates.map((t) => `
      <div class="card section">
        <div class="toolbar" style="justify-content:space-between">
          <b>${esc(t.key)}</b>
          <label class="switch"><input type="checkbox" ${t.enabled ? "checked" : ""} data-tpl-enabled="${esc(t.key)}"/><span class="slider"></span></label>
        </div>
        <textarea class="inline" style="width:100%;min-height:60px" data-tpl="${esc(t.key)}">${esc(t.text)}</textarea>
      </div>`).join("")}`;
};

async function saveTemplates() {
  const jobs = [];
  for (const t of loaded.templates || []) {
    const key = CSS.escape(t.key);
    const text = document.querySelector(`[data-tpl="${key}"]`).value;
    const enabled = document.querySelector(`[data-tpl-enabled="${key}"]`).checked;
    if (text !== t.text || enabled !== t.enabled) {
      jobs.push(() => api(`/templates/${encodeURIComponent(t.key)}`, {
        method: "PUT",
        body: JSON.stringify({ text, enabled }),
      }));
    }
  }
  await commit("templates", jobs);
}

// ── Premium plans ───────────────────────────────────────────────────────────

pages.plans = async () => {
  const plans = await api("/plans");
  return `
    <h2>Premium plans</h2>
    <div class="toolbar">
      <input class="inline" id="pl-name" placeholder="Plan name"/>
      <input class="inline" id="pl-days" type="number" placeholder="days" style="width:90px"/>
      <input class="inline" id="pl-price" type="number" placeholder="stars ⭐" style="width:100px"/>
      <button class="action primary" id="pl-create">Create</button>
    </div>
    <table><tr><th>ID</th><th>Name</th><th>Days</th><th>Price ⭐</th><th>Enabled</th><th></th></tr>
    ${plans.map((p) => `
      <tr><td>${p.id}</td>
      <td><input class="inline" value="${esc(p.name)}" data-pl-name="${p.id}"/></td>
      <td><input class="inline" style="width:70px" type="number" value="${p.days}" data-pl-days="${p.id}"/></td>
      <td><input class="inline" style="width:90px" type="number" value="${p.price_stars}" data-pl-price="${p.id}"/></td>
      <td><label class="switch"><input type="checkbox" ${p.enabled ? "checked" : ""} data-pl-enabled="${p.id}"/><span class="slider"></span></label></td>
      <td><button class="action" data-pl-save="${p.id}" data-features='${esc(JSON.stringify(p.features))}'>Save</button></td></tr>`).join("")}
    </table>`;
};

// ── Audit ───────────────────────────────────────────────────────────────────

pages.audit = async () => {
  const rows = await api("/audit");
  return `
    <h2>Audit log</h2>
    <table><tr><th>When</th><th>Actor</th><th>Action</th><th>Target</th><th>Data</th></tr>
    ${rows.map((a) => `<tr><td class="muted">${new Date(a.at).toLocaleString()}</td>
      <td>${esc(a.actor)}</td><td><b>${esc(a.action)}</b></td><td>${esc(a.target || "—")}</td>
      <td class="muted">${esc(JSON.stringify(a.data))}</td></tr>`).join("")
      || "<tr><td colspan=5 class=muted>No entries yet</td></tr>"}
    </table>`;
};

// ── Page event wiring ───────────────────────────────────────────────────────

function wire(page) {
  if (page === "users") {
    $("#user-search").onclick = async () => {
      $("#content").innerHTML = await pages.users($("#user-q").value);
      wire("users");
    };
    document.querySelectorAll("[data-open]").forEach((b) => b.onclick = () => openUser(b.dataset.open));
  }
  if (page === "reports") {
    document.querySelectorAll("[data-report]").forEach((b) => b.onclick = () => openReport(b.dataset.report));
  }
  if (page === "appeals") {
    document.querySelectorAll("[data-accept]").forEach((b) => b.onclick = async () => {
      await api(`/appeals/${b.dataset.accept}/review?accept=true`, { method: "POST" });
      toast("Appeal accepted — sanction lifted"); renderPage("appeals");
    });
    document.querySelectorAll("[data-deny]").forEach((b) => b.onclick = async () => {
      await api(`/appeals/${b.dataset.deny}/review?accept=false`, { method: "POST" });
      toast("Appeal denied"); renderPage("appeals");
    });
  }
  if (page === "categories") {
    $("#c-create").onclick = async () => {
      if (!$("#c-slug").value.trim() || !$("#c-name").value.trim()) {
        toast("Slug and name are required");
        return;
      }
      try {
        await api("/categories", {
          method: "POST",
          body: JSON.stringify({
            slug: $("#c-slug").value.trim(), name: $("#c-name").value.trim(),
            icon: $("#c-icon").value || "💬",
          }),
        });
        toast("Category created"); renderPage("categories");
      } catch (e) { toast("Couldn't create: " + e.message); }
    };
  }
  if (page === "flags") {
    document.querySelectorAll("[data-flag]").forEach((c) => c.onchange = async () => {
      await api(`/flags/${c.dataset.flag}`, { method: "PUT", body: JSON.stringify({ enabled: c.checked }) });
      toast(`${c.dataset.flag} → ${c.checked ? "ON" : "OFF"}`);
    });
  }
  // One Save button per page for the three bulk-edit screens.
  const PAGE_SAVERS = {
    categories: saveCategories,
    settings: saveSettings,
    templates: saveTemplates,
  };
  if (PAGE_SAVERS[page]) {
    const save = PAGE_SAVERS[page];
    $("#save-page").onclick = save;
    // Any edit anywhere on the page flags the save bar.
    $("#content").addEventListener("input", markDirty);
    $("#content").addEventListener("change", markDirty);
    // Ctrl/Cmd+S saves the page instead of the browser's "save file" dialog.
    document.onkeydown = (e) => {
      if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === "s") {
        e.preventDefault();
        save();
      }
    };
  } else {
    document.onkeydown = null;
  }
  if (page === "plans") {
    $("#pl-create").onclick = async () => {
      await api("/plans", {
        method: "POST",
        body: JSON.stringify({
          name: $("#pl-name").value, days: Number($("#pl-days").value) || 30,
          price_stars: Number($("#pl-price").value) || 100,
          features: ["Unlimited matches", "Priority queue", "Advanced analytics", "Premium badge"],
        }),
      });
      toast("Plan created"); renderPage("plans");
    };
    document.querySelectorAll("[data-pl-save]").forEach((b) => b.onclick = async () => {
      const id = b.dataset.plSave;
      await api(`/plans/${id}`, {
        method: "PATCH",
        body: JSON.stringify({
          name: document.querySelector(`[data-pl-name="${id}"]`).value,
          days: Number(document.querySelector(`[data-pl-days="${id}"]`).value),
          price_stars: Number(document.querySelector(`[data-pl-price="${id}"]`).value),
          enabled: document.querySelector(`[data-pl-enabled="${id}"]`).checked,
          features: JSON.parse(b.dataset.features),
        }),
      });
      toast("Plan saved");
    });
  }
}

// ── Boot ────────────────────────────────────────────────────────────────────

if (token) showDashboard();
