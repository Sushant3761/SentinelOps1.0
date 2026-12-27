import {
  apiFetch,
  clear,
  el,
  formatTime,
  initShell,
  isOperatorMode,
  severityBadge,
  shortId,
  statusBadge,
} from "/static/common.js";

const PAGE_SIZE = 10;
let offset = 0;
let total = 0;
let hasMore = false;

async function loadIncidents() {
  const errBox = document.getElementById("list-error");
  clear(errBox);
  errBox.hidden = true;

  const q = document.getElementById("filter-q").value.trim();
  const severity = document.getElementById("filter-severity").value;
  const status = document.getElementById("filter-status").value;
  const sortBy = document.getElementById("sort-by").value || "opened_at";
  const sortOrder = document.getElementById("sort-order").value || "desc";

  const params = new URLSearchParams({
    limit: String(PAGE_SIZE),
    offset: String(offset),
    sort_by: sortBy,
    sort_order: sortOrder,
  });
  if (q) params.set("q", q);
  if (severity) params.set("severity", severity);
  if (status) params.set("status", status);

  const base = isOperatorMode() ? "/api/v1/incidents" : "/api/demo/incidents";
  const res = await apiFetch(`${base}?${params.toString()}`, {}, { scope: "read" });

  const tbody = document.getElementById("incidents-body");
  clear(tbody);

  if (!res.ok || !res.data) {
    errBox.hidden = false;
    const msg = res.data?.detail?.message || `Failed to load incidents (HTTP ${res.status}).`;
    errBox.textContent =
      res.status === 401 || res.status === 403
        ? `${msg} Check your READ API key or switch back to Demo Mode.`
        : msg;
    tbody.appendChild(
      el("tr", {}, el("td", { colspan: "7", class: "empty-state", text: "Unable to load incidents." }))
    );
    document.getElementById("page-info").textContent = "—";
    document.getElementById("prev-btn").disabled = true;
    document.getElementById("next-btn").disabled = true;
    return;
  }

  const items = res.data.items || [];
  total = res.data.total ?? items.length;
  hasMore = Boolean(res.data.has_more ?? offset + items.length < total);

  if (!items.length) {
    tbody.appendChild(
      el("tr", {}, el("td", { colspan: "7", class: "empty-state", text: "No incidents match the current filters." }))
    );
  } else {
    for (const inc of items) {
      tbody.appendChild(
        el("tr", {}, [
          el("td", { class: "col-alarm" }, [
            el("a", { href: `/incidents/${encodeURIComponent(inc.id)}`, class: "mono", text: inc.alarm_name }),
            el("div", { class: "dim mono", text: `${shortId(inc.source_event_id, 28)}${inc.data_label ? ` • ${inc.data_label}` : ""}` }),
          ]),
          el("td", {}, severityBadge(inc.severity)),
          el("td", {}, statusBadge(inc.status)),
          el("td", {}, statusBadge(inc.processing_status || "unknown")),
          el("td", {}, [
            statusBadge(inc.outbox_status || "none"),
            inc.queue_status ? el("div", { class: "dim mono", text: `q: ${inc.queue_status}` }) : null,
          ]),
          el("td", { class: "mono muted nowrap", text: inc.region }),
          el("td", { class: "mono muted nowrap", text: formatTime(inc.opened_at) }),
        ])
      );
    }
  }

  const start = total === 0 ? 0 : offset + 1;
  const end = Math.min(offset + items.length, total);
  document.getElementById("page-info").textContent = `Showing ${start}–${end} of ${total} (${sortBy} ${sortOrder})`;
  document.getElementById("prev-btn").disabled = offset <= 0;
  document.getElementById("next-btn").disabled = !hasMore;
}

initShell(() => {
  offset = 0;
  loadIncidents();
});

document.getElementById("filter-form").addEventListener("submit", (ev) => {
  ev.preventDefault();
  offset = 0;
  loadIncidents();
});
for (const id of ["filter-severity", "filter-status", "sort-by", "sort-order"]) {
  document.getElementById(id).addEventListener("change", () => {
    offset = 0;
    loadIncidents();
  });
}
document.getElementById("clear-btn").addEventListener("click", () => {
  document.getElementById("filter-q").value = "";
  document.getElementById("filter-severity").value = "";
  document.getElementById("filter-status").value = "";
  document.getElementById("sort-by").value = "opened_at";
  document.getElementById("sort-order").value = "desc";
  offset = 0;
  loadIncidents();
});
document.getElementById("prev-btn").addEventListener("click", () => {
  offset = Math.max(0, offset - PAGE_SIZE);
  loadIncidents();
});
document.getElementById("next-btn").addEventListener("click", () => {
  if (hasMore) {
    offset += PAGE_SIZE;
    loadIncidents();
  }
});

loadIncidents();
