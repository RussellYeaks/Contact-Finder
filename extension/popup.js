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
const ownerBlock = document.getElementById("owner-block");
const contactBlock = document.getElementById("contact-block");
const lookupBtn = document.getElementById("lookup-btn");
const copyPromptBtn = document.getElementById("copy-prompt-btn");

let lastZoomInfoPrompt = "";

function setStatus(message, isError = false) {
  statusEl.textContent = message;
  statusEl.classList.toggle("error", isError);
}

function fieldRow(label, value, badge) {
  const valueText = value || "—";
  const badgeHtml = badge ? `<span class="badge">${badge}</span>` : "";
  return `<div class="field-row"><span class="field-label">${label}</span><span>${valueText}${badgeHtml}</span></div>`;
}

function renderResults(data) {
  ownerBlock.innerHTML =
    fieldRow("Owner", data.owner_name, data.owner_source) +
    fieldRow("Type", data.owner_type) +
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

form.addEventListener("submit", async (e) => {
  e.preventDefault();
  lookupBtn.disabled = true;
  setStatus("Looking up…");
  resultsEl.classList.add("hidden");

  const body = {
    address: document.getElementById("address").value.trim(),
    city: document.getElementById("city").value.trim(),
    state: document.getElementById("state").value.trim().toUpperCase(),
    zip_code: document.getElementById("zip_code").value.trim(),
    known_owner_name: document.getElementById("known_owner_name").value.trim() || null,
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
