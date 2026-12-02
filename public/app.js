/* Chronicle Vault — Frontend Workstation Application
 * 100% real API-driven interactivity:
 * - Overview KPIs, Hermes vs AGY comparison, 24h cadence Canvas chart, project map
 * - Pattern Radar with category/status filters, evidence inspector, jump-to-thread, promote-to-rule
 * - Unified FTS5 Conversations Archive with split thread reader, inline pattern flags, annotations
 * - Rules & Hygiene Workbench with custom rule creation, toggle/delete, live Markdown preview & export
 * - Sources, Memory Snapshots & Re-Sync
 */

const SOLANA_TIP = "GG2eQbVh8ut1BK6j1A2tz7pSySdLpD38BgyEhGcxdXoK";

const state = {
  view: "overview",
  redact: true,
  theme: localStorage.getItem("chronicle-vault-theme") || "dark",
  patCategory: "all",
  patStatus: "all",
  selectedPatternId: null,
  convQuery: "",
  convFamily: "all",
  convProject: "all",
  convCategory: "all",
  convOutcome: "all",
  convSort: "recent",
  convOffset: 0,
  convLimit: 35,
  selectedConvId: null,
  showTools: false,
  phraseBucket: "user_phrase",
  contStatus: "open",
  overviewData: null,
};

function esc(str) {
  return String(str ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function fmtNum(n) {
  return Number(n || 0).toLocaleString();
}

function fmtDate(iso) {
  if (!iso) return "—";
  return iso.slice(0, 16).replace("T", " ");
}

function toast(msg) {
  const el = document.getElementById("toast");
  el.textContent = msg;
  el.classList.add("show");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.remove("show"), 2600);
}

async function api(path, opts = {}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts,
  });
  if (!res.ok) throw new Error(`HTTP ${res.status}`);
  const ct = res.headers.get("content-type") || "";
  return ct.includes("application/json") ? res.json() : res.text();
}

function applyTheme() {
  document.documentElement.setAttribute("data-theme", state.theme);
  document.getElementById("theme-label").textContent =
    state.theme === "dark" ? "Ivory Mode" : "Obsidian Mode";
  localStorage.setItem("chronicle-vault-theme", state.theme);
  if (state.overviewData) drawCadenceChart(state.overviewData.hourly || []);
}

function applyRedactUI() {
  const dot = document.getElementById("redact-dot");
  const lbl = document.getElementById("redact-label");
  dot.className = "dot " + (state.redact ? "dot-ok" : "dot-warn");
  lbl.textContent = state.redact ? "Secrets Redacted" : "Raw View";
}

const ARCHIVE_VIEWS = ["overview", "continuity", "patterns", "watchlist", "conversations", "rules", "sources", "playbook"];
let __viewLinkConsumed = false;

function applyViewFromURL() {
  if (__viewLinkConsumed) return null;
  __viewLinkConsumed = true;
  let params;
  try {
    params = new URLSearchParams(window.location.search);
  } catch (e) { return null; }
  const v = params.get("view");
  if (v && ARCHIVE_VIEWS.includes(v) && v !== state.view) {
    switchView(v);
    return v;
  }
  return null;
}

function copyViewLink() {
  const q = new URLSearchParams();
  q.set("view", ARCHIVE_VIEWS.includes(state.view) ? state.view : "overview");
  const url = window.location.origin + window.location.pathname + "?" + q.toString();
  const done = () => toast("Archive view link copied — view replays on open");
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(url).then(done).catch(() => toast("Copy failed — clipboard permission denied"));
  } else {
    const ta = document.createElement("textarea");
    ta.value = url;
    document.body.appendChild(ta);
    ta.select();
    try {
      document.execCommand("copy");
      done();
    } catch (e) {
      toast("Copy failed — clipboard unavailable");
    }
    ta.remove();
  }
}

/* Digit hotkeys 1-8 jump straight to an archive view (ignored while typing). */
function handleViewHotkey(e) {
  if (!e || e.ctrlKey || e.metaKey || e.altKey) return;
  const t = e.target;
  if (t && (t.tagName === "INPUT" || t.tagName === "TEXTAREA" || t.tagName === "SELECT" || t.isContentEditable)) return;
  const n = e.key >= "1" && e.key <= String(ARCHIVE_VIEWS.length) ? Number(e.key) : 0;
  if (n >= 1) switchView(ARCHIVE_VIEWS[n - 1]);
}

function switchView(view) {
  state.view = view;
  document.querySelectorAll(".view").forEach((v) => v.classList.remove("active"));
  document.getElementById(`view-${view}`).classList.add("active");
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === view);
  });
  document
    .querySelector(`.nav-item[data-view="${view}"]`)
    ?.scrollIntoView({ behavior: "smooth", inline: "center", block: "nearest" });
  if (view === "overview") loadOverview();
  if (view === "continuity") loadContinuity();
  if (view === "patterns") loadPatterns();
  if (view === "watchlist") loadWatchlist();
  if (view === "conversations") loadConversations();
  if (view === "rules") loadRules();
  if (view === "sources") loadSources();
  if (view === "playbook") loadPlaybook();
}

/* ---------- VIEW 1: OVERVIEW ---------- */
async function loadOverview() {
  try {
    const [data, digest] = await Promise.all([
      api("/api/overview"),
      api("/api/digest"),
    ]);
    state.overviewData = data;
    const t = data.totals;
    document.getElementById("header-stats").textContent =
      `${fmtNum(t.conversations)} convs · ${fmtNum(t.messages)} msgs · ${fmtNum(data.active_rules)} rules`;

    // Coaching Brief Highlights + Weekly Trajectory
    document.getElementById("ov-digest-highlights").innerHTML = (digest.highlights || [])
      .map(
        (h) => `<div class="insight-box">
          <h4>${esc(h.label)}</h4>
          <strong style="display:block; margin-bottom:4px; font-size:13px;">${esc(h.title)}</strong>
          <p>${esc(h.detail)}</p>
        </div>`
      )
      .join("");

    document.getElementById("ov-weekly-strip").innerHTML = (digest.weekly || [])
      .slice(-6)
      .map(
        (w) => `<span class="week-pill"><strong>${esc(w.week)}</strong> · ${w.sessions} sess · f:${w.avg_friction} · ${w.high_leverage_pct}% clean</span>`
      )
      .join("");

    const kpis = [
      { label: "CONVERSATIONS", val: fmtNum(t.conversations), sub: `${fmtNum(t.user_turns)} your turns` },
      { label: "INDEXED MESSAGES", val: fmtNum(t.messages), sub: "FTS5 instant search" },
      { label: "AVG FRICTION", val: `${t.avg_friction}`, sub: "0–100 composite index" },
      { label: "REDIRECTS & STALLS", val: fmtNum((t.corrections || 0) + (t.stall_chains || 0)), sub: `${fmtNum(t.corrections)} redirects · ${fmtNum(t.stall_chains)} stalls` },
      { label: "ACTIVE RULES", val: fmtNum(data.active_rules), sub: `${fmtNum(t.secret_flagged_convs)} threads redacted` },
    ];
    document.getElementById("ov-kpis").innerHTML = kpis
      .map(
        (k) => `<div class="kpi-card">
          <div class="kpi-label">${k.label}</div>
          <div class="kpi-val">${k.val}</div>
          <div class="kpi-sub">${k.sub}</div>
        </div>`
      )
      .join("");

    // Incremental Sync Timer & Last Sync telemetry
    const ls = data.last_sync || null;
    const st = data.sync_timer || {};
    const timerActive = Boolean(st.active);
    const syncTitleEl = document.getElementById("ov-sync-title");
    const syncBadgesEl = document.getElementById("ov-sync-badges");
    const syncMetaEl = document.getElementById("ov-sync-meta");
    if (syncTitleEl && syncBadgesEl && syncMetaEl) {
      syncTitleEl.textContent = timerActive
        ? `Watermarked 30m Incremental Sync (${st.unit || "chronicle-vault-sync.timer"})`
        : "Incremental Sync Timer Status";
      const badgeCls = timerActive ? "tag-strength" : "tag-watch";
      const badgeTxt = timerActive ? `ACTIVE · ${esc(st.cadence || "30m")}` : esc((st.active_state || "OFFLINE").toUpperCase());
      const exitCode = st.exit_status != null ? `${st.exit_status}/${String(st.result || "ok").toUpperCase()}` : (ls?.status ? String(ls.status).toUpperCase() : "—");
      syncBadgesEl.innerHTML = `
        <span class="tag ${badgeCls}">${badgeTxt}</span>
        <span class="tag tag-watch">EXIT ${esc(exitCode)}</span>
        ${st.mem_peak_mb != null ? `<span class="tag">PEAK ${esc(st.mem_peak_mb)} MB</span>` : ""}
      `;
      const lastWhen = ls ? fmtDate(ls.finished_at || ls.started_at) : "Never";
      const lastCounts = ls
        ? `${fmtNum(ls.conversations_ingested)} convs · ${fmtNum(ls.messages_ingested)} msgs`
        : "No runs recorded";
      const nextTrig = st.next_trigger ? String(st.next_trigger) : "—";
      const summaryTxt = ls?.summary ? String(ls.summary) : "Run zoth-memory-vault sync-recent --status to inspect timer details.";
      syncMetaEl.innerHTML = `
        <div class="sync-meta-item"><span class="sync-meta-label">LAST SYNC</span><strong>${esc(lastWhen)}</strong></div>
        <div class="sync-meta-item"><span class="sync-meta-label">CHANGED INGEST</span><strong>${esc(lastCounts)}</strong></div>
        <div class="sync-meta-item"><span class="sync-meta-label">NEXT TRIGGER</span><strong>${esc(nextTrig)}</strong></div>
        <div class="sync-meta-item sync-meta-wide"><span class="sync-meta-label">LAST RUN SUMMARY</span><span>${esc(summaryTxt)}</span></div>
      `;
    }

    // Hermes vs AGY comparison
    const famHtml = (data.by_family || [])
      .map((f) => {
        const tagClass = f.family === "hermes" ? "tag-hermes" : "tag-agy";
        return `<div class="compare-box">
          <div class="compare-title">
            <span>${esc(f.family.toUpperCase())}</span>
            <span class="tag ${tagClass}">${fmtNum(f.conversations)} convs</span>
          </div>
          <div class="stat-row"><span>Messages</span><strong>${fmtNum(f.messages)}</strong></div>
          <div class="stat-row"><span>Your Turns</span><strong>${fmtNum(f.user_turns)}</strong></div>
          <div class="stat-row"><span>Avg Friction</span><strong>${f.avg_friction} / 100</strong></div>
          <div class="stat-row"><span>Course Corrections</span><strong>${fmtNum(f.corrections)}</strong></div>
          <div class="stat-row"><span>Stall Chains (6+)</span><strong>${fmtNum(f.stall_chains)}</strong></div>
          <div class="stat-row"><span>Tool Errors</span><strong>${fmtNum(f.tool_errors)}</strong></div>
        </div>`;
      })
      .join("");
    document.getElementById("ov-family-compare").innerHTML = famHtml || '<div class="empty-state">No sources synced yet.</div>';

    // 24-hour cadence chart
    drawCadenceChart(data.hourly || []);

    // Domain categories & outcome breakdown
    const cats = data.taxonomy?.categories || [];
    const maxCat = Math.max(1, ...cats.map((c) => c.sessions));
    document.getElementById("ov-categories").innerHTML = cats
      .map((c) => {
        const pct = Math.round((c.sessions / maxCat) * 100);
        return `<div class="proj-row" style="cursor:pointer;" data-jump-cat="${esc(c.category)}">
          <span class="proj-name" title="${esc(c.category)}">${esc(c.category)}</span>
          <div class="bar-track"><div class="bar-fill" style="width:${pct}%"></div></div>
          <span class="mono-dim">${fmtNum(c.sessions)} · f:${c.avg_friction}</span>
        </div>`;
      })
      .join("");

    document.querySelectorAll("[data-jump-cat]").forEach((el) => {
      el.addEventListener("click", () => {
        state.convCategory = el.dataset.jumpCat;
        state.convOffset = 0;
        switchView("conversations");
      });
    });

    const outs = data.taxonomy?.outcomes || [];
    document.getElementById("ov-outcomes").innerHTML = outs
      .map((o) => {
        const cls =
          o.outcome === "Clean Ship"
            ? "tag-strength"
            : o.outcome === "High-Friction / Stalled"
            ? "tag-remove"
            : "tag-watch";
        return `<div class="row-card" data-jump-out="${esc(o.outcome)}">
          <div class="row-top">
            <span class="row-title">${esc(o.outcome)}</span>
            <span class="tag ${cls}">${fmtNum(o.sessions)} sessions · f:${o.avg_friction}</span>
          </div>
        </div>`;
      })
      .join("");

    document.querySelectorAll("[data-jump-out]").forEach((el) => {
      el.addEventListener("click", () => {
        state.convOutcome = el.dataset.jumpOut;
        state.convOffset = 0;
        switchView("conversations");
      });
    });

    // Top priority patterns
    document.getElementById("ov-top-patterns").innerHTML = (data.top_patterns || [])
      .map(
        (p) => `<div class="row-card" data-open-pattern="${esc(p.id)}">
          <div class="row-top">
            <span class="row-title">${esc(p.title)}</span>
            <span class="tag tag-${esc(p.polarity)}">${esc(p.polarity)} · ${fmtNum(p.occurrences)}</span>
          </div>
          <div class="row-sub">${esc(p.suggested_shift)}</div>
        </div>`
      )
      .join("");

    document.querySelectorAll("[data-open-pattern]").forEach((el) => {
      el.addEventListener("click", () => {
        state.selectedPatternId = el.dataset.openPattern;
        switchView("patterns");
      });
    });

    // Projects bar chart
    const projs = data.top_projects || [];
    const maxS = Math.max(1, ...projs.map((p) => p.sessions));
    document.getElementById("ov-projects").innerHTML = projs
      .map((p) => {
        const pct = Math.round((p.sessions / maxS) * 100);
        return `<div class="proj-row">
          <span class="proj-name" title="${esc(p.project)}">${esc(p.project)}</span>
          <div class="bar-track"><div class="bar-fill" style="width:${pct}%"></div></div>
          <span class="mono-dim">${fmtNum(p.sessions)} · f:${p.avg_friction}</span>
        </div>`;
      })
      .join("");
  } catch (e) {
    toast("Failed to load overview: " + e.message);
  }
}

function drawCadenceChart(hourly) {
  const canvas = document.getElementById("cadence-canvas");
  if (!canvas) return;
  const ctx = canvas.getContext("2d");
  const W = canvas.width;
  const H = canvas.height;
  ctx.clearRect(0, 0, W, H);

  const cs = getComputedStyle(document.documentElement);
  const ink3 = cs.getPropertyValue("--ink-3").trim() || "#6e6e85";
  const accent = cs.getPropertyValue("--accent").trim() || "#d4af37";
  const warn = cs.getPropertyValue("--warn").trim() || "#f59e0b";
  const border = cs.getPropertyValue("--border").trim() || "#252534";

  const byHour = Array.from({ length: 24 }, (_, h) => {
    const found = hourly.find((x) => Number(x.hour) === h);
    return found || { hour: h, sessions: 0, avg_friction: 0 };
  });

  const maxSess = Math.max(1, ...byHour.map((x) => x.sessions));
  const padL = 32, padR = 16, padT = 18, padB = 28;
  const plotW = W - padL - padR;
  const plotH = H - padT - padB;
  const barW = plotW / 24;

  // Highlight late-night band (00:00–05:00)
  ctx.fillStyle = state.theme === "dark" ? "rgba(249, 115, 22, 0.11)" : "rgba(194, 65, 12, 0.09)";
  ctx.fillRect(padL, padT, barW * 5, plotH);

  // Baseline grid
  ctx.strokeStyle = border;
  ctx.lineWidth = 1;
  ctx.beginPath();
  ctx.moveTo(padL, padT + plotH);
  ctx.lineTo(W - padR, padT + plotH);
  ctx.stroke();

  // Bars (session volume — distinct late-night orange vs muted daytime gold)
  const nightBar = state.theme === "dark" ? "#f97316" : "#c2410c";
  byHour.forEach((d, i) => {
    const bh = (d.sessions / maxSess) * (plotH - 6);
    const x = padL + i * barW + 3;
    const y = padT + plotH - bh;
    ctx.fillStyle = i < 5 ? nightBar : accent;
    ctx.globalAlpha = i < 5 ? 0.9 : 0.52;
    ctx.fillRect(x, y, Math.max(4, barW - 6), bh);
    ctx.globalAlpha = 1;

    if (i % 3 === 0) {
      ctx.fillStyle = ink3;
      ctx.font = "10px 'JetBrains Mono', monospace";
      ctx.textAlign = "center";
      ctx.fillText(String(i).padStart(2, "0"), x + (barW - 6) / 2, H - 10);
    }
  });

  // Friction line overlay (0..100 scaled to plotH)
  ctx.strokeStyle = state.theme === "dark" ? "#f87171" : "#dc2626";
  ctx.lineWidth = 2;
  ctx.beginPath();
  byHour.forEach((d, i) => {
    const x = padL + i * barW + barW / 2;
    const y = padT + plotH - (Math.min(100, d.avg_friction) / 100) * plotH;
    if (i === 0) ctx.moveTo(x, y);
    else ctx.lineTo(x, y);
  });
  ctx.stroke();
}

/* ---------- VIEW 2: CONTINUITY & LIVE RECALL ---------- */
let lastInjectableBrief = "";

function renderRecallBlock(res) {
  lastInjectableBrief = res.injectable_brief || "";
  const alerts = res.repetition_alerts || [];
  const warns = res.breakage_warnings || [];
  const mems = res.related_memories || [];
  const ideas = res.innovation_ideas || [];

  return `
    <div class="two-col" style="margin-bottom: 14px;">
      <div class="insight-box">
        <h4>Repetition &amp; Habit Alerts (${alerts.length})</h4>
        ${
          alerts.length
            ? alerts.map((a) => `<p style="margin-bottom:6px;"><strong>${esc(a.title)}:</strong> ${esc(a.detail)}</p>`).join("")
            : "<p>No repetitive friction triggers detected for this topic.</p>"
        }
      </div>
      <div class="insight-box">
        <h4>Unfinished / Breakage Warnings (${warns.length})</h4>
        ${
          warns.length
            ? warns
                .map(
                  (w) => `<p style="margin-bottom:6px;"><span class="tag tag-remove">${esc(w.project)}</span> <strong>${esc(w.title)}</strong> — ${esc(w.snippet.slice(0, 120))}</p>`
                )
                .join("")
            : "<p>No open fragile loops matched this scope.</p>"
        }
      </div>
    </div>

    <div class="two-col" style="margin-bottom: 14px;">
      <div>
        <div class="eyebrow" style="margin-bottom:6px;">AUTO-CONNECTED PAST MEMORIES (${mems.length})</div>
        <div class="stack-list">
          ${
            mems.length
              ? mems
                  .map(
                    (m) => `<div class="row-card" data-jump-cont-conv="${esc(m.id)}">
                      <div class="row-top">
                        <span class="tag tag-${esc(m.family)}">${esc(m.family)}:${esc(m.profile)}</span>
                        <span class="mono-dim">${fmtDate(m.started_iso)} · ${esc(m.outcome_status)} · f:${m.friction_score}</span>
                      </div>
                      <div class="row-title" style="margin:4px 0;">${esc(m.title)}</div>
                      <div class="row-sub">${esc((m.preview || "").slice(0, 130))}</div>
                    </div>`
                  )
                  .join("")
              : '<div class="empty-state" style="padding:16px;">No related past threads found.</div>'
          }
        </div>
      </div>
      <div>
        <div class="eyebrow" style="margin-bottom:6px;">RELATED PARKED INNOVATION IDEAS (${ideas.length})</div>
        <div class="stack-list">
          ${
            ideas.length
              ? ideas
                  .map(
                    (i) => `<div class="row-card" data-jump-cont-conv="${esc(i.conversation_id)}">
                      <div class="row-top">
                        <span class="tag tag-strength">${esc(i.project)}</span>
                        <span class="mono-dim">${fmtDate(i.timestamp_iso)}</span>
                      </div>
                      <div class="row-title" style="margin:4px 0;">${esc(i.title)}</div>
                      <div class="row-sub">${esc(i.snippet)}</div>
                    </div>`
                  )
                  .join("")
              : '<div class="empty-state" style="padding:16px;">No parked ideas matched this topic yet.</div>'
          }
        </div>
      </div>
    </div>

    <div class="eyebrow" style="margin-bottom:6px;">READY-TO-INJECT AGENT BRIEF (HERMES / AGY)</div>
    <pre class="code-box" style="max-height:200px;">${esc(lastInjectableBrief)}</pre>
  `;
}

async function runRecallQuery(queryText) {
  const el = document.getElementById("recall-results");
  el.innerHTML = '<div class="empty-state">Cross-linking Hermes &amp; AGY memories…</div>';
  try {
    const res = await api(`/api/continuity/recall?q=${encodeURIComponent(queryText)}&redact=${state.redact ? 1 : 0}`);
    el.innerHTML = renderRecallBlock(res);
    el.querySelectorAll("[data-jump-cont-conv]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedConvId = btn.dataset.jumpContConv;
        switchView("conversations");
      });
    });
  } catch (e) {
    el.innerHTML = `<div class="empty-state">Recall error: ${esc(e.message)}</div>`;
  }
}

async function runPreflightQuery(draftText) {
  const el = document.getElementById("recall-results");
  el.innerHTML = '<div class="empty-state">Running prompt preflight &amp; breakage check…</div>';
  try {
    const res = await api("/api/continuity/preflight", {
      method: "POST",
      body: JSON.stringify({ draft: draftText, redact: state.redact }),
    });
    const scoreCls = res.score >= 85 ? "tag-strength" : res.score >= 65 ? "tag-watch" : "tag-remove";
    el.innerHTML = `
      <div class="card" style="padding:14px; margin-bottom:14px;">
        <div class="row-top" style="margin-bottom:10px;">
          <div>
            <div class="eyebrow">PREFLIGHT LINT RESULT</div>
            <h3>Clarity &amp; Safety Score</h3>
          </div>
          <span class="tag ${scoreCls}">${res.score} / 100</span>
        </div>
        <div class="stack-list" style="margin-bottom:12px;">
          ${(res.checks || [])
            .map(
              (c) => `<div class="evidence-item" style="margin-bottom:4px;">
                <strong>[${esc(c.level.toUpperCase())}] ${esc(c.title)}</strong> — ${esc(c.advice)}
              </div>`
            )
            .join("")}
        </div>
        <div class="row-top" style="margin-bottom:6px;">
          <span class="eyebrow">TIGHTENED PROMPT SUGGESTION</span>
          <button class="btn btn-sm btn-primary" id="btn-copy-tightened" type="button">Copy Tightened Prompt</button>
        </div>
        <pre class="code-box" style="max-height:140px;">${esc(res.tightened_prompt)}</pre>
      </div>
      ${renderRecallBlock(res.recall)}
    `;
    document.getElementById("btn-copy-tightened")?.addEventListener("click", async () => {
      await navigator.clipboard.writeText(res.tightened_prompt);
      toast("Tightened prompt copied");
    });
    el.querySelectorAll("[data-jump-cont-conv]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedConvId = btn.dataset.jumpContConv;
        switchView("conversations");
      });
    });
  } catch (e) {
    el.innerHTML = `<div class="empty-state">Preflight error: ${esc(e.message)}</div>`;
  }
}

async function detectLiveContinuity() {
  const el = document.getElementById("recall-results");
  el.innerHTML = '<div class="empty-state">Inspecting active Hermes &amp; AGY sessions…</div>';
  try {
    const res = await api(`/api/continuity/live?redact=${state.redact ? 1 : 0}`);
    const sessions = res.active_sessions || [];
    if (!sessions.length) {
      el.innerHTML = '<div class="empty-state">No active sessions detected yet. Enter a topic above to run manual recall.</div>';
      return;
    }
    el.innerHTML = sessions
      .map(
        (s) => `<div style="margin-bottom:20px; padding-bottom:16px; border-bottom:1px solid var(--border);">
          <div class="row-top" style="margin-bottom:8px;">
            <span class="tag tag-${esc(s.family)}">LIVE ${esc(s.family.toUpperCase())}</span>
            <span class="mono-dim">${fmtDate(s.modified_at)}</span>
          </div>
          <div class="row-sub" style="margin-bottom:10px;"><strong>Latest prompt:</strong> ${esc(s.latest_prompt)}</div>
          ${renderRecallBlock(s.recall)}
        </div>`
      )
      .join("");
    el.querySelectorAll("[data-jump-cont-conv]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedConvId = btn.dataset.jumpContConv;
        switchView("conversations");
      });
    });
  } catch (e) {
    el.innerHTML = `<div class="empty-state">Live detection error: ${esc(e.message)}</div>`;
  }
}

function updateContinuityCounts(counts = {}) {
  const unfOpen = Number(counts.unfinished_open || 0);
  const innOpen = Number(counts.innovation_open || 0);
  const resolved = Number(counts.resolved || 0);
  const setTxt = (id, val) => {
    const el = document.getElementById(id);
    if (el) el.textContent = fmtNum(val);
  };
  setTxt("cont-unf-cnt", unfOpen);
  setTxt("cont-inn-cnt", innOpen);
  setTxt("cont-hdr-unf", unfOpen);
  setTxt("cont-hdr-inn", innOpen);
  setTxt("cont-resolved-cnt", resolved);
  setTxt("cont-tab-resolved", resolved);
}

async function resolveContinuityItem(itemId, nextStatus, btnEl) {
  const card = btnEl?.closest(".row-card");
  if (btnEl) btnEl.disabled = true;
  try {
    const res = await api("/api/continuity/resolve", {
      method: "POST",
      body: JSON.stringify({ id: Number(itemId), status: nextStatus }),
    });
    const labels = {
      resolved: "Marked resolved",
      promoted: "Promoted idea",
      dismissed: "Item dismissed",
      open: "Reopened item",
    };
    toast(labels[nextStatus] || `Marked as ${nextStatus}`);
    if (card && state.contStatus !== "all" && state.contStatus !== nextStatus) {
      card.remove();
    }
    await loadContinuity();
    return res;
  } catch (e) {
    if (btnEl) btnEl.disabled = false;
    toast("Update failed: " + e.message);
  }
}

async function loadContinuity() {
  try {
    const statusParam = encodeURIComponent(state.contStatus || "open");
    const [unf, inn] = await Promise.all([
      api(`/api/continuity/overview?type=unfinished&status=${statusParam}&redact=${state.redact ? 1 : 0}`),
      api(`/api/continuity/overview?type=innovation&status=${statusParam}&redact=${state.redact ? 1 : 0}`),
    ]);
    updateContinuityCounts(unf.counts || inn.counts || {});

    const statusBadge = (st) => {
      const cls =
        st === "resolved" || st === "promoted"
          ? "tag-strength"
          : st === "dismissed"
          ? "tag-remove"
          : "tag-watch";
      return `<span class="tag ${cls}">${esc(st)}</span>`;
    };

    const renderList = (containerId, items, itemType) => {
      const box = document.getElementById(containerId);
      const isOpenFilter = state.contStatus === "open";
      const emptyMsg = isOpenFilter
        ? "Queue is clear."
        : `No ${esc(state.contStatus)} items in this queue.`;

      box.innerHTML = items.length
        ? items
            .map((it) => {
              const st = it.status || "open";
              const isOpen = st === "open";
              const actions = isOpen
                ? itemType === "unfinished"
                  ? `
                    <button class="btn btn-sm btn-resolve" data-cont-id="${it.id}" data-cont-status="resolved" type="button" aria-label="Mark resolved: ${esc(it.title)}">Mark Resolved</button>
                    <button class="btn btn-sm btn-dismiss" data-cont-id="${it.id}" data-cont-status="dismissed" type="button" aria-label="Dismiss: ${esc(it.title)}">Dismiss</button>
                    <button class="btn btn-sm btn-ghost" data-jump-cont-conv="${esc(it.conversation_id)}" type="button">Thread</button>
                  `
                  : `
                    <button class="btn btn-sm btn-resolve" data-cont-id="${it.id}" data-cont-status="resolved" type="button" aria-label="Mark resolved: ${esc(it.title)}">Mark Resolved</button>
                    <button class="btn btn-sm btn-ghost" data-cont-id="${it.id}" data-cont-status="promoted" type="button" aria-label="Promote: ${esc(it.title)}">Promote</button>
                    <button class="btn btn-sm btn-dismiss" data-cont-id="${it.id}" data-cont-status="dismissed" type="button" aria-label="Dismiss: ${esc(it.title)}">Dismiss</button>
                    <button class="btn btn-sm btn-ghost" data-jump-cont-conv="${esc(it.conversation_id)}" type="button">Thread</button>
                  `
                : `
                  <button class="btn btn-sm btn-ghost" data-cont-id="${it.id}" data-cont-status="open" type="button" aria-label="Reopen: ${esc(it.title)}">Reopen</button>
                  <button class="btn btn-sm btn-ghost" data-jump-cont-conv="${esc(it.conversation_id)}" type="button">Thread</button>
                `;

              return `<div class="row-card" style="cursor:default;" data-cont-card="${it.id}">
                <div class="row-top">
                  <div class="cont-meta">
                    <span class="tag tag-${esc(it.family)}">${esc(it.family)}</span>
                    <span class="tag">${esc(it.project)}</span>
                    ${!isOpen || state.contStatus === "all" ? statusBadge(st) : ""}
                    <span class="mono-dim">${fmtDate(it.timestamp_iso)}</span>
                  </div>
                </div>
                <div class="row-title" style="margin:4px 0;">${esc(it.title)}</div>
                <div class="row-sub">${esc(it.snippet)}</div>
                <div class="cont-actions">${actions}</div>
              </div>`;
            })
            .join("")
        : `<div class="empty-state">${emptyMsg}</div>`;

      box.querySelectorAll("[data-jump-cont-conv]").forEach((btn) => {
        btn.addEventListener("click", () => {
          state.selectedConvId = btn.dataset.jumpContConv;
          switchView("conversations");
        });
      });
      box.querySelectorAll("[data-cont-id]").forEach((btn) => {
        btn.addEventListener("click", () => {
          resolveContinuityItem(btn.dataset.contId, btn.dataset.contStatus, btn);
        });
      });
    };

    renderList("cont-unfinished-list", unf.items || [], "unfinished");
    renderList("cont-innovation-list", inn.items || [], "innovation");
  } catch (e) {
    toast("Failed to load continuity: " + e.message);
  }
}

/* ---------- VIEW 2: PATTERN RADAR ---------- */
async function loadPatterns() {
  try {
    const qs = new URLSearchParams({
      category: state.patCategory,
      status: state.patStatus,
    });
    const data = await api(`/api/patterns?${qs}`);
    const list = data.patterns || [];
    const container = document.getElementById("pattern-list");

    if (!list.length) {
      container.innerHTML = '<div class="empty-state">No patterns match these filters.</div>';
      document.getElementById("pattern-detail").innerHTML = '<div class="empty-state">Adjust filters to inspect patterns.</div>';
      return;
    }

    if (!state.selectedPatternId || !list.some((p) => p.id === state.selectedPatternId)) {
      state.selectedPatternId = list[0].id;
    }

    container.innerHTML = list
      .map(
        (p) => `<div class="row-card ${p.id === state.selectedPatternId ? "selected" : ""}" data-pid="${esc(p.id)}">
          <div class="row-top">
            <span class="row-title">${esc(p.title)}</span>
            <span class="tag tag-${esc(p.polarity)}">${esc(p.polarity)}</span>
          </div>
          <div class="row-sub">${fmtNum(p.occurrences)} hits · ${fmtNum(p.affected_sessions)} sessions · status: <strong>${esc(p.status)}</strong></div>
        </div>`
      )
      .join("");

    container.querySelectorAll("[data-pid]").forEach((el) => {
      el.addEventListener("click", () => {
        state.selectedPatternId = el.dataset.pid;
        container.querySelectorAll(".row-card").forEach((c) => c.classList.toggle("selected", c.dataset.pid === state.selectedPatternId));
        loadPatternDetail(state.selectedPatternId);
      });
    });

    loadPatternDetail(state.selectedPatternId);
  } catch (e) {
    toast("Failed to load patterns: " + e.message);
  }
}

async function loadPatternDetail(pid) {
  const detail = document.getElementById("pattern-detail");
  detail.innerHTML = '<div class="empty-state">Loading pattern evidence…</div>';
  try {
    const data = await api(`/api/patterns/${encodeURIComponent(pid)}?redact=${state.redact ? 1 : 0}`);
    const p = data.pattern;
    const ev = data.evidence || [];

    detail.innerHTML = `
      <div class="row-top" style="margin-bottom:8px;">
        <div>
          <div class="eyebrow">${esc(p.category.toUpperCase())} · IMPACT ${p.impact_score}/100</div>
          <h2>${esc(p.title)}</h2>
        </div>
        <div class="chip-row">
          <span class="tag tag-${esc(p.polarity)}">${esc(p.polarity)}</span>
          <span class="tag">Hermes: ${fmtNum(p.hermes_count)}</span>
          <span class="tag">AGY: ${fmtNum(p.agy_count)}</span>
        </div>
      </div>
      <p class="row-sub" style="margin-bottom:14px;">${esc(p.subtitle)}</p>

      <div class="insight-grid">
        <div class="insight-box"><h4>What Happens</h4><p>${esc(p.what_happens)}</p></div>
        <div class="insight-box"><h4>Why It Matters</h4><p>${esc(p.why_it_matters)}</p></div>
        <div class="insight-box"><h4>Constructive Shift</h4><p>${esc(p.suggested_shift)}</p></div>
      </div>

      <div class="card" style="padding:14px; margin-bottom:16px;">
        <div class="row-top" style="margin-bottom:10px;">
          <strong style="font-size:13px;">Triage &amp; Rule Promotion</strong>
          <div class="chip-row">
            <select id="promote-target" class="select" style="min-height:32px; padding:4px 8px;">
              <option value="MEMORY.md">Target: MEMORY.md</option>
              <option value="USER.md">Target: USER.md</option>
              <option value="HERMES_SOUL">Target: SOUL.md</option>
              <option value="AGY_RULES">Target: AGY Rules</option>
            </select>
            <button class="btn btn-sm btn-primary" id="btn-promote-pat" type="button">Promote to Rule</button>
            <button class="btn btn-sm btn-ghost" data-set-status="watching" type="button">Watch</button>
            <button class="btn btn-sm btn-ghost" data-set-status="dismissed" type="button">Dismiss</button>
          </div>
        </div>
        <pre class="code-box" style="max-height:130px;">${esc(p.rule_template)}</pre>
      </div>

      <div class="eyebrow" style="margin-bottom:8px;">CITED EVIDENCE (${ev.length} EXCERPTS)</div>
      <div>
        ${
          ev.length
            ? ev
                .map(
                  (e) => `<div class="evidence-item">
                    <div class="row-top">
                      <span class="mono-dim">
                        <span class="tag tag-${esc(e.family)}">${esc(e.family)}</span>
                        ${esc(e.role)} · ${fmtDate(e.timestamp_iso)} · <strong>${esc(e.matched_phrase)}</strong>
                      </span>
                      ${
                        e.conversation_id
                          ? `<button class="btn btn-sm btn-ghost" data-jump-conv="${esc(e.conversation_id)}" type="button">Open Thread</button>`
                          : ""
                      }
                    </div>
                    <div class="evidence-quote">${esc(e.snippet)}</div>
                    <div class="mono-dim">${esc(e.conv_title)}</div>
                  </div>`
                )
                .join("")
            : '<div class="empty-state">No excerpts recorded for this pattern.</div>'
        }
      </div>
    `;

    document.getElementById("btn-promote-pat").addEventListener("click", async () => {
      const target_file = document.getElementById("promote-target").value;
      await api(`/api/patterns/${encodeURIComponent(pid)}/promote`, {
        method: "POST",
        body: JSON.stringify({ target_file }),
      });
      toast(`Promoted "${p.title}" to ${target_file}`);
      loadPatterns();
    });

    detail.querySelectorAll("[data-set-status]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/patterns/${encodeURIComponent(pid)}`, {
          method: "PATCH",
          body: JSON.stringify({ status: btn.dataset.setStatus }),
        });
        toast(`Pattern marked as ${btn.dataset.setStatus}`);
        loadPatterns();
      });
    });

    detail.querySelectorAll("[data-jump-conv]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedConvId = btn.dataset.jumpConv;
        switchView("conversations");
      });
    });
  } catch (e) {
    detail.innerHTML = `<div class="empty-state">Error: ${esc(e.message)}</div>`;
  }
}

/* ---------- VIEW 3: WATCHLIST & RECURRING PHRASES ---------- */
async function loadWatchlist() {
  try {
    const [detData, phData] = await Promise.all([
      api(`/api/detectors?redact=${state.redact ? 1 : 0}`),
      api(`/api/phrases?bucket=${encodeURIComponent(state.phraseBucket)}&redact=${state.redact ? 1 : 0}`),
    ]);

    const phrases = phData.phrases || [];
    const phEl = document.getElementById("phrase-list");
    phEl.innerHTML = phrases.length
      ? phrases
          .map(
            (p) => `<div class="row-card" style="cursor:default;">
              <div class="row-top">
                <span class="row-title">"${esc(p.phrase)}"</span>
                <div class="chip-row">
                  <span class="tag">${fmtNum(p.count)}× · ${fmtNum(p.sessions)} sess</span>
                  <button class="btn btn-sm btn-ghost" data-search-phrase="${esc(p.phrase)}" type="button">Search</button>
                  <button class="btn btn-sm btn-ghost" data-watch-phrase="${esc(p.phrase)}" type="button">+ Watch</button>
                </div>
              </div>
              <div class="row-sub">H:${fmtNum(p.hermes_count)} · A:${fmtNum(p.agy_count)} — ${esc(p.sample_snippet)}</div>
            </div>`
          )
          .join("")
      : '<div class="empty-state">No recurring phrases mined yet. Click Sync Histories.</div>';

    phEl.querySelectorAll("[data-search-phrase]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.convQuery = btn.dataset.searchPhrase;
        document.getElementById("conv-search").value = state.convQuery;
        state.convOffset = 0;
        switchView("conversations");
      });
    });

    phEl.querySelectorAll("[data-watch-phrase]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const ph = btn.dataset.watchPhrase;
        document.getElementById("det-name").value = `Recurring: ${ph}`;
        document.getElementById("det-query").value = ph;
        document.getElementById("det-type").value = "phrase";
        document.getElementById("det-scope").value = state.phraseBucket === "user_phrase" ? "user" : "assistant";
        document.getElementById("det-name").focus();
        toast(`Prefilled detector for "${ph}"`);
      });
    });

    const dets = detData.detectors || [];
    const detEl = document.getElementById("detector-list");
    detEl.innerHTML = dets.length
      ? dets
          .map(
            (d) => `<div class="row-card" style="cursor:default;">
              <div class="row-top">
                <div>
                  <span class="row-title">${esc(d.name)}</span>
                  <span class="tag tag-${esc(d.polarity)}" style="margin-left:8px;">${esc(d.polarity)} · ${fmtNum(d.occurrences)} hits</span>
                  <span class="tag">${esc(d.role_scope)} · ${fmtNum(d.affected_sessions)} sess</span>
                </div>
                <div class="chip-row">
                  <button class="btn btn-sm btn-primary" data-prom-det="${d.id}" type="button">Promote to Rule</button>
                  <button class="btn btn-sm btn-ghost" data-del-det="${d.id}" type="button">Delete</button>
                </div>
              </div>
              <div class="row-sub" style="margin:4px 0;">Pattern (<code>${esc(d.match_type)}</code>): <code>${esc(d.query)}</code> · H:${fmtNum(d.hermes_count)} · A:${fmtNum(d.agy_count)}</div>
              ${d.replacement_hint ? `<div class="row-sub"><strong>Shift:</strong> ${esc(d.replacement_hint)}</div>` : ""}
              ${
                (d.evidence || []).length
                  ? `<div style="margin-top:10px;">${d.evidence
                      .slice(0, 3)
                      .map(
                        (e) => `<div class="evidence-item" style="margin-bottom:6px;">
                          <div class="row-top">
                            <span class="mono-dim"><span class="tag tag-${esc(e.family)}">${esc(e.family)}</span> ${esc(e.matched_phrase)} · ${fmtDate(e.timestamp_iso)}</span>
                            <button class="btn btn-sm btn-ghost" data-jump-det-conv="${esc(e.conversation_id)}" type="button">Open Thread</button>
                          </div>
                          <div class="evidence-quote">${esc(e.snippet)}</div>
                        </div>`
                      )
                      .join("")}</div>`
                  : ""
              }
            </div>`
          )
          .join("")
      : '<div class="empty-state">No custom detectors yet. Add one above to scan all 203k+ messages.</div>';

    detEl.querySelectorAll("[data-prom-det]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/detectors/${btn.dataset.promDet}/promote`, {
          method: "POST",
          body: JSON.stringify({ target_file: "MEMORY.md" }),
        });
        toast("Detector promoted to MEMORY.md standing rule");
      });
    });

    detEl.querySelectorAll("[data-del-det]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/detectors/${btn.dataset.delDet}`, { method: "DELETE" });
        toast("Detector removed");
        loadWatchlist();
      });
    });

    detEl.querySelectorAll("[data-jump-det-conv]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedConvId = btn.dataset.jumpDetConv;
        switchView("conversations");
      });
    });
  } catch (e) {
    toast("Failed to load watchlist: " + e.message);
  }
}

async function previewMemoryDiff() {
  const target = document.getElementById("sync-target").value;
  try {
    const res = await api(`/api/memory-sync/preview?target=${encodeURIComponent(target)}`);
    document.getElementById("memory-diff-preview").textContent = res.diff || "No changes.";
    const bk = await api("/api/memory-sync/backups");
    const bEl = document.getElementById("memory-backups");
    bEl.innerHTML = (bk.backups || []).length
      ? `<span class="mono-dim">Backups:</span>` +
        bk.backups
          .slice(0, 4)
          .map(
            (b) => `<button class="btn btn-sm btn-ghost" data-rollback="${esc(b.name)}" type="button">Rollback ${esc(b.name)}</button>`
          )
          .join("")
      : "";
    bEl.querySelectorAll("[data-rollback]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const r = await api("/api/memory-sync/rollback", {
          method: "POST",
          body: JSON.stringify({ backup: btn.dataset.rollback }),
        });
        toast(`Rolled back ${r.target_file} from ${r.from_backup}`);
        previewMemoryDiff();
      });
    });
  } catch (e) {
    toast("Diff preview error: " + e.message);
  }
}

/* ---------- VIEW 3: CONVERSATIONS ---------- */
async function loadConversations() {
  try {
    const qs = new URLSearchParams({
      q: state.convQuery,
      family: state.convFamily,
      project: state.convProject,
      category: state.convCategory,
      outcome: state.convOutcome,
      sort: state.convSort,
      limit: state.convLimit,
      offset: state.convOffset,
      redact: state.redact ? 1 : 0,
    });
    const data = await api(`/api/conversations?${qs}`);

    // Populate dropdown filters once
    const projSel = document.getElementById("conv-project");
    if (projSel.options.length <= 1 && data.filters?.projects) {
      data.filters.projects.forEach((pr) => {
        const o = document.createElement("option");
        o.value = pr;
        o.textContent = pr;
        projSel.appendChild(o);
      });
    }
    projSel.value = state.convProject;

    const catSel = document.getElementById("conv-category");
    if (catSel.options.length <= 1 && data.filters?.categories) {
      data.filters.categories.forEach((ct) => {
        const o = document.createElement("option");
        o.value = ct;
        o.textContent = ct;
        catSel.appendChild(o);
      });
    }
    catSel.value = state.convCategory;

    const outSel = document.getElementById("conv-outcome");
    if (outSel.options.length <= 1 && data.filters?.outcomes) {
      data.filters.outcomes.forEach((ot) => {
        const o = document.createElement("option");
        o.value = ot;
        o.textContent = ot;
        outSel.appendChild(o);
      });
    }
    outSel.value = state.convOutcome;

    document.getElementById("conv-meta").textContent =
      `Showing ${data.conversations.length} of ${fmtNum(data.total)} conversations`;

    const listEl = document.getElementById("conv-list");
    listEl.innerHTML = data.conversations.length
      ? data.conversations
          .map(
            (c) => `<div class="row-card ${c.id === state.selectedConvId ? "selected" : ""}" data-cid="${esc(c.id)}">
              <div class="row-top">
                <span class="tag tag-${esc(c.family)}">${esc(c.family)}:${esc(c.profile)}</span>
                <span class="mono-dim">${fmtDate(c.started_iso)} · f:${c.friction_score}</span>
              </div>
              <div class="row-title" style="margin:4px 0;">${esc(c.title || "Untitled session")}</div>
              <div class="row-sub">${esc(c.primary_category || "General")} · ${esc(c.outcome_status || "")} · ${fmtNum(c.user_turns)}u/${fmtNum(c.assistant_turns)}a</div>
            </div>`
          )
          .join("")
      : '<div class="empty-state">No conversations match your query.</div>';

    listEl.querySelectorAll("[data-cid]").forEach((el) => {
      el.addEventListener("click", () => {
        state.selectedConvId = el.dataset.cid;
        listEl.querySelectorAll(".row-card").forEach((c) => c.classList.toggle("selected", c.dataset.cid === state.selectedConvId));
        loadConversationDetail(state.selectedConvId);
      });
    });

    // Pager
    const hasPrev = state.convOffset > 0;
    const hasNext = state.convOffset + state.convLimit < data.total;
    document.getElementById("conv-pager").innerHTML = `
      <button class="btn btn-sm btn-ghost" id="pg-prev" ${hasPrev ? "" : "disabled"}>Previous</button>
      <span class="mono-dim">${state.convOffset + 1}–${Math.min(data.total, state.convOffset + state.convLimit)} / ${fmtNum(data.total)}</span>
      <button class="btn btn-sm btn-ghost" id="pg-next" ${hasNext ? "" : "disabled"}>Next</button>
    `;
    document.getElementById("pg-prev")?.addEventListener("click", () => {
      state.convOffset = Math.max(0, state.convOffset - state.convLimit);
      loadConversations();
    });
    document.getElementById("pg-next")?.addEventListener("click", () => {
      state.convOffset += state.convLimit;
      loadConversations();
    });

    if (state.selectedConvId) {
      loadConversationDetail(state.selectedConvId);
    } else if (data.conversations.length) {
      state.selectedConvId = data.conversations[0].id;
      loadConversationDetail(state.selectedConvId);
    }
  } catch (e) {
    toast("Failed to load conversations: " + e.message);
  }
}

async function loadConversationDetail(cid) {
  const detail = document.getElementById("conv-detail");
  detail.innerHTML = '<div class="empty-state">Loading thread…</div>';
  try {
    const data = await api(
      `/api/conversations/${encodeURIComponent(cid)}?redact=${state.redact ? 1 : 0}&tools=${state.showTools ? 1 : 0}`
    );
    const c = data.conversation;
    const msgs = data.messages || [];
    const anns = data.annotations || [];

    detail.innerHTML = `
      <div class="row-top" style="margin-bottom:10px;">
        <div>
          <div class="eyebrow">${esc(c.family.toUpperCase())} · ${esc(c.profile)} · ${esc(c.project)}</div>
          <h2>${esc(c.title)}</h2>
        </div>
        <button class="btn btn-sm btn-ghost" id="btn-toggle-tools" type="button">
          ${state.showTools ? "Hide Tool Output" : "Show Tool Output"}
        </button>
      </div>
      <div class="chip-row" style="margin-bottom:14px;">
        <span class="tag">Started: ${fmtDate(c.started_iso)}</span>
        <span class="tag">Friction: ${c.friction_score}/100</span>
        <span class="tag">Redirects: ${c.correction_count}</span>
        <span class="tag">Stalls: ${c.stall_chains}</span>
        ${c.model ? `<span class="tag">${esc(c.model)}</span>` : ""}
      </div>

      <form id="ann-form" class="search-bar" style="margin-bottom:16px;">
        <input type="text" id="ann-note" class="input" placeholder="Add a personal reflection or takeaway on this thread…" required />
        <button class="btn btn-sm btn-primary" type="submit">Save Note</button>
      </form>
      ${
        anns.length
          ? `<div style="margin-bottom:16px;">${anns
              .map(
                (a) => `<div class="evidence-item"><div class="mono-dim">${esc(a.label)} · ${fmtDate(a.created_at)}</div><div class="evidence-quote">${esc(a.note)}</div></div>`
              )
              .join("")}</div>`
          : ""
      }

      <div>
        ${msgs
          .map((m) => {
            let flags = [];
            try { flags = JSON.parse(m.flags_json || "[]"); } catch {}
            return `<div class="msg-bubble msg-${esc(m.role)}">
              <div class="msg-head">
                <span><strong>${esc(m.role.toUpperCase())}</strong> ${m.tool_name ? `(${esc(m.tool_name)})` : ""} · ${fmtDate(m.timestamp_iso)}</span>
                <span class="chip-row">${flags.map((f) => `<span class="tag tag-friction">${esc(f)}</span>`).join("")}</span>
              </div>
              <div class="msg-body">${esc(m.content || m.tool_calls_summary || "")}</div>
            </div>`;
          })
          .join("")}
      </div>
    `;

    document.getElementById("btn-toggle-tools").addEventListener("click", () => {
      state.showTools = !state.showTools;
      loadConversationDetail(cid);
    });

    document.getElementById("ann-form").addEventListener("submit", async (e) => {
      e.preventDefault();
      const note = document.getElementById("ann-note").value.trim();
      if (!note) return;
      await api(`/api/conversations/${encodeURIComponent(cid)}/annotations`, {
        method: "POST",
        body: JSON.stringify({ note, label: "reflection" }),
      });
      toast("Reflection saved to vault");
      loadConversationDetail(cid);
    });
  } catch (e) {
    detail.innerHTML = `<div class="empty-state">Error: ${esc(e.message)}</div>`;
  }
}

/* ---------- VIEW 4: RULES & HYGIENE ---------- */
async function loadRules() {
  try {
    const [data, md] = await Promise.all([
      api("/api/rules"),
      api("/api/export/rules?format=markdown"),
    ]);
    const rules = data.rules || [];
    document.getElementById("rules-count").textContent = String(rules.length);
    document.getElementById("rules-md-preview").textContent = md;

    const list = document.getElementById("rules-list");
    list.innerHTML = rules.length
      ? rules
          .map(
            (r) => `<div class="row-card" style="cursor:default;">
              <div class="row-top">
                <div>
                  <span class="row-title">${esc(r.title)}</span>
                  <span class="tag" style="margin-left:8px;">${esc(r.target_file)}</span>
                  <span class="tag">${esc(r.scope)}</span>
                </div>
                <div class="chip-row">
                  <button class="btn btn-sm btn-ghost" data-toggle-rule="${r.id}" data-enabled="${r.enabled}" type="button">
                    ${r.enabled ? "Enabled" : "Disabled"}
                  </button>
                  <button class="btn btn-sm btn-ghost" data-del-rule="${r.id}" type="button">Delete</button>
                </div>
              </div>
              ${r.remove_phrase ? `<div class="row-sub"><strong>Remove:</strong> ${esc(r.remove_phrase)}</div>` : ""}
              ${r.replace_with ? `<div class="row-sub"><strong>Shift:</strong> ${esc(r.replace_with)}</div>` : ""}
              <pre class="code-box" style="margin-top:8px; max-height:110px;">${esc(r.directive)}</pre>
            </div>`
          )
          .join("")
      : '<div class="empty-state">No standing rules yet. Promote patterns from Pattern Radar or add one above.</div>';

    list.querySelectorAll("[data-toggle-rule]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const next = Number(btn.dataset.enabled) ? 0 : 1;
        await api(`/api/rules/${btn.dataset.toggleRule}`, {
          method: "PATCH",
          body: JSON.stringify({ enabled: next }),
        });
        loadRules();
      });
    });

    list.querySelectorAll("[data-del-rule]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        await api(`/api/rules/${btn.dataset.delRule}`, { method: "DELETE" });
        toast("Rule removed");
        loadRules();
      });
    });
  } catch (e) {
    toast("Failed to load rules: " + e.message);
  }
}

/* ---------- VIEW 5: SOURCES & SNAPSHOTS ---------- */
async function loadSources() {
  try {
    const data = await api("/api/sources");
    document.getElementById("sources-table").innerHTML = (data.sources || [])
      .map(
        (s) => `<div class="row-card" style="cursor:default;">
          <div class="row-top">
            <span class="row-title">${esc(s.label)}</span>
            <span class="tag tag-${esc(s.family)}">${fmtNum(s.conversations_count)} convs · ${fmtNum(s.messages_count)} msgs</span>
          </div>
          <div class="mono-dim">${esc(s.path)}</div>
        </div>`
      )
      .join("");

    document.getElementById("memory-snapshots").innerHTML = (data.memory_snapshots || [])
      .map(
        (sn) => `<div class="card" style="padding:14px;">
          <div class="row-top" style="margin-bottom:8px;">
            <strong>${esc(sn.source_label)}</strong>
            <span class="mono-dim">${fmtDate(sn.captured_at)}</span>
          </div>
          <pre class="code-box" style="max-height:240px;">${esc(sn.content)}</pre>
        </div>`
      )
      .join("");
  } catch (e) {
    toast("Failed to load sources: " + e.message);
  }
}

/* ---------- VIEW 8: PLAYBOOK & MODEL MATRIX ---------- */
async function loadPlaybook() {
  try {
    const [pb, mx] = await Promise.all([
      api(`/api/playbook?redact=${state.redact ? 1 : 0}`),
      api("/api/analytics/models"),
    ]);

    const models = mx.by_model || [];
    document.getElementById("pb-model-matrix").innerHTML = models.length
      ? models
          .slice(0, 16)
          .map(
            (m) => `<div class="row-card" style="cursor:default;">
              <div class="row-top">
                <span class="row-title" style="font-family:var(--font-mono); font-size:12px;">${esc(m.model)}</span>
                <span class="tag ${m.avg_friction <= 10 ? "tag-strength" : m.avg_friction >= 30 ? "tag-remove" : "tag-watch"}">f:${m.avg_friction} · ${m.clean_ship_pct}% clean</span>
              </div>
              <div class="row-sub">${fmtNum(m.sessions)} sess · ${esc(m.family)} · avg stalls ${m.avg_stalls} · top: ${esc(m.top_category)}</div>
            </div>`
          )
          .join("")
      : '<div class="empty-state">No model telemetry available.</div>';

    const winners = mx.domain_best_model || [];
    document.getElementById("pb-domain-winners").innerHTML = winners.length
      ? winners
          .map(
            (w) => `<div class="row-card" style="cursor:default;">
              <div class="row-top">
                <span class="row-title">${esc(w.category)}</span>
                <span class="tag tag-strength">f:${w.avg_friction} · ${w.clean_ship_pct}% clean</span>
              </div>
              <div class="row-sub">Best fit: <code>${esc(w.best_model)}</code> (${fmtNum(w.sessions)} sessions)</div>
            </div>`
          )
          .join("")
      : '<div class="empty-state">Not enough sessions per domain yet.</div>';

    const gold = pb.golden_prompts || [];
    document.getElementById("pb-golden-cnt").textContent = String(gold.length);
    document.getElementById("pb-golden-list").innerHTML = gold
      .map(
        (g, idx) => `<div class="row-card" style="cursor:default;">
          <div class="row-top">
            <div>
              <span class="tag tag-strength">${esc(g.category)}</span>
              <span class="tag tag-${esc(g.family)}">${esc(g.family)}</span>
            </div>
            <div class="chip-row">
              <button class="btn btn-sm btn-ghost" data-copy-gold="${idx}" type="button">Copy</button>
              <button class="btn btn-sm btn-ghost" data-jump-pb="${esc(g.conversation_id)}" type="button">Thread</button>
            </div>
          </div>
          <div class="evidence-quote">${esc(g.prompt_text)}</div>
          <div class="row-sub"><strong>Why it worked:</strong> ${esc(g.why_it_worked)}</div>
        </div>`
      )
      .join("");

    document.querySelectorAll("[data-copy-gold]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        const g = gold[Number(btn.dataset.copyGold)];
        if (g) {
          await navigator.clipboard.writeText(g.prompt_text);
          toast("Golden prompt copied");
        }
      });
    });

    const pms = pb.post_mortems || [];
    document.getElementById("pb-pm-cnt").textContent = String(pms.length);
    document.getElementById("pb-postmortem-list").innerHTML = pms
      .map(
        (p) => `<div class="row-card" style="cursor:default;">
          <div class="row-top">
            <div>
              <span class="tag tag-remove">f:${p.friction_score} · ${p.stall_chains} stalls</span>
              <span class="tag">${esc(p.category)}</span>
            </div>
            <button class="btn btn-sm btn-ghost" data-jump-pb="${esc(p.conversation_id)}" type="button">Thread</button>
          </div>
          <div class="row-title" style="margin:4px 0;">${esc(p.title)}</div>
          <div class="row-sub" style="margin-bottom:4px;"><strong>Lesson:</strong> ${esc(p.lesson_learned)}</div>
          <div class="mono-dim">${esc((p.turning_point_snippet || "").slice(0, 160))}</div>
        </div>`
      )
      .join("");

    document.querySelectorAll("[data-jump-pb]").forEach((btn) => {
      btn.addEventListener("click", () => {
        state.selectedConvId = btn.dataset.jumpPb;
        switchView("conversations");
      });
    });
  } catch (e) {
    toast("Failed to load playbook: " + e.message);
  }
}

/* ---------- SYNC TRIGGER ---------- */
async function triggerSync() {
  try {
    const res = await api("/api/sync", { method: "POST" });
    toast(res.status === "already_running" ? "Sync already running…" : "Re-syncing Hermes + AGY histories in background…");
    const poll = setInterval(async () => {
      const h = await api("/health");
      if (!h.sync_running) {
        clearInterval(poll);
        toast(`Sync complete: ${fmtNum(h.conversations)} convs · ${fmtNum(h.messages)} msgs`);
        switchView(state.view);
      }
    }, 3000);
  } catch (e) {
    toast("Sync error: " + e.message);
  }
}

/* ---------- WIRE EVENTS ---------- */
document.addEventListener("DOMContentLoaded", () => {
  applyTheme();
  applyRedactUI();

  document.querySelectorAll(".nav-item").forEach((b) => {
    b.addEventListener("click", () => switchView(b.dataset.view));
    const n = ARCHIVE_VIEWS.indexOf(b.dataset.view) + 1;
    if (n > 0) b.setAttribute("title", `Keyboard shortcut: press ${n}`);
  });
  document.addEventListener("keydown", handleViewHotkey);
  document.querySelectorAll("[data-jump]").forEach((b) => {
    b.addEventListener("click", () => switchView(b.dataset.jump));
  });

  document.getElementById("btn-theme").addEventListener("click", () => {
    state.theme = state.theme === "dark" ? "light" : "dark";
    applyTheme();
  });

  document.getElementById("btn-redact").addEventListener("click", () => {
    state.redact = !state.redact;
    applyRedactUI();
    toast(state.redact ? "Secret redaction enabled" : "Showing raw unredacted content");
    if (state.view === "patterns" && state.selectedPatternId) loadPatternDetail(state.selectedPatternId);
    if (state.view === "conversations" && state.selectedConvId) loadConversationDetail(state.selectedConvId);
  });

  document.getElementById("btn-sync").addEventListener("click", triggerSync);
  document.getElementById("btn-sync-sources").addEventListener("click", triggerSync);
  document.getElementById("btn-share-view").addEventListener("click", copyViewLink);
  var __bootView = applyViewFromURL();

  // Pattern filter chips
  document.getElementById("pat-cat-chips").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-cat]");
    if (!btn) return;
    state.patCategory = btn.dataset.cat;
    document.querySelectorAll("#pat-cat-chips .chip").forEach((c) => c.classList.toggle("active", c === btn));
    loadPatterns();
  });
  document.getElementById("pat-status-chips").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-status]");
    if (!btn) return;
    state.patStatus = btn.dataset.status;
    document.querySelectorAll("#pat-status-chips .chip").forEach((c) => c.classList.toggle("active", c === btn));
    loadPatterns();
  });

  // Conversation search
  const runConvSearch = () => {
    state.convQuery = document.getElementById("conv-search").value.trim();
    state.convFamily = document.getElementById("conv-family").value;
    state.convProject = document.getElementById("conv-project").value;
    state.convCategory = document.getElementById("conv-category").value;
    state.convOutcome = document.getElementById("conv-outcome").value;
    state.convSort = document.getElementById("conv-sort").value;
    state.convOffset = 0;
    loadConversations();
  };
  document.getElementById("btn-conv-search").addEventListener("click", runConvSearch);
  document.getElementById("conv-search").addEventListener("keydown", (e) => {
    if (e.key === "Enter") runConvSearch();
  });
  ["conv-family", "conv-project", "conv-category", "conv-outcome", "conv-sort"].forEach((id) => {
    document.getElementById(id).addEventListener("change", runConvSearch);
  });

  // Custom rule form
  document.getElementById("rule-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    await api("/api/rules", {
      method: "POST",
      body: JSON.stringify({
        title: document.getElementById("rule-title").value.trim(),
        target_file: document.getElementById("rule-target").value,
        scope: document.getElementById("rule-scope").value,
        remove_phrase: document.getElementById("rule-remove").value.trim(),
        replace_with: document.getElementById("rule-replace").value.trim(),
        directive: document.getElementById("rule-directive").value.trim(),
      }),
    });
    e.target.reset();
    toast("Standing rule saved");
    loadRules();
  });

  document.getElementById("btn-seed-rules").addEventListener("click", async () => {
    const res = await api("/api/rules/seed-recommended", { method: "POST", body: "{}" });
    toast(res.added ? `Added ${res.added} recommended starter rules` : "All recommended starter rules are already present");
    loadRules();
  });

  document.getElementById("btn-copy-rules").addEventListener("click", async () => {
    const md = document.getElementById("rules-md-preview").textContent;
    await navigator.clipboard.writeText(md);
    toast("WORKFLOW_RULES.md copied to clipboard");
  });

  document.getElementById("btn-copy-sol").addEventListener("click", async () => {
    await navigator.clipboard.writeText(SOLANA_TIP);
    toast("Solana tip address copied");
  });

  // Watchlist & Phrases controls
  document.getElementById("phrase-bucket-chips").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-bucket]");
    if (!btn) return;
    state.phraseBucket = btn.dataset.bucket;
    document.querySelectorAll("#phrase-bucket-chips .chip").forEach((c) => c.classList.toggle("active", c === btn));
    loadWatchlist();
  });

  document.getElementById("detector-form").addEventListener("submit", async (e) => {
    e.preventDefault();
    toast("Scanning 203k+ messages for new detector…");
    await api("/api/detectors", {
      method: "POST",
      body: JSON.stringify({
        name: document.getElementById("det-name").value.trim(),
        role_scope: document.getElementById("det-scope").value,
        query: document.getElementById("det-query").value.trim(),
        match_type: document.getElementById("det-type").value,
        polarity: document.getElementById("det-polarity").value,
        replacement_hint: document.getElementById("det-hint").value.trim(),
      }),
    });
    e.target.reset();
    toast("Custom detector scanned & saved");
    loadWatchlist();
  });

  // Continuity & Live Recall controls
  document.getElementById("btn-run-recall").addEventListener("click", () => {
    const q = document.getElementById("recall-input").value.trim();
    if (!q) return toast("Enter a topic or repo to recall");
    runRecallQuery(q);
  });
  document.getElementById("btn-run-preflight").addEventListener("click", () => {
    const q = document.getElementById("recall-input").value.trim();
    if (!q) return toast("Paste a draft prompt to preflight");
    runPreflightQuery(q);
  });
  document.getElementById("recall-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      const q = e.target.value.trim();
      if (q) runRecallQuery(q);
    }
  });
  document.getElementById("btn-detect-live").addEventListener("click", detectLiveContinuity);
  document.getElementById("cont-status-chips").addEventListener("click", (e) => {
    const btn = e.target.closest("[data-cont-filter]");
    if (!btn) return;
    state.contStatus = btn.dataset.contFilter;
    document.querySelectorAll("#cont-status-chips .chip").forEach((c) => c.classList.toggle("active", c === btn));
    loadContinuity();
  });
  document.getElementById("btn-copy-brief").addEventListener("click", async () => {
    if (!lastInjectableBrief) return toast("Run Recall or Detect Active first");
    await navigator.clipboard.writeText(lastInjectableBrief);
    toast("Injectable continuity brief copied");
  });

  // Safe Hermes Memory Sync
  document.getElementById("btn-preview-diff").addEventListener("click", previewMemoryDiff);
  document.getElementById("sync-target").addEventListener("change", previewMemoryDiff);
  document.getElementById("btn-apply-memory").addEventListener("click", async () => {
    const target_file = document.getElementById("sync-target").value;
    const res = await api("/api/memory-sync/apply", {
      method: "POST",
      body: JSON.stringify({ target_file }),
    });
    toast(res.message || "Applied rules safely with backup");
    previewMemoryDiff();
  });

  if (!__bootView || __bootView === "overview") loadOverview();
});
