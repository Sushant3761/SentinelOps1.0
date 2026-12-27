// Shared ES module for SentinelOps single-URL UI.
// Security rule: never use innerHTML with dynamic data; always build nodes via textContent.
// Security rule: Operator API keys stay strictly in JS memory (never localStorage/sessionStorage/cookies/URLs).

const _state = {
  mode: "demo", // "demo" | "operator"
  readKey: "",
  ingestKey: "",
};

export function getState() {
  return { ..._state };
}

export function setOperatorKeys({ readKey = "", ingestKey = "" }) {
  _state.readKey = readKey.trim();
  _state.ingestKey = ingestKey.trim();
  _state.mode = _state.readKey || _state.ingestKey ? "operator" : "demo";
  updateModeUI();
}

export function clearOperatorKeys() {
  _state.readKey = "";
  _state.ingestKey = "";
  _state.mode = "demo";
  updateModeUI();
}

export function isOperatorMode() {
  return _state.mode === "operator";
}

export function el(tag, attrs = {}, children = []) {
  const node = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") node.className = String(v);
    else if (k === "text") node.textContent = String(v);
    else if (k.startsWith("on") && typeof v === "function") node.addEventListener(k.slice(2), v);
    else node.setAttribute(k, v === true ? "" : String(v));
  }
  for (const child of Array.isArray(children) ? children : [children]) {
    if (child === null || child === undefined || child === false) continue;
    node.appendChild(typeof child === "string" ? document.createTextNode(child) : child);
  }
  return node;
}

export function clear(node) {
  while (node && node.firstChild) node.removeChild(node.firstChild);
}

export function severityBadge(sev) {
  const val = (sev || "unknown").toLowerCase();
  let cls = "badge-neutral";
  if (val === "critical" || val === "high") cls = "badge-crit";
  else if (val === "low") cls = "badge-ok";
  else if (val === "medium") cls = "badge-warn";
  return el("span", { class: `badge ${cls}`, text: val });
}

export function statusBadge(status) {
  const val = (status || "unknown").toLowerCase();
  let cls = "badge-neutral";
  if (
    val === "evidence_ready" ||
    val === "complete" ||
    val === "completed" ||
    val === "processed" ||
    val === "published" ||
    val === "collected" ||
    val === "verified" ||
    val === "accepted"
  ) {
    cls = "badge-ok";
  } else if (
    val === "evidence_partial" ||
    val === "partial" ||
    val === "completed_limited" ||
    val === "pending" ||
    val === "received" ||
    val === "verified_limited" ||
    val === "duplicate"
  ) {
    cls = "badge-warn";
  } else if (
    val === "evidence_failed" ||
    val === "failed" ||
    val === "failed_validation" ||
    val === "failed_retryable" ||
    val === "dead"
  ) {
    cls = "badge-crit";
  } else if (val === "collecting_evidence" || val === "running" || val === "processing") {
    cls = "badge-info";
  }
  return el("span", { class: `badge ${cls}`, text: val });
}

export function formatTime(iso) {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return String(iso);
  return d.toISOString().replace("T", " ").slice(0, 19) + "Z";
}

export function shortId(val, len = 12) {
  if (!val) return "—";
  const s = String(val);
  return s.length <= len ? s : `${s.slice(0, len)}…`;
}

export async function apiFetch(path, options = {}, { scope = "read" } = {}) {
  const headers = new Headers(options.headers || {});
  if (options.body && !headers.has("Content-Type")) {
    headers.set("Content-Type", "application/json");
  }
  if (path.startsWith("/api/v1/")) {
    const key = scope === "ingest" ? _state.ingestKey : _state.readKey;
    if (key) headers.set("X-API-Key", key);
  }
  let resp;
  try {
    resp = await fetch(path, { ...options, headers });
  } catch {
    return {
      ok: false,
      status: 0,
      data: { detail: { message: "Network error — unable to reach the SentinelOps API." } },
      headers: null,
    };
  }
  const contentType = resp.headers.get("content-type") || "";
  let data = null;
  if (contentType.includes("application/json")) {
    try {
      data = await resp.json();
    } catch {
      data = null;
    }
  }
  return { ok: resp.ok, status: resp.status, data, headers: resp.headers };
}

export async function loadCapabilities() {
  const res = await apiFetch("/api/system/capabilities");
  return res.ok ? res.data : null;
}

export async function loadHealthReady() {
  const res = await apiFetch("/health/ready");
  return { ok: res.ok, status: res.status };
}

export function updateModeUI() {
  const banner = document.getElementById("mode-banner");
  const bannerText = document.getElementById("mode-banner-text");
  const modeBadge = document.getElementById("mode-badge");
  const modeBtn = document.getElementById("mode-toggle-btn");
  const sidePill = document.getElementById("sidebar-mode-pill");
  const sideDesc = document.getElementById("sidebar-mode-desc");

  if (isOperatorMode()) {
    const scopes = [];
    if (_state.readKey) scopes.push("READ");
    if (_state.ingestKey) scopes.push("INGEST");
    const label = scopes.length ? `LIVE (${scopes.join("+")})` : "LIVE OPERATOR";
    if (banner) banner.classList.add("operator");
    if (modeBadge) {
      modeBadge.textContent = label;
      modeBadge.classList.add("operator");
    }
    if (bannerText) {
      bannerText.textContent = `Connected to authenticated /api/v1/* endpoints — keys held in tab memory only; cleared on refresh.`;
    }
    if (sidePill) {
      sidePill.textContent = label;
      sidePill.classList.add("operator");
    }
    if (sideDesc) sideDesc.textContent = "Using live PostgreSQL-backed API routes.";
    if (modeBtn) modeBtn.textContent = "Switch to Demo";
  } else {
    if (banner) banner.classList.remove("operator");
    if (modeBadge) {
      modeBadge.textContent = "DEMO DATA";
      modeBadge.classList.remove("operator");
    }
    if (bannerText) {
      bannerText.textContent = "Exploring isolated, simulated CloudWatch records. Demo actions never modify production PostgreSQL.";
    }
    if (sidePill) {
      sidePill.textContent = "DEMO DATA";
      sidePill.classList.remove("operator");
    }
    if (sideDesc) sideDesc.textContent = "Isolated in-memory sample data. No API key required.";
    if (modeBtn) modeBtn.textContent = "Operator Mode";
  }
}

export function initShell(onModeChange) {
  const path = window.location.pathname;
  document.querySelectorAll(".nav a").forEach((link) => {
    const href = link.getAttribute("href");
    const isActive =
      href === "/" ? path === "/" : path === href || (href === "/incidents" && path.startsWith("/incidents/"));
    if (isActive) {
      link.classList.add("active");
      link.setAttribute("aria-current", "page");
    } else {
      link.classList.remove("active");
      link.removeAttribute("aria-current");
    }
  });

  // Mobile sidebar drawer controls.
  const menuBtn = document.getElementById("mobile-menu-btn");
  const sidebar = document.getElementById("app-sidebar");
  const backdrop = document.getElementById("sidebar-backdrop");
  const closeDrawer = () => {
    if (sidebar) sidebar.classList.remove("open");
    if (backdrop) backdrop.classList.remove("open");
    if (menuBtn) menuBtn.setAttribute("aria-expanded", "false");
  };
  if (menuBtn && sidebar && backdrop) {
    menuBtn.addEventListener("click", () => {
      const open = sidebar.classList.toggle("open");
      backdrop.classList.toggle("open", open);
      menuBtn.setAttribute("aria-expanded", String(open));
    });
    backdrop.addEventListener("click", closeDrawer);
  }

  // Operator mode modal controls.
  const modal = document.getElementById("operator-modal");
  const modeBtn = document.getElementById("mode-toggle-btn");
  const cancelBtn = document.getElementById("modal-cancel");
  const saveBtn = document.getElementById("modal-save");
  const readInput = document.getElementById("op-read-key");
  const ingestInput = document.getElementById("op-ingest-key");

  const closeModal = () => {
    if (modal) {
      modal.hidden = true;
      if (modeBtn) modeBtn.focus();
    }
  };

  if (modeBtn && modal) {
    modeBtn.addEventListener("click", () => {
      closeDrawer();
      if (isOperatorMode()) {
        clearOperatorKeys();
        if (readInput) readInput.value = "";
        if (ingestInput) ingestInput.value = "";
        if (typeof onModeChange === "function") onModeChange();
      } else {
        modal.hidden = false;
        if (readInput) readInput.focus();
      }
    });
  }
  if (cancelBtn) cancelBtn.addEventListener("click", closeModal);
  if (saveBtn && modal) {
    saveBtn.addEventListener("click", () => {
      setOperatorKeys({
        readKey: readInput ? readInput.value : "",
        ingestKey: ingestInput ? ingestInput.value : "",
      });
      modal.hidden = true;
      if (typeof onModeChange === "function") onModeChange();
    });
  }
  if (modal) {
    modal.addEventListener("click", (ev) => {
      if (ev.target === modal) closeModal();
    });
  }
  document.addEventListener("keydown", (ev) => {
    if (ev.key === "Escape") {
      if (modal && !modal.hidden) closeModal();
      else closeDrawer();
    }
  });

  updateModeUI();
}
