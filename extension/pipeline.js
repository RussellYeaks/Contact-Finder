// Acquisition pipeline view — full-tab leaderboard of scored buildings.
//
// Reads GET /pipeline (already sorted highest-propensity-first by the
// backend) and renders a table with a delete button per row that calls
// DELETE /pipeline/{id}. Same local backend the popup talks to; nothing is
// scraped from any page.

const API_URL = "http://localhost:8000";

const statusEl = document.getElementById("status");
const tableEl = document.getElementById("pipeline-table");
const bodyEl = document.getElementById("pipeline-body");
const emptyEl = document.getElementById("empty");

function setStatus(message, isError = false) {
  statusEl.textContent = message;
  statusEl.classList.toggle("error", isError);
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function labelClass(label) {
  return "score-" + String(label || "").toLowerCase().replace(/\s+/g, "-");
}

function fmtDate(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  return Number.isNaN(d.getTime()) ? "—" : d.toLocaleDateString();
}

function renderRows(targets) {
  bodyEl.innerHTML = "";
  for (const t of targets) {
    const tr = document.createElement("tr");
    const addr = [t.address, t.city, t.state, t.zip_code].filter(Boolean).join(", ");
    const linkedin = t.linkedin_url
      ? `<a href="${escapeHtml(t.linkedin_url)}" target="_blank" rel="noopener">profile</a>`
      : "—";
    tr.innerHTML =
      `<td><span class="score-pill ${labelClass(t.propensity_label)}">` +
      `${t.propensity_score ?? "—"}</span> ${escapeHtml(t.propensity_label || "")}</td>` +
      `<td>${escapeHtml(addr)}</td>` +
      `<td>${escapeHtml(t.owner_name || "—")}</td>` +
      `<td>${escapeHtml(t.owner_type || "—")}</td>` +
      `<td>${t.is_absentee == null ? "—" : (t.is_absentee ? "yes" : "no")}</td>` +
      `<td>${escapeHtml(t.phone || "—")}</td>` +
      `<td>${escapeHtml(t.email || "—")}</td>` +
      `<td>${linkedin}</td>` +
      `<td>${fmtDate(t.updated_at)}</td>` +
      `<td><button class="del-btn" data-id="${t.id}">Delete</button></td>`;
    bodyEl.appendChild(tr);
  }
}

async function load() {
  setStatus("Loading…");
  try {
    const res = await fetch(`${API_URL}/pipeline`);
    if (!res.ok) {
      setStatus(`Failed to load pipeline (${res.status})`, true);
      return;
    }
    const targets = await res.json();
    setStatus("");
    if (!targets.length) {
      tableEl.classList.add("hidden");
      emptyEl.classList.remove("hidden");
      return;
    }
    emptyEl.classList.add("hidden");
    tableEl.classList.remove("hidden");
    renderRows(targets);
  } catch (err) {
    setStatus(`Could not reach the backend at ${API_URL} — is it running?`, true);
  }
}

bodyEl.addEventListener("click", async (e) => {
  const btn = e.target.closest(".del-btn");
  if (!btn) return;
  const id = btn.dataset.id;
  btn.disabled = true;
  try {
    const res = await fetch(`${API_URL}/pipeline/${id}`, { method: "DELETE" });
    if (!res.ok) {
      setStatus(`Delete failed (${res.status})`, true);
      btn.disabled = false;
      return;
    }
    await load();
  } catch (err) {
    setStatus("Delete failed — backend unreachable.", true);
    btn.disabled = false;
  }
});

load();
