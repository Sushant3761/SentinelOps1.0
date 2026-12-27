import { clear, el, loadCapabilities, loadHealthReady } from "/static/common.js";

async function main() {
  const pillDot = document.getElementById("hero-status-dot");
  const pillText = document.getElementById("hero-status-text");
  const capList = document.getElementById("capabilities-body");

  const [health, caps] = await Promise.all([loadHealthReady(), loadCapabilities()]);
  if (pillDot && pillText) {
    if (health.ok) {
      pillDot.className = "dot dot-ok";
      pillText.textContent = `API Live & PostgreSQL Ready • v${caps?.version || "0.2.0"} (${caps?.env || "unknown"})`;
    } else if (health.status === 0) {
      pillDot.className = "dot dot-crit";
      pillText.textContent = "Unable to reach API health endpoint";
    } else {
      pillDot.className = "dot dot-warn";
      pillText.textContent = "API reachable • Database readiness unavailable";
    }
  }

  if (!capList) return;
  clear(capList);
  if (!caps) {
    capList.appendChild(
      el("tr", {}, el("td", { colspan: "2", class: "muted", text: "Unable to load runtime capabilities right now." }))
    );
    return;
  }

  const rows = [
    ["Incident Management", caps.incident_management_enabled ? "Enabled" : "Disabled", caps.incident_management_enabled ? "badge-ok" : "badge-neutral"],
    ["Event Ingestion", caps.event_ingestion_enabled ? "Enabled (CloudWatch)" : "Disabled", caps.event_ingestion_enabled ? "badge-ok" : "badge-neutral"],
    ["API Authentication", caps.auth_enabled ? "Enabled (scoped ingest/read)" : "Disabled (dev/test)", caps.auth_enabled ? "badge-ok" : "badge-warn"],
    ["Rate Limiting", caps.rate_limit_enabled ? "Enabled (per-process)" : "Disabled", caps.rate_limit_enabled ? "badge-ok" : "badge-neutral"],
    ["Interactive Demo Mode", caps.demo_mode_enabled ? "DEMO DATA (isolated memory)" : "Disabled", caps.demo_mode_enabled ? "badge-info" : "badge-neutral"],
    ["Queue Backend", caps.queue_backend || "unknown", "badge-neutral"],
    ["Evidence Collection (AWS)", caps.evidence_collection_enabled ? `${caps.evidence_backend}` : "Disabled", caps.evidence_collection_enabled ? "badge-ok" : "badge-warn"],
    ["Investigation Engine", caps.investigation_enabled ? `${caps.investigation_backend} (not real LLM)` : "Disabled (no live LLM)", "badge-warn"],
    ["Background Workers", caps.background_processing_enabled ? "Enabled" : "Not deployed (external only)", caps.background_processing_enabled ? "badge-ok" : "badge-neutral"],
  ];
  for (const [label, value, cls] of rows) {
    capList.appendChild(
      el("tr", {}, [
        el("td", { text: label }),
        el("td", {}, el("span", { class: `badge ${cls}`, text: value })),
      ])
    );
  }
}

main();
