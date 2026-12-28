import {
  apiFetch,
  clear,
  el,
  formatTime,
  initShell,
  isOperatorMode,
  loadCapabilities,
  loadHealthReady,
  severityBadge,
  statusBadge,
} from "/static/common.js";

function renderBars(container, data, colorForKey) {
  if (!container) return;
  clear(container);
  const entries = Object.entries(data || {}).sort((a, b) => b[1] - a[1]);
  if (!entries.length) {
    container.appendChild(el("p", { class: "muted", text: "No data recorded yet." }));
    return;
  }
  const max = Math.max(1, ...entries.map(([, v]) => v));
  for (const [key, count] of entries) {
    const pct = Math.max(4, Math.round((count / max) * 100));
    const fill = el("div", { class: `bar-fill ${colorForKey(key)}` });
    fill.style.width = `${pct}%`;
    container.appendChild(
      el("div", { class: "bar-row" }, [
        el("span", { class: "mono muted", text: key }),
        el("div", { class: "bar-track" }, fill),
        el("span", { class: "mono", text: String(count) }),
      ])
    );
  }
}

function resetMetrics() {
  for (const id of [
    "kpi-total",
    "kpi-critical",
    "kpi-pending",
    "kpi-evidence",
    "kpi-ev-runs",
    "kpi-ev-items",
    "kpi-inv-runs",
    "kpi-inv-reports",
  ]) {
    const node = document.getElementById(id);
    if (node) node.textContent = "—";
  }
  for (const id of [
    "sev-bars",
    "status-bars",
    "event-bars",
    "outbox-bars",
    "queue-bars",
    "ev-status-bars",
    "inv-status-bars",
  ]) {
    const node = document.getElementById(id);
    if (node) {
      clear(node);
      node.appendChild(el("p", { class: "muted", text: "Unavailable." }));
    }
  }
  const tbody = document.getElementById("recent-body");
  if (tbody) {
    clear(tbody);
    tbody.appendChild(el("tr", {}, el("td", { colspan: "6", class: "empty-state", text: "Unable to load incidents." })));
  }
}

async function refresh() {
  const errBox = document.getElementById("dash-error");
  clear(errBox);
  errBox.hidden = true;

  const base = isOperatorMode() ? "/api/v1/dashboard/summary" : "/api/demo/summary";
  const [summaryRes, health, caps] = await Promise.all([
    apiFetch(base, {}, { scope: "read" }),
    loadHealthReady(),
    loadCapabilities(),
  ]);

  const healthEl = document.getElementById("sys-health");
  clear(healthEl);
  healthEl.appendChild(
    el("span", {
      class: `badge ${health.ok ? "badge-ok" : "badge-crit"}`,
      text: health.ok ? "healthy (200)" : health.status === 0 ? "unreachable" : `unavailable (${health.status})`,
    })
  );

  const capBox = document.getElementById("sys-caps");
  const workerNote = document.getElementById("sys-worker-note");
  if (capBox) {
    clear(capBox);
    if (caps) {
      const items = [
        ["Runtime env", caps.env],
        ["Incident management", caps.incident_management_enabled ? "enabled" : "disabled"],
        ["Event ingestion", caps.event_ingestion_enabled ? "enabled" : "disabled"],
        ["Queue backend", caps.queue_backend],
        ["Evidence collection", caps.evidence_collection_enabled ? caps.evidence_backend : "disabled"],
        ["Investigation engine", caps.investigation_enabled ? `${caps.investigation_backend} (not real LLM)` : "disabled (no live LLM)"],
        ["Background workers", caps.background_processing_enabled ? "enabled" : "not deployed"],
        ["Demo mode", caps.demo_mode_enabled ? "enabled (DEMO DATA)" : "disabled"],
      ];
      for (const [k, v] of items) {
        capBox.appendChild(
          el("div", { class: "meta-item" }, [
            el("div", { class: "meta-label", text: k }),
            el("div", { class: "meta-val mono", text: v }),
          ])
        );
      }
      if (workerNote && caps.worker_note) {
        workerNote.hidden = false;
        workerNote.textContent = caps.worker_note;
      }
    } else {
      capBox.appendChild(el("p", { class: "muted", text: "Unable to load runtime capabilities." }));
      if (workerNote) workerNote.hidden = true;
    }
  }

  if (!summaryRes.ok || !summaryRes.data) {
    resetMetrics();
    errBox.hidden = false;
    const msg = summaryRes.data?.detail?.message || `Failed to load summary (HTTP ${summaryRes.status}).`;
    errBox.textContent =
      summaryRes.status === 401 || summaryRes.status === 403
        ? `${msg} Check your READ API key or switch back to Demo Mode.`
        : msg;
    return;
  }

  const s = summaryRes.data;
  const isDemo = Boolean(s.is_demo);

  document.getElementById("kpi-total").textContent = String(s.total_incidents ?? 0);
  document.getElementById("kpi-critical").textContent = String(s.by_severity?.critical ?? 0);
  document.getElementById("kpi-pending").textContent = String(s.outbox_by_status?.pending ?? 0);
  document.getElementById("kpi-evidence").textContent = String(s.by_status?.evidence_ready ?? 0);

  document.getElementById("kpi-ev-runs").textContent = String(s.evidence_runs_total ?? 0);
  document.getElementById("kpi-ev-items").textContent = String(s.evidence_items_total ?? 0);
  document.getElementById("kpi-inv-runs").textContent = String(s.investigation_runs_total ?? 0);
  document.getElementById("kpi-inv-reports").textContent = String(s.investigation_reports_total ?? 0);

  const evNote = document.getElementById("kpi-ev-runs-note");
  if (evNote) {
    evNote.textContent = isDemo
      ? "Simulated DEMO DATA runs"
      : caps?.evidence_collection_enabled
        ? "Live collector runs"
        : "Evidence backend disabled";
  }
  const invNote = document.getElementById("kpi-inv-runs-note");
  if (invNote) {
    invNote.textContent = isDemo
      ? "Simulated fake reports (not LLM)"
      : caps?.investigation_enabled
        ? "Deterministic fake gateway (not LLM)"
        : "Investigation backend disabled";
  }

  renderBars(document.getElementById("sev-bars"), s.by_severity, (k) =>
    k === "critical" || k === "high" ? "crit" : k === "low" ? "ok" : "warn"
  );
  renderBars(document.getElementById("status-bars"), s.by_status, (k) =>
    k === "evidence_ready" ? "ok" : k === "evidence_partial" ? "warn" : k === "received" ? "info" : "crit"
  );
  renderBars(document.getElementById("event-bars"), s.events_by_processing_status, (k) =>
    k === "processed" ? "ok" : k === "accepted" ? "warn" : "crit"
  );
  renderBars(document.getElementById("outbox-bars"), s.outbox_by_status, (k) =>
    k === "published" ? "ok" : k === "pending" ? "warn" : "crit"
  );
  renderBars(document.getElementById("queue-bars"), s.queue_by_state, (k) =>
    k === "published" || k === "completed" ? "ok" : k === "pending" || k === "leased" ? "info" : "crit"
  );
  renderBars(document.getElementById("ev-status-bars"), s.evidence_runs_by_status, (k) =>
    k === "complete" ? "ok" : k === "partial" || k === "pending" ? "warn" : "crit"
  );
  renderBars(document.getElementById("inv-status-bars"), s.investigation_runs_by_status, (k) =>
    k === "completed" ? "ok" : k === "completed_limited" || k === "pending" ? "warn" : "crit"
  );

  const tbody = document.getElementById("recent-body");
  clear(tbody);
  const recent = s.recent_incidents || [];
  if (!recent.length) {
    tbody.appendChild(el("tr", {}, el("td", { colspan: "6", class: "empty-state", text: "No incidents recorded yet." })));
    return;
  }
  for (const inc of recent) {
    tbody.appendChild(
      el("tr", {}, [
        el("td", {}, [
          el("a", { href: `/incidents/${encodeURIComponent(inc.id)}`, class: "mono", text: inc.alarm_name }),
          inc.data_label ? el("div", { class: "dim mono", text: inc.data_label }) : null,
        ]),
        el("td", {}, severityBadge(inc.severity)),
        el("td", {}, statusBadge(inc.status)),
        el("td", {}, statusBadge(inc.outbox_status || "none")),
        el("td", { class: "mono muted nowrap", text: inc.region }),
        el("td", { class: "mono muted nowrap", text: formatTime(inc.opened_at) }),
      ])
    );
  }
}

initShell(refresh);
document.getElementById("refresh-btn")?.addEventListener("click", refresh);
refresh();
