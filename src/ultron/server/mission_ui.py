# ruff: noqa: E501 - the HTML template is deliberately readable as one line per tag.
"""A small local web interface for the mission control plane.

The page is one static document served by the existing API process. It adds no
new endpoint and no new authority: every button calls the documented JSON API on
the same origin, which already binds to localhost. No external resource is
loaded, so the page works offline and leaks nothing to a third party.
"""

from __future__ import annotations

MISSION_UI_HTML = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>OpenUltron</title>
<style>
  :root { color-scheme: light dark; --bg:#0f1115; --panel:#171a21; --line:#2a2f3a;
          --text:#e8eaf0; --muted:#9aa3b2; --accent:#6ea8fe; --ok:#4ade80;
          --bad:#f87171; --warn:#fbbf24; }
  * { box-sizing: border-box; }
  body { margin:0; font:15px/1.45 system-ui, -apple-system, Segoe UI, sans-serif;
         background:var(--bg); color:var(--text); }
  header { padding:14px 16px; border-bottom:1px solid var(--line);
           display:flex; gap:12px; align-items:baseline; flex-wrap:wrap; }
  header h1 { font-size:18px; margin:0; letter-spacing:.2px; }
  header small { color:var(--muted); }
  main { display:grid; gap:14px; padding:14px; grid-template-columns:1fr; }
  section { background:var(--panel); border:1px solid var(--line); border-radius:10px;
            padding:12px; }
  h2 { font-size:14px; text-transform:uppercase; letter-spacing:.08em;
       color:var(--muted); margin:0 0 10px; }
  label { display:block; font-size:13px; color:var(--muted); margin:8px 0 3px; }
  input, textarea { width:100%; padding:9px; border-radius:8px; border:1px solid var(--line);
                    background:var(--bg); color:var(--text); font:inherit; }
  textarea { min-height:64px; resize:vertical; }
  button { padding:7px 11px; border-radius:8px; border:1px solid var(--line);
           background:var(--bg); color:var(--text); font:inherit; cursor:pointer; }
  button.primary { background:var(--accent); color:#0b1020; border-color:var(--accent);
                   font-weight:600; }
  button:disabled { opacity:.5; cursor:not-allowed; }
  .row { display:flex; gap:8px; flex-wrap:wrap; align-items:center; }
  .missions { list-style:none; margin:0; padding:0; display:grid; gap:8px; }
  .mission { width:100%; text-align:left; display:grid; grid-template-columns:1fr auto;
             gap:6px; }
  .mission .goal { font-weight:600; }
  .muted { color:var(--muted); font-size:12.5px; overflow-wrap:anywhere; }
  .badge { font-size:11.5px; padding:2px 7px; border-radius:999px;
           border:1px solid var(--line); color:var(--muted); white-space:nowrap; }
  .badge.accepted { color:var(--ok); border-color:var(--ok); }
  .badge.failed, .badge.rejected, .badge.cancelled { color:var(--bad); border-color:var(--bad); }
  .badge.running, .badge.scheduled, .badge.planning, .badge.implementation_complete,
  .badge.integration_pending, .badge.review_pending, .badge.acceptance_pending,
  .badge.revision_required { color:var(--warn); border-color:var(--warn); }
  table { width:100%; border-collapse:collapse; font-size:13px; }
  th, td { text-align:left; padding:5px 6px; border-bottom:1px solid var(--line);
           vertical-align:top; overflow-wrap:anywhere; }
  th { color:var(--muted); font-weight:500; }
  pre { white-space:pre-wrap; overflow-wrap:anywhere; margin:0; font-size:12px;
        color:var(--muted); max-height:220px; overflow:auto; }
  .empty { color:var(--muted); font-size:13px; }
  .error { color:var(--bad); font-size:13px; margin-top:8px; }
  @media (min-width: 900px) {
    main { grid-template-columns: 360px 1fr; align-items:start; }
    .new-mission { grid-column: 1 / -1; }
  }
</style>
</head>
<body>
<header>
  <h1>OpenUltron</h1>
  <small>Local mission control. This page has no login and must stay bound to 127.0.0.1.</small>
</header>
<main>
  <section class="new-mission" id="new-section">
    <h2>New mission</h2>
    <form id="new-mission">
      <label for="goal">Goal</label>
      <input id="goal" name="goal" required maxlength="4000" placeholder="Add a greeting file">
      <label for="project">Project path (Git repository inside the allowed root)</label>
      <input id="project" name="project" placeholder="C:/work/my-project">
      <label for="plan">Plan, one step per line</label>
      <textarea id="plan" name="plan" placeholder="Add greet.txt"></textarea>
      <label for="criteria">Acceptance criteria, one per line</label>
      <textarea id="criteria" name="criteria" placeholder="greet.txt exists"></textarea>
      <div class="row" style="margin-top:10px">
        <button class="primary" type="submit">Create mission</button>
        <span class="muted" id="form-note"></span>
      </div>
    </form>
  </section>

  <section>
    <h2>Missions</h2>
    <ul class="missions" id="missions"><li class="empty">Loading…</li></ul>
  </section>

  <section id="detail">
    <h2>Mission detail</h2>
    <p class="empty">Select a mission.</p>
  </section>
</main>
<script>
const $ = (id) => document.getElementById(id);
const escapeHtml = (value) => String(value ?? "").replace(/[&<>"']/g, (ch) => (
  {"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[ch]));
let selected = "";

async function api(path, options) {
  const response = await fetch(path, {
    headers: {"Content-Type": "application/json"},
    ...options,
  });
  let body = {};
  try { body = await response.json(); } catch (_) { body = {}; }
  if (!response.ok) throw new Error(body.detail || `HTTP ${response.status}`);
  return body;
}

function badge(state) {
  return `<span class="badge ${escapeHtml(state)}">${escapeHtml(state)}</span>`;
}

async function loadMissions() {
  try {
    const body = await api("/api/missions?limit=50");
    const list = $("missions");
    if (!body.missions.length) {
      list.innerHTML = '<li class="empty">No missions yet.</li>';
      return;
    }
    list.innerHTML = body.missions.map((mission) => `
      <li><button class="mission" data-id="${escapeHtml(mission.mission_id)}">
        <span>
          <span class="goal">${escapeHtml(mission.goal)}</span>
          <div class="muted">${escapeHtml(mission.mission_id)} · ${escapeHtml(mission.project_path || "no project")}</div>
        </span>
        ${badge(mission.state)}
      </button></li>`).join("");
  } catch (error) {
    $("missions").innerHTML = `<li class="error">${escapeHtml(error.message)}</li>`;
  }
}

function controls(mission) {
  const id = encodeURIComponent(mission.mission_id);
  const buttons = [];
  if (mission.state === "awaiting_user_approval") {
    buttons.push(["approve", "Approve", "primary"], ["reject", "Reject", ""]);
  }
  if (mission.state === "paused" || mission.state.startsWith("blocked")) {
    buttons.push(["resume", "Resume", "primary"]);
  } else if (["accepted", "cancelled", "rejected", "failed"].indexOf(mission.state) < 0) {
    buttons.push(["pause", "Pause", ""]);
  }
  if (["accepted", "cancelled", "rejected"].indexOf(mission.state) < 0) {
    buttons.push(["cancel", "Cancel", ""]);
  }
  return `<div class="row">${buttons.map(([action, label, css]) =>
    `<button class="${css}" data-action="${action}" data-id="${escapeHtml(mission.mission_id)}">${label}</button>`
  ).join("")}<button data-refresh="1">Refresh</button></div>`;
}

async function loadDetail(id) {
  selected = id;
  try {
    const body = await api(`/api/missions/${encodeURIComponent(id)}`);
    const mission = body.mission;
    const tasks = (body.tasks || []).map((task) => `
      <tr><td>${escapeHtml(task.task_id)}</td><td>${escapeHtml(task.title)}</td>
      <td>${escapeHtml(task.state)}</td></tr>`).join("");
    const changes = (body.changes || []).map((change) => `
      <tr><td>${escapeHtml(change.change_id)}</td><td>${escapeHtml(change.status)}</td>
      <td class="muted">${escapeHtml(change.integration_revision || "")}</td></tr>`).join("");
    const audit = (body.audit || []).slice(0, 30).map((event) => `
      <div class="muted">${escapeHtml(event.event_type || event.type)} · ${escapeHtml(event.message || "")}</div>`).join("");
    $("detail").innerHTML = `
      <h2>Mission detail</h2>
      <div class="row" style="margin-bottom:8px">
        ${badge(mission.state)}
        <strong>${escapeHtml(mission.goal)}</strong>
      </div>
      <div class="muted">${escapeHtml(mission.mission_id)} · project ${escapeHtml(mission.project_path || "none")}</div>
      ${mission.blocked_reason ? `<p class="error">${escapeHtml(mission.blocked_reason)}</p>` : ""}
      <div style="margin:10px 0">${controls(mission)}</div>
      <h2>Tasks</h2>
      ${tasks ? `<table><tr><th>ID</th><th>Title</th><th>State</th></tr>${tasks}</table>`
              : '<p class="empty">No tasks.</p>'}
      <h2>Changes</h2>
      ${changes ? `<table><tr><th>ID</th><th>Status</th><th>Revision</th></tr>${changes}</table>`
                : '<p class="empty">No changes submitted.</p>'}
      <h2>Recent audit</h2>
      ${audit || '<p class="empty">No events.</p>'}`;
  } catch (error) {
    $("detail").innerHTML = `<h2>Mission detail</h2><p class="error">${escapeHtml(error.message)}</p>`;
  }
}

document.addEventListener("click", async (event) => {
  const target = event.target.closest("button");
  if (!target) return;
  if (target.dataset.id && !target.dataset.action) {
    loadDetail(target.dataset.id);
    return;
  }
  if (target.dataset.refresh) {
    loadMissions();
    if (selected) loadDetail(selected);
    return;
  }
  const action = target.dataset.action;
  const id = target.dataset.id;
  if (!action || !id) return;
  if (action === "cancel" && !confirm("Cancel this mission?")) return;
  if (action === "reject" && !confirm("Reject this mission?")) return;
  target.disabled = true;
  try {
    await api(`/api/missions/${encodeURIComponent(id)}/${action}`, {method: "POST"});
  } catch (error) {
    alert(error.message);
  }
  target.disabled = false;
  loadMissions();
  loadDetail(id);
});

$("new-mission").addEventListener("submit", async (event) => {
  event.preventDefault();
  const lines = (value) => value.split("\\n").map((item) => item.trim()).filter(Boolean);
  const payload = {
    goal: $("goal").value.trim(),
    project_path: $("project").value.trim(),
    plan: lines($("plan").value),
    acceptance_criteria: lines($("criteria").value),
  };
  const note = $("form-note");
  note.textContent = "Creating…";
  try {
    const mission = await api("/api/missions", {
      method: "POST",
      body: JSON.stringify(payload),
    });
    note.textContent = `Created ${mission.mission_id} (${mission.state}).`;
    event.target.reset();
    loadMissions();
    loadDetail(mission.mission_id);
  } catch (error) {
    note.textContent = "";
    alert(error.message);
  }
});

loadMissions();
setInterval(() => {
  if (document.hidden) return;
  loadMissions();
  if (selected) loadDetail(selected);
}, 5000);
</script>
</body>
</html>
"""


def render_mission_ui() -> str:
    return MISSION_UI_HTML


__all__ = ["MISSION_UI_HTML", "render_mission_ui"]
