import { apiFetch, clear, el, getState, initShell, isOperatorMode, statusBadge } from "/static/common.js";

const PRESETS = {
  alarm: {
    version: "0",
    id: `sample-alarm-${new Date().toISOString().slice(0, 10)}-001`,
    "detail-type": "CloudWatch Alarm State Change",
    source: "aws.cloudwatch",
    account: "000000000000",
    time: new Date().toISOString(),
    region: "us-east-1",
    resources: ["arn:aws:cloudwatch:us-east-1:000000000000:alarm:sample-api-latency"],
    detail: {
      alarmName: "sample-api-latency",
      state: {
        value: "ALARM",
        reason: "Threshold Crossed: p99 latency exceeded 500ms (simulated sample event).",
      },
    },
  },
  ok: {
    version: "0",
    id: `sample-ok-${new Date().toISOString().slice(0, 10)}-002`,
    "detail-type": "CloudWatch Alarm State Change",
    source: "aws.cloudwatch",
    account: "000000000000",
    time: new Date().toISOString(),
    region: "us-west-2",
    resources: ["arn:aws:cloudwatch:us-west-2:000000000000:alarm:sample-worker-errors"],
    detail: {
      alarmName: "sample-worker-errors",
      state: {
        value: "OK",
        reason: "Alarm returned to OK state (simulated recovery event).",
      },
    },
  },
  duplicate: {
    version: "0",
    id: "demo-cw-payments-5xx-001",
    "detail-type": "CloudWatch Alarm State Change",
    source: "aws.cloudwatch",
    account: "000000000000",
    time: "2026-12-27T08:15:00Z",
    region: "us-east-1",
    resources: ["arn:aws:cloudwatch:us-east-1:000000000000:alarm:payments-api-5xx-rate"],
    detail: {
      alarmName: "payments-api-5xx-rate",
      state: {
        value: "ALARM",
        reason: "Retry of existing demo event — demonstrates SHA-256 deduplication.",
      },
    },
  },
};

function setPreset(name) {
  const editor = document.getElementById("event-json");
  editor.value = JSON.stringify(PRESETS[name], null, 2);
}

function updateTargetHint() {
  const hint = document.getElementById("ingest-target");
  if (isOperatorMode()) {
    const hasIngestKey = Boolean(getState().ingestKey);
    hint.className = hasIngestKey ? "callout callout-crit" : "callout callout-warn";
    hint.textContent = hasIngestKey
      ? "LIVE OPERATOR TARGET: POST /api/v1/events/cloudwatch — creates persistent PostgreSQL rows (no DELETE endpoint exists). Keys stay in tab memory only."
      : "OPERATOR MODE (no INGEST key provided): Switch back to Demo Mode to test safely, or enter an INGEST API key via Operator Mode.";
  } else {
    hint.className = "callout callout-ok";
    hint.textContent = "SAFE DEMO TARGET (DEMO DATA): POST /api/demo/events/cloudwatch — validated by the real CloudWatch normalizer, stored only in isolated ephemeral memory. Never writes to production PostgreSQL.";
  }
}

async function submitEvent() {
  const editor = document.getElementById("event-json");
  const out = document.getElementById("ingest-result");
  const btn = document.getElementById("submit-btn");
  clear(out);

  let parsed;
  try {
    parsed = JSON.parse(editor.value);
  } catch (err) {
    out.appendChild(el("div", { class: "callout callout-crit", text: `Invalid JSON: ${err.message}` }));
    return;
  }

  btn.disabled = true;
  try {
    const endpoint = isOperatorMode() ? "/api/v1/events/cloudwatch" : "/api/demo/events/cloudwatch";
    const res = await apiFetch(
      endpoint,
      { method: "POST", body: JSON.stringify(parsed) },
      { scope: "ingest" }
    );

    if (!res.ok) {
      const msg = res.data?.detail?.message || `Request failed (HTTP ${res.status}).`;
      out.appendChild(el("div", { class: "callout callout-crit", text: `${res.status === 0 ? "Network Error" : `HTTP ${res.status}`}: ${msg}` }));
      if (res.data?.detail?.errors) {
        out.appendChild(el("pre", { class: "json-view", text: JSON.stringify(res.data.detail.errors, null, 2) }));
      }
      return;
    }

    const d = res.data;
    out.appendChild(
      el("div", { class: `callout ${d.status === "duplicate" ? "callout-warn" : "callout-ok"}` }, [
        d.data_label ? el("span", { class: "demo-pill", text: d.data_label }) : null,
        " ",
        el("strong", { text: `HTTP ${res.status} — ${d.status.toUpperCase()}: ` }),
        el("span", { text: d.message }),
      ])
    );
    out.appendChild(
      el("div", { class: "meta-grid" }, [
        el("div", { class: "meta-item" }, [
          el("div", { class: "meta-label", text: "Status" }),
          el("div", { class: "meta-val" }, statusBadge(d.status)),
        ]),
        el("div", { class: "meta-item" }, [
          el("div", { class: "meta-label", text: "Event ID" }),
          el("div", { class: "meta-val mono", text: d.event_id }),
        ]),
        el("div", { class: "meta-item" }, [
          el("div", { class: "meta-label", text: "Deduplication Key" }),
          el("div", { class: "meta-val mono", text: d.deduplication_key }),
        ]),
        el("div", { class: "meta-item" }, [
          el("div", { class: "meta-label", text: "Incident" }),
          el("div", { class: "meta-val" }, el("a", { href: `/incidents/${encodeURIComponent(d.incident_id)}`, class: "mono", text: d.incident_id })),
        ]),
      ])
    );
  } finally {
    btn.disabled = false;
  }
}

initShell(updateTargetHint);
updateTargetHint();
setPreset("alarm");

document.getElementById("preset-alarm").addEventListener("click", () => setPreset("alarm"));
document.getElementById("preset-ok").addEventListener("click", () => setPreset("ok"));
document.getElementById("preset-dup").addEventListener("click", () => setPreset("duplicate"));
document.getElementById("submit-btn").addEventListener("click", submitEvent);
