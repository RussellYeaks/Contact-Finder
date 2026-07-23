// CoStar Contact Finder — popup logic.
//
// Calls the local backend's POST /lookup with whatever the user typed in
// (no content script, no reading CoStar's page at all — address entry is
// manual by design, see the backend's main.py module docstring). Renders
// the result and lets the user copy a ready-made ZoomInfo prompt for a
// Claude session — nothing is saved anywhere; this tool is stateless.

const API_URL = "http://localhost:8000";

const form = document.getElementById("lookup-form");
const statusEl = document.getElementById("status");
const resultsEl = document.getElementById("results");
const propensityBlock = document.getElementById("propensity-block");
const ownerBlock = document.getElementById("owner-block");
const contactBlock = document.getElementById("contact-block");
const lookupBtn = document.getElementById("lookup-btn");
const copyPromptBtn = document.getElementById("copy-prompt-btn");
const viewPipelineLink = document.getElementById("view-pipeline");

let lastZoomInfoPrompt = "";

function setStatus(message, isError = false) {
  statusEl.textContent = message;
  statusEl.classList.toggle("error", isError);
}

function escapeHtml(s) {
  return String(s).replace(/[&<>"']/g, (c) =>
    ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
}

function fieldRow(label, value, badge) {
  const valueText = value ? escapeHtml(value) : "—";
  const badgeHtml = badge ? `<span class="badge">${escapeHtml(badge)}</span>` : "";
  return `<div class="field-row"><span class="field-label">${label}</span><span>${valueText}${badgeHtml}</span></div>`;
}

// label -> css modifier used for the score badge color
function labelClass(label) {
  return "score-" + String(label || "").toLowerCase().replace(/\s+/g, "-");
}

function renderPropensity(data) {
  const label = data.propensity_label || "Low";
  const score = data.propensity_score ?? 0;
  const breakdown = Array.isArray(data.propensity_breakdown) ? data.propensity_breakdown : [];

  const rows = breakdown
    .map((item) => {
      const val = item.value ? escapeHtml(item.value) : "—";
      return `<div class="factor-row"><span class="factor-label">${escapeHtml(item.label)}</span>` +
             `<span class="factor-val">${val}</span>` +
             `<span class="factor-pts">${item.contribution}/${item.weight}</span></div>`;
    })
    .join("");

  propensityBlock.innerHTML =
    `<div class="score-badge ${labelClass(label)}">` +
    `<span class="score-num">${score}</span>` +
    `<span class="score-label">${escapeHtml(label)}</span></div>` +
    `<details class="factor-details"><summary>Why this score</summary>` +
    `<div class="factor-table">${rows}</div></details>`;
}

function renderResults(data) {
  renderPropensity(data);

  ownerBlock.innerHTML =
    fieldRow("Owner", data.owner_name, data.owner_source) +
    fieldRow("Type", data.owner_type) +
    fieldRow("Absentee", data.is_absentee == null ? null : (data.is_absentee ? "yes" : "no")) +
    fieldRow("Last sale", data.last_sale_date) +
    fieldRow("Building sqft", data.building_sqft ? Math.round(data.building_sqft).toLocaleString() : null);

  contactBlock.innerHTML =
    fieldRow("Registered agent", data.registered_agent) +
    fieldRow("Managing member", data.managing_member) +
    fieldRow("Phone", data.phone) +
    fieldRow("Email", data.email) +
    fieldRow("Status", data.registry_lookup_status, data.contact_source);

  lastZoomInfoPrompt = data.zoominfo_prompt || "";
  resultsEl.classList.remove("hidden");
}

function numOrNull(id) {
  const raw = document.getElementById(id).value.trim();
  if (raw === "") return null;
  const n = Number(raw);
  return Number.isNaN(n) ? null : n;
}

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  lookupBtn.disabled = true;
  setStatus("Looking up…");
  resultsEl.classList.add("hidden");

  const distress = document.getElementById("distress_notes").value.trim();
  const body = {
    address: document.getElementById("address").value.trim(),
    city: document.getElementById("city").value.trim(),
    state: document.getElementById("state").value.trim().toUpperCase(),
    zip_code: document.getElementById("zip_code").value.trim(),
    known_owner_name: document.getElementById("known_owner_name").value.trim() || null,
    vacancy_pct: numOrNull("vacancy_pct"),
    days_on_market: numOrNull("days_on_market"),
    asking_vs_market_pct: numOrNull("asking_vs_market_pct"),
    prior_relist_count: numOrNull("prior_relist_count"),
    tax_delinquent: document.getElementById("tax_delinquent").checked || null,
    code_violations: document.getElementById("code_violations").checked || null,
    distress_notes: distress || null,
  };

  try {
    const res = await fetch(`${API_URL}/lookup`, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    if (!res.ok) {
      setStatus(data.detail || `Lookup failed (${res.status})`, true);
      return;
    }
    setStatus("");
    renderResults(data);
  } catch (err) {
    setStatus(`Could not reach the backend at ${API_URL} — is it running?`, true);
  } finally {
    lookupBtn.disabled = false;
  }
});

copyPromptBtn.addEventListener("click", async () => {
  if (!lastZoomInfoPrompt) return;
  await navigator.clipboard.writeText(lastZoomInfoPrompt);
  copyPromptBtn.textContent = "Copied!";
  setTimeout(() => { copyPromptBtn.textContent = "Copy ZoomInfo Prompt for Claude"; }, 2000);
});

viewPipelineLink.addEventListener("click", (e) => {
  e.preventDefault();
  // Open the bundled pipeline page in a full browser tab — a popup is too
  // small/transient for a sortable leaderboard.
  chrome.tabs.create({ url: chrome.runtime.getURL("pipeline.html") });
});
