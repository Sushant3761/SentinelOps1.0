import {
  apiFetch,
  clear,
  el,
  formatTime,
  initShell,
  isOperatorMode,
  loadCapabilities,
  severityBadge,
  statusBadge,
} from "/static/common.js";

function incidentIdFromPath() {
  const parts = window.location.pathname.split("/").filter(Boolean);
  return parts.length >= 2 ? decodeURIComponent(parts[1]) : "";
}

function renderPipeline(inc, caps, inDemoMode) {
  const container = document.getElementById("pipeline-steps");
  clear(container);

  const proc = inc.processing || {};
  const eventState = proc.event_status || inc.processing_status || "unknown";
  const outboxState = proc.outbox_status || inc.outbox_status || "unknown";
  const queueState = proc.queue_status || inc.queue_status || "not dispatched";

  const evStatus = proc.evidence_collection_status || (inc.latest_evidence_run ? inc.latest_evidence_run.status : "none");
  const evAvailable = inDemoMode ? Boolean(proc.evidence_collection_available) : Boolean(proc.evidence_collection_available ?? caps?.evidence_collection_enabled);
  const evItemCount = proc.evidence_item_count ?? 0;

  const invStatus = proc.investigation_status || "none";
  const invAvailable = inDemoMode ? Boolean(proc.investigation_available) : Boolean(proc.investigation_available ?? caps?.investigation_enabled);
  const hasReport = Boolean(proc.has_investigation_report);

  const steps = [
    {
      title: "1. Ingestion",
      state: eventState,
      detail: `Incident v${inc.version} • ${inc.source}`,
      cls: eventState === "processed" || eventState === "accepted" ? "done" : "",
    },
    {
      title: "2. Outbox & Queue",
      state: outboxState,
      detail: `Queue: ${queueState}`,
      cls: outboxState === "published" ? "done" : outboxState === "pending" ? "pending" : "",
    },
    {
      title: "3. Evidence",
      state: evStatus === "none" ? (evAvailable ? "not collected" : "disabled") : evStatus,
      detail: inc.latest_evidence_run
        ? `${inc.latest_evidence_run.succeeded_collectors}/${inc.latest_evidence_run.requested_collectors} succeeded • ${evItemCount} item(s)`
        : evAvailable
          ? `${evItemCount} item(s) recorded`
          : "Evidence backend disabled",
      cls: evStatus === "complete" ? "done" : evStatus !== "none" && evStatus !== "disabled" ? "pending" : "",
    },
    {
      title: "4. Investigation",
      state: invStatus === "none" ? (invAvailable ? "not run" : "disabled") : invStatus,
      detail: hasReport
        ? inDemoMode
          ? "Simulated report available (not LLM)"
          : "Grounded report available (not LLM)"
        : invAvailable
          ? "No report generated yet"
          : "No live LLM backend enabled",
      cls: invStatus === "completed" ? "done" : invStatus === "completed_limited" ? "pending" : "",
    },
  ];
  for (const s of steps) {
    container.appendChild(
      el("div", { class: `step ${s.cls}` }, [
        el("div", { class: "step-title", text: s.title }),
        el("div", { class: "step-state mono", text: s.state }),
        el("div", { class: "step-detail", text: s.detail }),
      ])
    );
  }
}

async function loadDetail() {
  const id = incidentIdFromPath();
  const errBox = document.getElementById("detail-error");
  clear(errBox);
  errBox.hidden = true;

  if (!id) {
    errBox.hidden = false;
    errBox.textContent = "Missing incident ID in URL.";
    return;
  }

  // Strictly obey active mode — never silently switch between Demo and Production APIs.
  const inDemoMode = !isOperatorMode();
  const prefix = inDemoMode ? "/api/demo/incidents" : "/api/v1/incidents";
  const encoded = encodeURIComponent(id);

  const [incRes, evRes, invRes, caps] = await Promise.all([
    apiFetch(`${prefix}/${encoded}`, {}, { scope: "read" }),
    apiFetch(`${prefix}/${encoded}/evidence`, {}, { scope: "read" }),
    apiFetch(`${prefix}/${encoded}/investigation`, {}, { scope: "read" }),
    loadCapabilities(),
  ]);

  const pipelineSection = document.getElementById("pipeline-section");
  const evidenceSection = document.getElementById("evidence-section");
  const investigationSection = document.getElementById("investigation-section");
  const badges = document.getElementById("inc-badges");

  if (!incRes.ok || !incRes.data) {
    errBox.hidden = false;
    const rawMsg = (incRes.data?.detail?.message || `Incident could not be loaded (HTTP ${incRes.status})`).trim();
    const baseMsg = /[.!?]$/.test(rawMsg) ? rawMsg : `${rawMsg}.`;
    errBox.textContent = !inDemoMode && id.includes("-demo-")
      ? `${baseMsg} This looks like a DEMO DATA incident ID — click "Switch to Demo" to view it safely.`
      : incRes.status === 401 || incRes.status === 403
        ? `${baseMsg} Check your READ API key or switch back to Demo Mode.`
        : baseMsg;
    document.getElementById("inc-title").textContent = "Incident unavailable";
    clear(badges);
    if (pipelineSection) pipelineSection.hidden = true;
    if (evidenceSection) evidenceSection.hidden = true;
    if (investigationSection) investigationSection.hidden = true;
    clear(document.getElementById("pipeline-steps"));
    clear(document.getElementById("inc-meta"));
    clear(document.getElementById("evidence-panel"));
    clear(document.getElementById("investigation-panel"));
    return;
  }

  if (pipelineSection) pipelineSection.hidden = false;
  if (evidenceSection) evidenceSection.hidden = false;
  if (investigationSection) investigationSection.hidden = false;

  const inc = incRes.data;
  document.getElementById("inc-title").textContent = inc.alarm_name;
  clear(badges);
  badges.appendChild(severityBadge(inc.severity));
  badges.appendChild(statusBadge(inc.status));
  if (inc.is_demo || inc.data_label) {
    badges.appendChild(el("span", { class: "demo-pill", text: inc.data_label || "DEMO DATA" }));
  }

  renderPipeline(inc, caps, inDemoMode);

  const proc = inc.processing || {};
  const meta = document.getElementById("inc-meta");
  clear(meta);
  const fields = [
    ["Incident ID", inc.id],
    ["Source Event ID", inc.source_event_id],
    ["Deduplication Key (SHA-256)", inc.deduplication_key],
    ["Account ID", inc.account_id],
    ["Region", inc.region],
    ["Resource ARN / Ref", inc.resource_ref],
    ["Event / Outbox / Queue", `${proc.event_status || inc.processing_status || "—"} / ${proc.outbox_status || inc.outbox_status || "—"} / ${proc.queue_status || inc.queue_status || "none"}`],
    ["Evidence Items", String(proc.evidence_item_count ?? 0)],
    ["Opened (UTC)", formatTime(inc.opened_at)],
    ["Updated (UTC)", formatTime(inc.updated_at)],
  ];
  for (const [label, val] of fields) {
    meta.appendChild(
      el("div", { class: "meta-item" }, [
        el("div", { class: "meta-label", text: label }),
        el("div", { class: "meta-val mono", text: val || "—" }),
      ])
    );
  }

  // Evidence Panel
  const evPanel = document.getElementById("evidence-panel");
  clear(evPanel);
  if (!evRes.ok) {
    const msg = evRes.data?.detail?.message || `Failed to load evidence (HTTP ${evRes.status}).`;
    evPanel.appendChild(el("div", { class: "callout callout-crit", text: msg }));
  } else {
    const evItems = evRes.data?.items || [];
    if (!evItems.length) {
      const disabledNote =
        !inDemoMode && !caps?.evidence_collection_enabled
          ? "Evidence collection is currently disabled on this deployment (SENTINELOPS_EVIDENCE_BACKEND=disabled). No live AWS CloudWatch calls are made."
          : "No evidence items recorded for this incident yet.";
      evPanel.appendChild(el("div", { class: "callout callout-warn", text: disabledNote }));
    } else {
      for (const item of evItems) {
        evPanel.appendChild(
          el("div", { class: "finding-card" }, [
            el("div", { class: "finding-head" }, [
              el("span", { class: "mono", text: item.evidence_type }),
              statusBadge(item.status),
              el("span", { class: "badge badge-neutral", text: item.provider }),
              item.truncated ? el("span", { class: "badge badge-warn", text: "truncated" }) : null,
            ]),
            el("div", {
              class: "dim mono",
              text: `Collector: ${item.collector_id} v${item.collector_version} • ${formatTime(item.collected_at)}`,
            }),
            item.error_message
              ? el("div", { class: "callout callout-crit", text: `${item.error_code || "ERROR"}: ${item.error_message}` })
              : null,
            el("pre", { class: "json-view", text: JSON.stringify(item.payload, null, 2) }),
          ])
        );
      }
    }
  }

  // Investigation Panel
  const invPanel = document.getElementById("investigation-panel");
  clear(invPanel);
  if (!invRes.ok) {
    const msg = invRes.data?.detail?.message || `Failed to load investigation (HTTP ${invRes.status}).`;
    invPanel.appendChild(el("div", { class: "callout callout-crit", text: msg }));
    return;
  }

  const run = invRes.data?.run || null;
  const report = invRes.data?.report || null;
  const findings = invRes.data?.findings || [];

  if (!run || !report) {
    const note =
      !inDemoMode && !caps?.investigation_enabled
        ? "Investigation engine is disabled on this deployment (SENTINELOPS_INVESTIGATION_BACKEND=disabled). No live LLM integration is configured."
        : "No investigation report has been generated for this incident yet.";
    invPanel.appendChild(el("div", { class: "callout", text: note }));
    return;
  }

  if (run.simulated || run.provider_id === "fake" || inDemoMode) {
    invPanel.appendChild(
      el("div", {
        class: "callout callout-warn",
        text: "DEMO DATA / Deterministic fake investigation output (provider_id=fake). NOT generated by a live LLM or real AI integration.",
      })
    );
  }
  invPanel.appendChild(
    el("div", { class: "meta-grid stack-sm" }, [
      el("div", { class: "meta-item" }, [
        el("div", { class: "meta-label", text: "Run Status" }),
        el("div", { class: "meta-val" }, statusBadge(run.status)),
      ]),
      el("div", { class: "meta-item" }, [
        el("div", { class: "meta-label", text: "Confidence" }),
        el("div", { class: "meta-val mono", text: report.overall_confidence }),
      ]),
      el("div", { class: "meta-item" }, [
        el("div", { class: "meta-label", text: "Grounding" }),
        el("div", { class: "meta-val" }, statusBadge(report.grounding_status)),
      ]),
      el("div", { class: "meta-item" }, [
        el("div", { class: "meta-label", text: "Provider / Model" }),
        el("div", { class: "meta-val mono", text: `${run.provider_id} / ${run.model_id}` }),
      ]),
    ])
  );
  invPanel.appendChild(el("p", { text: report.summary }));

  for (const f of findings) {
    invPanel.appendChild(
      el("div", { class: "finding-card" }, [
        el("div", { class: "finding-head" }, [
          el("span", { class: "badge badge-info", text: f.kind }),
          f.confidence ? el("span", { class: "badge badge-neutral", text: `confidence: ${f.confidence}` }) : null,
          f.read_only ? el("span", { class: "badge badge-ok", text: "read-only" }) : null,
        ]),
        el("div", { text: f.statement }),
        f.evidence_ids && f.evidence_ids.length
          ? el("div", { class: "dim mono", text: `Cited evidence: ${f.evidence_ids.join(", ")}` })
          : null,
      ])
    );
  }
}

initShell(loadDetail);
loadDetail();
