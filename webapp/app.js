/* PurposeMatch Mini App — vanilla JS SPA over the /api/v1 endpoints.
 *
 * Design notes:
 *  - Every GET goes through getCached(): tab switches are cache hits, and
 *    concurrent identical requests share one in-flight promise.
 *  - No screen ever waits on an AI call.
 *  - renderGen guards against a slow render clobbering the tab you switched to.
 *  - bindAction() wraps every button: re-entry guard + error handling.
 */

const tg = window.Telegram?.WebApp;
const API = "/api/v1";

let token = null;
let me = null;
let flags = {};
let ready = false;        // boot finished — tabs are live
let currentTab = null;    // for dedupe
let renderGen = 0;        // stale-render guard
let toastTimer = null;
let authPromise = null;   // dedupes concurrent re-auth
let lastGlobalToast = 0;

// ── HTTP ────────────────────────────────────────────────────────────────────

class ApiError extends Error {
  constructor(message, status) {
    super(message);
    this.status = status;
  }
}

/** FastAPI's `detail` is a string, an object, or (on 422) an array of objects. */
function detailText(detail, status) {
  if (typeof detail === "string" && detail) return detail;
  if (Array.isArray(detail)) {
    const parts = detail.map((d) => d?.msg || JSON.stringify(d)).filter(Boolean);
    if (parts.length) return parts.join("; ");
  }
  if (detail && typeof detail === "object" && detail.msg) return detail.msg;
  return `Request failed (${status})`;
}

async function api(path, opts = {}, { timeout = 12000, reauth = true } = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeout);
  let res;
  try {
    res = await fetch(API + path, {
      ...opts,
      signal: ctrl.signal,
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...(opts.headers || {}),
      },
    });
  } catch (e) {
    if (e.name === "AbortError") {
      throw new ApiError("Request timed out — check your connection", 0);
    }
    throw new ApiError("Network error — check your connection", 0);
  } finally {
    clearTimeout(timer);
  }

  // Session expired mid-use: re-authenticate exactly once, then retry.
  if (res.status === 401 && reauth && path !== "/auth/telegram") {
    cacheClear();
    await authenticate();
    return api(path, opts, { timeout, reauth: false });
  }
  if (!res.ok) {
    const body = await res.json().catch(() => ({}));
    throw new ApiError(detailText(body.detail, res.status), res.status);
  }
  if (res.status === 204) return null;
  return res.json();
}

/** Download path: keeps the payload as one native buffer — never parsed into JS. */
async function apiBlob(path, { timeout = 30000 } = {}) {
  const ctrl = new AbortController();
  const timer = setTimeout(() => ctrl.abort(), timeout);
  try {
    const res = await fetch(API + path, {
      signal: ctrl.signal,
      headers: token ? { Authorization: `Bearer ${token}` } : {},
    });
    if (!res.ok) {
      const body = await res.json().catch(() => ({}));
      throw new ApiError(detailText(body.detail, res.status), res.status);
    }
    return res.blob();
  } catch (e) {
    if (e.name === "AbortError") throw new ApiError("Export timed out", 0);
    throw e;
  } finally {
    clearTimeout(timer);
  }
}

// ── Response cache ──────────────────────────────────────────────────────────

const cache = new Map();     // path -> { data, at }
const inflight = new Map();  // path -> Promise

const TTL = {
  "/flags": 10 * 60e3,
  "/categories": 30 * 60e3,
  "/me": 5 * 60e3,
  "/premium": 5 * 60e3,
  "/referrals": 5 * 60e3,
  "/sanctions": 5 * 60e3,
  "/analytics/me": 2 * 60e3,
  "/history": 60e3,
  "/favourites": 60e3,
  "/appeals": 60e3,
  "/blocks": 60e3,
};
const DEFAULT_TTL = 60e3;

function getCached(path, { force = false } = {}) {
  const hit = cache.get(path);
  if (!force && hit && Date.now() - hit.at < (TTL[path] ?? DEFAULT_TTL)) {
    return Promise.resolve(hit.data);
  }
  if (inflight.has(path)) return inflight.get(path);

  const p = api(path)
    .then((data) => {
      cache.set(path, { data, at: Date.now() });
      return data;
    })
    .finally(() => inflight.delete(path));
  // Failures are deliberately not cached — a 403 must not poison the entry.
  inflight.set(path, p);
  return p;
}

function cacheSet(path, data) {
  cache.set(path, { data, at: Date.now() });
  return data;
}
function cacheDrop(...paths) {
  paths.forEach((p) => cache.delete(p));
}
function cacheClear() {
  cache.clear();
}
function prefetch(path) {
  getCached(path).catch(() => {});
}

// ── Current user ────────────────────────────────────────────────────────────

/** Single normalization boundary: every array/object field is guaranteed present. */
function setMe(p) {
  me = p && {
    ...p,
    badges: p.badges || [],
    interests: p.interests || [],
    skills: p.skills || [],
    goals: p.goals || [],
    languages_spoken: p.languages_spoken || [],
    languages_learning: p.languages_learning || [],
    preferred_categories: p.preferred_categories || [],
    settings: p.settings || {},
  };
  document.getElementById("premium-chip")?.classList.toggle("hidden", !me?.is_premium);
  return me;
}

async function loadMe(opts) {
  return setMe(await getCached("/me", opts));
}

// ── UI helpers ──────────────────────────────────────────────────────────────

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.remove("hidden");
  clearTimeout(toastTimer);
  toastTimer = setTimeout(() => el.classList.add("hidden"), 2400);
}

function esc(s) {
  return String(s ?? "").replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function setTabsEnabled(on) {
  document.querySelectorAll(".tab").forEach((b) => (b.disabled = !on));
}

/** Every button handler goes through here: no double-taps, no silent failures. */
function bindAction(el, fn, { busyText } = {}) {
  if (!el) return;
  el.addEventListener("click", async () => {
    if (el.dataset.busy) return;
    el.dataset.busy = "1";
    el.disabled = true;
    const label = el.textContent;
    if (busyText) el.textContent = busyText;
    try {
      await fn();
    } catch (e) {
      console.error(e);
      toast(e instanceof ApiError ? e.message : "Something went wrong");
    } finally {
      delete el.dataset.busy;
      el.disabled = false;
      if (busyText) el.textContent = label;
    }
  });
}

/** navigator.clipboard is undefined in some Telegram WebViews — guard, don't assume. */
async function copyText(text) {
  try {
    if (typeof navigator !== "undefined" && navigator.clipboard?.writeText) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch (e) {
    console.warn("clipboard API failed", e);
  }
  try {
    const ta = document.createElement("textarea");
    ta.value = text;
    ta.style.position = "fixed";
    ta.style.opacity = "0";
    document.body.appendChild(ta);
    ta.select();
    const ok = document.execCommand("copy");
    ta.remove();
    return ok;
  } catch (e) {
    console.warn("execCommand copy failed", e);
    return false;
  }
}

// Nothing fails silently again.
function reportGlobal(err) {
  console.error("[unhandled]", err);
  if (Date.now() - lastGlobalToast > 3000) {
    lastGlobalToast = Date.now();
    toast("Something went wrong");
  }
}
window.addEventListener("error", (e) => reportGlobal(e.error || e.message));
window.addEventListener("unhandledrejection", (e) => reportGlobal(e.reason));

// ── Auth & boot ─────────────────────────────────────────────────────────────

function authenticate() {
  if (authPromise) return authPromise;
  authPromise = (async () => {
    const data = await api(
      "/auth/telegram",
      { method: "POST", body: JSON.stringify({ init_data: tg?.initData || "" }) },
      { reauth: false },
    );
    token = data.token;
    return data;
  })().finally(() => {
    authPromise = null;
  });
  return authPromise;
}

function shellHtml(displayName) {
  return `
    <div class="card">
      <h3>Hey, ${esc(displayName || "there")} 👋</h3>
      <div class="skeleton-line" style="width:55%"></div>
      <div class="skeleton-line" style="width:35%"></div>
    </div>`;
}

async function boot() {
  tg?.ready();
  tg?.expand();
  const view = document.getElementById("view");
  view.innerHTML = '<div class="spinner"></div>';
  setTabsEnabled(false);
  try {
    // Leg 1: authenticate, then paint something real immediately.
    const auth = await authenticate();
    view.innerHTML = shellHtml(auth.display_name);
    prefetch("/analytics/me");

    // Leg 2: flags and profile in parallel. A missing /flags is survivable.
    const [flagsRes, meRes] = await Promise.allSettled([getCached("/flags"), loadMe()]);
    if (flagsRes.status === "fulfilled") {
      flags = flagsRes.value || {};
    } else {
      console.warn("flags unavailable, continuing with defaults", flagsRes.reason);
      flags = {};
    }
    if (meRes.status === "rejected") throw meRes.reason;

    ready = true;
    setTabsEnabled(true);
    const start = initialTab();
    selectTabButton(start);
    renderTab(start, { force: true });
  } catch (e) {
    bootError(e);
  }
}

function bootError(e) {
  console.error("boot failed", e);
  let msg = "Open this app from the PurposeMatch bot in Telegram.";
  if (tg?.initData && e?.status === 401) msg = "Your sign-in expired. Tap retry.";
  else if (tg?.initData && (e?.status === 0 || !e?.status)) msg = "Connection problem. Tap retry.";
  document.getElementById("view").innerHTML = `
    <div class="card center">
      <h3>😕 Couldn't sign in</h3>
      <p class="muted">${esc(msg)}</p>
      <button class="btn" id="boot-retry">Try again</button>
    </div>`;
  bindAction(document.getElementById("boot-retry"), boot, { busyText: "Retrying…" });
}

// ── Navigation ──────────────────────────────────────────────────────────────

const VALID_TABS = ["home", "profile", "history", "premium", "settings"];

/** Which tab did the bot ask us to open? `?tab=profile`, else Home. */
function initialTab() {
  const q = new URLSearchParams(location.search).get("tab");
  if (VALID_TABS.includes(q)) return q;
  // Tolerate a fragment too. Telegram appends its own `#tgWebAppData=…`, so the
  // tab is the one segment that carries no `=`.
  const seg = (location.hash || "")
    .replace(/^#/, "")
    .split("&")
    .find((s) => s && !s.includes("="));
  return VALID_TABS.includes(seg) ? seg : "home";
}

function selectTabButton(tab) {
  document
    .querySelectorAll(".tab")
    .forEach((b) => b.classList.toggle("active", b.dataset.tab === tab));
}

document.querySelectorAll(".tab").forEach((btn) =>
  btn.addEventListener("click", () => {
    if (!ready) return;                            // inert during boot
    if (btn.dataset.tab === currentTab) return;    // re-tapping the active tab is a no-op
    selectTabButton(btn.dataset.tab);
    renderTab(btn.dataset.tab);
  }),
);

const views = {};

const fmtDate = new Intl.DateTimeFormat(undefined, { dateStyle: "medium" });

function errorCard(e) {
  return `
    <div class="card center">
      <p class="muted">${esc(e?.message || "Something went wrong")}</p>
      <button class="btn secondary" id="retry-render">Retry</button>
    </div>`;
}

async function renderTab(tab, { force = false } = {}) {
  const fn = views[tab];
  if (!fn) return;
  if (tab === currentTab && !force) return;
  currentTab = tab;

  const gen = ++renderGen;
  const view = document.getElementById("view");
  // Only show a spinner if the render is actually slow — cache hits shouldn't flash.
  const spin = setTimeout(() => {
    if (gen === renderGen) view.innerHTML = '<div class="spinner"></div>';
  }, 150);

  try {
    const html = await fn();
    if (gen !== renderGen) return;   // a newer render won — drop this one silently
    view.innerHTML = html;
    wireEvents(tab);
  } catch (e) {
    if (gen !== renderGen) return;
    console.error(e);
    view.innerHTML = errorCard(e);
    bindAction(document.getElementById("retry-render"), () =>
      renderTab(currentTab, { force: true }),
    );
  } finally {
    clearTimeout(spin);
  }
}

// Coming back to a long-open Mini App should show fresh data, not hours-old cache.
document.addEventListener("visibilitychange", () => {
  if (document.visibilityState === "visible" && ready && currentTab) {
    cacheClear();
    renderTab(currentTab, { force: true });
  }
});

// ── Home ────────────────────────────────────────────────────────────────────

views.home = async () => {
  await loadMe();
  const stats = flags.analytics
    ? await getCached("/analytics/me").catch(() => null)
    : null;
  return `
    <div class="card">
      <h3>Hey, ${esc(me.display_name)} 👋</h3>
      <p class="muted">Rep ${me.reputation} · ${me.badges.length} badge${me.badges.length === 1 ? "" : "s"}</p>
      ${me.badges.map((b) => `<span class="badge-pill">${esc(b.icon)} ${esc(b.name)}</span>`).join("")}
    </div>
    ${stats ? `
    <div class="card">
      <h3>Your activity</h3>
      <div class="stat-row">
        <div class="stat"><b>${stats.conversations_total}</b><span>chats total</span></div>
        <div class="stat"><b>${stats.conversations_7d}</b><span>this week</span></div>
        <div class="stat"><b>${stats.avg_rating ?? "—"}</b><span>avg rating</span></div>
      </div>
    </div>` : ""}
    <button class="btn" id="go-match">🔍 Find a partner now</button>
  `;
};

// ── Profile (view + edit + preferences) ─────────────────────────────────────

views.profile = async () => {
  const [, cats] = await Promise.all([loadMe(), getCached("/categories")]);
  const list = (a) => (a || []).join(", ");
  const opt = (v, cur) => `<option value="${v}" ${v === (cur || "") ? "selected" : ""}>${v || "—"}</option>`;
  return `
    <div class="card">
      <h3>👤 Profile</h3>
      <p class="muted">Everything is anonymous — partners only see your display name.</p>
      <div class="field"><label>Display name</label><input id="f-name" value="${esc(me.display_name)}" maxlength="64"/></div>
      <div class="field"><label>Country</label><input id="f-country" value="${esc(me.country || "")}"/></div>
      <div class="field"><label>City</label><input id="f-city" value="${esc(me.city || "")}"/></div>
      <div class="field"><label>Timezone (e.g. Africa/Addis_Ababa)</label><input id="f-tz" value="${esc(me.timezone || "")}"/></div>
      <div class="field"><label>Languages I speak (comma separated)</label><input id="f-langs" value="${esc(list(me.languages_spoken))}"/></div>
      <div class="field"><label>Languages I'm learning</label><input id="f-learn" value="${esc(list(me.languages_learning))}"/></div>
      <div class="field"><label>Age range</label>
        <select id="f-age">${["", "13-17", "18-24", "25-34", "35-44", "45-54", "55+"].map((v) => opt(v, me.age_range)).join("")}</select></div>
      <div class="field"><label>Gender (optional)</label>
        <select id="f-gender">${["", "male", "female", "other"].map((v) => opt(v, me.gender)).join("")}</select></div>
      <div class="field"><label>Match with</label>
        <select id="f-pref">${["any", "male", "female"].map((v) => opt(v, me.gender_preference || "any")).join("")}</select></div>
      <div class="field"><label>Experience level</label>
        <select id="f-exp">${["", "beginner", "intermediate", "advanced"].map((v) => opt(v, me.experience_level)).join("")}</select></div>
      <div class="field"><label>Interests</label><input id="f-interests" value="${esc(list(me.interests))}"/></div>
      <div class="field"><label>Skills</label><input id="f-skills" value="${esc(list(me.skills))}"/></div>
      <div class="field"><label>Goals</label><input id="f-goals" value="${esc(list(me.goals))}"/></div>
      <div class="field"><label>Bio</label><textarea id="f-bio" rows="3" maxlength="500">${esc(me.bio || "")}</textarea></div>
      <button class="btn" id="save-profile">💾 Save</button>
    </div>
    <div class="card">
      <h3>🎯 Favourite categories</h3>
      <p class="muted">Shown first when you search.</p>
      ${cats.map((c) => `
        <label class="list-item">
          <span>${esc(c.icon)} ${esc(c.name)}</span>
          <span class="switch"><input type="checkbox" class="cat-check" value="${esc(c.slug)}"
            ${me.preferred_categories.includes(c.slug) ? "checked" : ""}/><span class="slider"></span></span>
        </label>`).join("")}
      <button class="btn secondary" id="save-cats">Save categories</button>
    </div>
  `;
};

// ── History + favourites ────────────────────────────────────────────────────

views.history = async () => {
  const [hist, favs] = await Promise.all([
    flags.history ? getCached("/history") : Promise.resolve([]),
    flags.favourites ? getCached("/favourites") : Promise.resolve([]),
  ]);
  const dur = (s) => (s == null ? "—" : s >= 3600 ? `${Math.floor(s / 3600)}h ${Math.floor((s % 3600) / 60)}m` : `${Math.floor(s / 60)}m`);
  return `
    ${favs.length ? `
    <div class="card">
      <h3>⭐ Favourite partners</h3>
      ${favs.map((f) => `
        <div class="list-item"><span>${esc(f.partner_alias)}</span>
        <button class="btn danger" style="width:auto;padding:6px 12px;margin:0" data-unfav="${f.id}">Remove</button></div>`).join("")}
    </div>` : ""}
    <div class="card">
      <h3>🕘 Conversation history</h3>
      ${flags.export ? '<button class="btn secondary" id="export-btn" style="margin-bottom:8px">⬇️ Export my data</button>' : ""}
      ${hist.length === 0 ? '<p class="muted">No conversations yet — /match in the bot!</p>' : ""}
      ${hist.map((c) => `
        <div class="list-item">
          <div>
            <b>${c.is_ai ? "🤖" : "👤"} ${esc(c.partner_alias)}</b>
            <div class="muted">${esc(c.category || "")} · ${dur(c.duration_seconds)}
              ${c.compatibility_score ? ` · ${Math.round(c.compatibility_score)}%` : ""}</div>
          </div>
          <span class="muted">${fmtDate.format(new Date(c.started_at))}</span>
        </div>`).join("")}
    </div>
  `;
};

// ── Premium ─────────────────────────────────────────────────────────────────

views.premium = async () => {
  const [info, refs] = await Promise.all([
    getCached("/premium"),
    flags.referrals ? getCached("/referrals").catch(() => null) : Promise.resolve(null),
  ]);
  return `
    <div class="card center">
      <h3>💎 Premium</h3>
      ${info.active
        ? `<p>Active until <b>${esc(new Date(info.expires_at).toLocaleDateString())}</b> — thank you!</p>`
        : `<p class="muted">Unlimited matches · priority queue · advanced analytics · premium badge</p>`}
    </div>
    ${(info.plans || []).map((p) => `
      <div class="card">
        <h3>${esc(p.name)} — ${p.price_stars}⭐</h3>
        <p class="muted">${p.days} days · ${(p.features || []).map(esc).join(" · ")}</p>
        <button class="btn" data-buy>💎 Buy — continue in chat</button>
      </div>`).join("")}
    ${refs ? `
    <div class="card">
      <h3>🎁 Free Premium via invites</h3>
      <p class="muted">Invited: ${refs.invited} · Rewarded: ${refs.rewarded}</p>
      <button class="btn" id="send-invite">📣 Share my invite link</button>
      <button class="btn secondary" id="copy-ref">Copy my invite link</button>
      <p class="muted" id="ref-link-out" style="margin-top:8px;word-break:break-all"></p>
    </div>` : ""}
  `;
};

// ── Settings / privacy / notifications / support / about ────────────────────

views.settings = async () => {
  const [, sanctions, appeals, blocks] = await Promise.all([
    loadMe(),
    getCached("/sanctions").catch(() => []),
    getCached("/appeals").catch(() => []),
    getCached("/blocks").catch(() => []),
  ]);
  const appealFor = Object.fromEntries(appeals.map((a) => [a.sanction_id, a]));
  const prefs = me.settings.notifications || {};
  const notifRow = (key, label) => `
    <label class="list-item"><span>${label}</span>
      <span class="switch"><input type="checkbox" class="notif-check" value="${key}"
        ${prefs[key] === false ? "" : "checked"}/><span class="slider"></span></span>
    </label>`;
  return `
    <div class="card">
      <h3>🔔 Notifications</h3>
      ${notifRow("human_waiting", "Someone starts searching in my category")}
      ${notifRow("favourite_searching", "A mutual favourite is looking to chat")}
      ${notifRow("event_reminder", "Speed-matching events")}
      ${notifRow("daily_reminder", "Daily reminders")}
      ${notifRow("weekly_summary", "Weekly summary")}
      ${notifRow("queue_update", "Queue updates")}
      ${notifRow("badge_awarded", "Badge unlocks")}
      ${notifRow("premium_expiry", "Premium expiry")}
      <button class="btn secondary" id="save-notifs">Save</button>
    </div>
    <div class="card">
      <h3>🛡️ Privacy & safety</h3>
      <p class="muted">Your Telegram identity is never shown to partners. Conversations are not
      stored unless a report is filed, and are then reviewed only for that report.</p>
      ${sanctions.length ? `<h3 style="margin-top:10px">Account restrictions</h3>` : ""}
      ${sanctions.map((s) => {
        const appeal = appealFor[s.id];
        return `
        <div class="list-item">
          <div><b>${esc(s.type)}</b><div class="muted">${esc(s.reason)}</div></div>
          ${s.active ? "" : '<span class="muted">expired</span>'}
        </div>
        ${s.active ? (appeal ? `
          <p class="muted">Appeal ${esc(appeal.status)} — submitted
            ${esc(fmtDate.format(new Date(appeal.created_at)))}.</p>
          <p class="muted">“${esc(appeal.text)}”</p>` : `
          <div class="field">
            <textarea id="appeal-text-${s.id}" rows="4" maxlength="2000"
              placeholder="Why should this be lifted? (at least 10 characters)"></textarea>
          </div>
          <button class="btn secondary" data-appeal="${s.id}">Submit appeal</button>`) : ""}`;
      }).join("")}
    </div>
    <div class="card">
      <h3>🚫 Blocked people</h3>
      <p class="muted">We never show who they are — only when you blocked them.
        Unblocking makes it possible to be matched with them again.</p>
      ${blocks.length === 0 ? '<p class="muted">Nobody blocked. 👍</p>' : ""}
      ${blocks.map((b) => `
        <div class="list-item">
          <div><b>${b.muted_only ? "🔇" : "🚫"} ${esc(b.label)}</b>
            <div class="muted">${esc(b.context || "")}</div></div>
          <button class="btn secondary" style="width:auto;padding:6px 10px;margin:0"
            data-unblock="${b.id}">Unblock</button>
        </div>`).join("")}
    </div>
    <div class="card">
      <h3>💬 Support</h3>
      <p class="muted">Questions or problems? Message the bot with /help, or file an appeal above
      if your account was restricted.</p>
    </div>
    <div class="card center">
      <h3>About PurposeMatch</h3>
      <p class="muted">v1.0 — match people who want the same thing at the same moment.<br/>
      Anonymous · purposeful · kind.</p>
    </div>
  `;
};

// ── Event wiring ────────────────────────────────────────────────────────────

/** Ask the bot to DM the right keyboard, then close so the user lands on it.
 *
 * The close happens only after the request succeeds — on a 429 or 502 the app
 * stays open and `bindAction` shows the toast, instead of closing onto nothing.
 */
async function handoff(action) {
  await api("/handoff", { method: "POST", body: JSON.stringify({ action }) });
  tg?.close();
}

function wireEvents(tab) {
  if (tab === "home") {
    // One front door: the search itself always happens in the chat.
    bindAction(document.getElementById("go-match"), () => handoff("match"), {
      busyText: "Opening chat…",
    });
  }

  if (tab === "profile") {
    bindAction(document.getElementById("save-profile"), async () => {
      const csv = (id) => document.getElementById(id).value.split(",").map((s) => s.trim().toLowerCase()).filter(Boolean);
      const v = (id) => document.getElementById(id).value.trim() || null;
      const updated = await api("/me", {
        method: "PUT",
        body: JSON.stringify({
          display_name: v("f-name") || me.display_name,
          country: v("f-country"), city: v("f-city"), timezone: v("f-tz"),
          languages_spoken: csv("f-langs"), languages_learning: csv("f-learn"),
          age_range: v("f-age"), gender: v("f-gender"),
          gender_preference: v("f-pref") || "any",
          experience_level: v("f-exp"),
          interests: csv("f-interests"), skills: csv("f-skills"), goals: csv("f-goals"),
          bio: v("f-bio"),
        }),
      });
      setMe(cacheSet("/me", updated));   // the PUT response IS the fresh profile
      cacheDrop("/analytics/me");
      toast("Profile saved ✅");
    }, { busyText: "Saving…" });

    bindAction(document.getElementById("save-cats"), async () => {
      const slugs = [...document.querySelectorAll(".cat-check:checked")].map((c) => c.value);
      const updated = await api("/me", {
        method: "PUT",
        body: JSON.stringify({ preferred_categories: slugs }),
      });
      setMe(cacheSet("/me", updated));
      toast("Categories saved ✅");
    }, { busyText: "Saving…" });
  }

  if (tab === "history") {
    document.querySelectorAll("[data-unfav]").forEach((b) =>
      bindAction(b, async () => {
        await api(`/favourites/${b.dataset.unfav}`, { method: "DELETE" });
        cacheDrop("/favourites");            // history is untouched — don't refetch it
        toast("Removed");
        await renderTab("history", { force: true });
      }),
    );

    bindAction(document.getElementById("export-btn"), async () => {
      const blob = await apiBlob("/history/export");
      const url = URL.createObjectURL(blob);
      try {
        const a = document.createElement("a");
        a.href = url;
        a.download = "purposematch-export.json";
        document.body.appendChild(a);   // older WebViews require an attached anchor
        a.click();
        a.remove();
        toast("Export downloaded");
      } finally {
        setTimeout(() => URL.revokeObjectURL(url), 60e3);
      }
    }, { busyText: "Preparing…" });
  }

  if (tab === "premium") {
    // Payment is a verb: the Stars invoice is issued in the chat.
    document.querySelectorAll("[data-buy]").forEach((b) =>
      bindAction(b, () => handoff("premium"), { busyText: "Opening chat…" }),
    );
    bindAction(document.getElementById("send-invite"), () => handoff("invite"), {
      busyText: "Opening chat…",
    });
    bindAction(document.getElementById("copy-ref"), async () => {
      const refs = await getCached("/referrals");
      const link = refs.link || `https://t.me/?start=ref_${refs.code}`;
      if (await copyText(link)) {
        toast("Invite link copied!");
      } else {
        const out = document.getElementById("ref-link-out");
        if (out) out.textContent = link;
        toast("Copy failed — long-press the link to copy");
      }
    });
  }

  if (tab === "settings") {
    bindAction(document.getElementById("save-notifs"), async () => {
      const prefs = {};
      document.querySelectorAll(".notif-check").forEach((c) => (prefs[c.value] = c.checked));
      const updated = await api("/me", {
        method: "PUT",
        body: JSON.stringify({ settings: { ...me.settings, notifications: prefs } }),
      });
      setMe(cacheSet("/me", updated));
      toast("Notification settings saved ✅");
    }, { busyText: "Saving…" });

    document.querySelectorAll("[data-appeal]").forEach((b) =>
      bindAction(b, async () => {
        const box = document.getElementById(`appeal-text-${b.dataset.appeal}`);
        const text = (box?.value || "").trim();
        if (text.length < 10) {
          toast("Please write at least 10 characters");
          return;
        }
        const res = await api("/appeals", {
          method: "POST",
          body: JSON.stringify({ sanction_id: Number(b.dataset.appeal), text }),
        });
        cacheDrop("/sanctions", "/appeals");
        toast(res.created === false ? "You already have an appeal pending" : "Appeal submitted 🙏");
        await renderTab("settings", { force: true });
      }, { busyText: "Sending…" }),
    );

    document.querySelectorAll("[data-unblock]").forEach((b) =>
      bindAction(b, async () => {
        // Unblocking re-arms matching with that person, so confirm it.
        if (b.dataset.confirming !== "1") {
          b.dataset.confirming = "1";
          b.textContent = "Sure?";
          return;
        }
        await api(`/blocks/${b.dataset.unblock}`, { method: "DELETE" });
        cacheDrop("/blocks");
        toast("Unblocked");
        await renderTab("settings", { force: true });
      }),
    );
  }
}

boot();
