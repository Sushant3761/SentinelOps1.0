# SentinelOps1.0 — P1 Static Asset Caching Production Verification

> **Production URL:** `https://sentinelops1-api.onrender.com`  
> **Deployed commit verified:** `e7f9df579bdf39e915eae52ac53c7ffdb6f016c6` (PR #5 merged `2026-12-28T07:16:20Z`; static `Last-Modified: Mon, 28 Dec 2026 07:16:27 GMT`)  
> **Baseline commit (immutable):** `8d97270135ca2800cfae35c51681c828be22e94c` (`reports/performance/baseline-results.json`)  
> **Machine-readable results:** `reports/performance/p1-production-results.json` (`121,997` bytes)  
> **Safety:** `GET` and `HEAD` requests only; zero writes, zero DB/env/code changes, zero credentials used.

---

## 1. Executive Summary

- **Deployment match:** **PASS** — Render is serving merged PR #5 (`e7f9df5`).
- **Static cache header verification rate:** **`9/9 (100.0%)`** — all CSS, JS, and SVG assets return `Cache-Control: public, max-age=300, stale-while-revalidate=3600` on `GET (200)`, `HEAD (200)`, and conditional `If-None-Match (304)`.
- **Isolation & security headers:** **PASS** — all 3 missing static `404`s and all 5 HTML pages have **no** `Cache-Control` header; all 4 tested API endpoints retain `Cache-Control: no-store` and `default-src 'none'`; CSP, HSTS, `nosniff`, `DENY`, `Referrer-Policy`, and `Permissions-Policy` passed `100%`.
- **Browser cache reuse:** **PASS** — repeat navigation to `/` (`0` fresh / `5` cached), repeat link navigation to `/dashboard` (`0` fresh / `4` cached), and normal `reload()` on `/dashboard` (`0` fresh / `4` cached) reused all `/static/*` assets within the 300s `max-age` window while fetching fresh HTML and API responses.
- **Cloudflare CDN edge caching:** **`DYNAMIC` on 100% of responses** — Render's Cloudflare proxy layer did **not** edge-cache `/static/*` based on the origin `Cache-Control` header alone.
- **Regressions:** **None** functionally (`0.0%` HTTP error rate across all `220` measured benchmark requests; `0` CSP violations; `0` JS console errors; `0` mobile overflow at `390×844`). Tail-latency spikes in `httpx` are consistent with Render Free origin/internet jitter (explained honestly in Section 4).

---

## 2. Static Asset, HTML, API & Security Header Verification

### All 9 Static Assets (`9/9` PASS)

| Asset | `GET` | `HEAD` | `304` (`If-None-Match`) | `Content-Type` | `Cache-Control` (`GET`/`HEAD`/`304`) | Security & CSP | `CF-Cache-Status` | Wire Bytes (`br`) |
|---|---:|---:|---:|---|---|---|---|---:|
| `/static/styles.css` | `200` | `200` | `304` | `text/css; charset=utf-8` | `public, max-age=300, stale-while-revalidate=3600` | PASS | `DYNAMIC` | `4,648` |
| `/static/common.js` | `200` | `200` | `304` | OK (JS) | `public, max-age=300, stale-while-revalidate=3600` | PASS | `DYNAMIC` | `2,925` |
| `/static/landing.js` | `200` | `200` | `304` | OK (JS) | `public, max-age=300, stale-while-revalidate=3600` | PASS | `DYNAMIC` | `1,014` |
| `/static/dashboard.js` | `200` | `200` | `304` | OK (JS) | `public, max-age=300, stale-while-revalidate=3600` | PASS | `DYNAMIC` | `2,382` |
| `/static/incidents.js` | `200` | `200` | `304` | OK (JS) | `public, max-age=300, stale-while-revalidate=3600` | PASS | `DYNAMIC` | `1,496` |
| `/static/incident_detail.js` | `200` | `200` | `304` | OK (JS) | `public, max-age=300, stale-while-revalidate=3600` | PASS | `DYNAMIC` | `3,322` |
| `/static/ingest.js` | `200` | `200` | `304` | OK (JS) | `public, max-age=300, stale-while-revalidate=3600` | PASS | `DYNAMIC` | `1,838` |
| `/static/architecture.svg` | `200` | `200` | `304` | `image/svg+xml` | `public, max-age=300, stale-while-revalidate=3600` | PASS | `DYNAMIC` | `1,330` |
| `/static/favicon.svg` | `200` | `200` | `304` | `image/svg+xml` | `public, max-age=300, stale-while-revalidate=3600` | PASS | `DYNAMIC` | `251` |

### Missing Static Assets (`3/3` PASS)
- `/static/does-not-exist.js` → `404`, `Cache-Control: None`
- `/static/missing.css` → `404`, `Cache-Control: None`
- `/static/missing.svg` → `404`, `Cache-Control: None`

### HTML Pages (`5/5` PASS — no static `Cache-Control`)
- `/`, `/dashboard`, `/incidents`, `/incidents/demo-001`, `/ingest` → all `200`, `Cache-Control: None`, `CF-Cache-Status: DYNAMIC`, strict UI CSP (`default-src 'self'; script-src 'self'; ...`) + all security headers PASS.

### API Endpoints (`4/4` PASS — retained `no-store`)
- `/api/system/capabilities` → `200`, `Cache-Control: no-store`, `default-src 'none'`, security headers PASS.
- `/api/demo/summary` → `200`, `Cache-Control: no-store`, `default-src 'none'`, security headers PASS.
- `/api/demo/incidents` → `200`, `Cache-Control: no-store`, `default-src 'none'`, security headers PASS.
- `/api/v1/incidents` (unauthenticated) → `401`, `Cache-Control: no-store`, `default-src 'none'`, security headers PASS.

---

## 3. Baseline-Matched HTTP Benchmark (`httpx`, identical methodology)

Matched `baseline_http.py` parameters exactly: `httpx.Client` HTTP/1.1 keep-alive, `Accept-Encoding: gzip, deflate, br`, `1` warm-up + `n=20` measured GETs (primary) / `n=10` (supplementary), `0.25s` inter-request sleep, zero concurrency.  
Formula: `Latency reduction (%) = ((Baseline - New) / Baseline) × 100` *(positive = faster, negative = slower)*.

### Static Assets (Focus of P1, `n = 10` each)

| Asset | Baseline P50 | After P50 | P50 Change | Baseline P95 | After P95 | P95 Change | Error % | `CF-Cache-Status` |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `/static/styles.css` | `223.29 ms` | `159.14 ms` | `+28.73%` | `1,469.15 ms` | `161.41 ms` | `+89.01%` | `0.0%` | `DYNAMIC (10/10)` |
| `/static/common.js` | `485.65 ms` | `159.36 ms` | `+67.19%` | `776.09 ms` | `188.15 ms` | `+75.76%` | `0.0%` | `DYNAMIC (10/10)` |
| `/static/dashboard.js` | `160.90 ms` | `159.58 ms` | `+0.82%` | `242.12 ms` | `644.81 ms` | `-166.32%` | `0.0%` | `DYNAMIC (10/10)` |

### All Other Benchmarked Endpoints (`0.0%` error rate across all 220 measured requests)

| Endpoint | `n` | Baseline P50 | After P50 | P50 Change | Baseline P95 | After P95 | P95 Change | `CF-Cache-Status` |
|---|---:|---:|---:|---:|---:|---:|---:|---|
| `/health/live` | `20` | `162.31 ms` | `218.34 ms` | `-34.52%` | `273.70 ms` | `950.49 ms` | `-247.27%` | `DYNAMIC (20/20)` |
| `/health/ready` | `20` | `324.79 ms` | `280.83 ms` | `+13.53%` | `577.71 ms` | `596.90 ms` | `-3.32%` | `DYNAMIC (20/20)` |
| `/api/system/capabilities` | `20` | `166.06 ms` | `159.60 ms` | `+3.89%` | `544.09 ms` | `823.94 ms` | `-51.43%` | `DYNAMIC (20/20)` |
| `/` | `20` | `159.44 ms` | `159.25 ms` | `+0.12%` | `274.76 ms` | `470.31 ms` | `-71.17%` | `DYNAMIC (20/20)` |
| `/dashboard` | `20` | `159.85 ms` | `159.25 ms` | `+0.38%` | `284.24 ms` | `952.53 ms` | `-235.11%` | `DYNAMIC (20/20)` |
| `/incidents` | `20` | `160.52 ms` | `159.99 ms` | `+0.33%` | `749.78 ms` | `2,882.86 ms` | `-284.49%` | `DYNAMIC (20/20)` |
| `/incidents/demo-001` | `20` | `159.32 ms` | `159.59 ms` | `-0.17%` | `1,990.03 ms` | `1,218.05 ms` | `+38.79%` | `DYNAMIC (20/20)` |
| `/ingest` | `20` | `252.02 ms` | `174.33 ms` | `+30.83%` | `1,260.40 ms` | `1,428.46 ms` | `-13.33%` | `DYNAMIC (20/20)` |
| `/api/demo/summary` | `10` | `159.28 ms` | `173.90 ms` | `-9.18%` | `617.64 ms` | `1,159.08 ms` | `-87.66%` | `DYNAMIC (10/10)` |
| `/api/demo/incidents` | `10` | `160.17 ms` | `210.51 ms` | `-31.43%` | `244.06 ms` | `642.71 ms` | `-163.34%` | `DYNAMIC (10/10)` |
| `/api/demo/incidents/11111111-demo-4000-8000-000000000001` | `10` | `169.30 ms` | `376.79 ms` | `-122.56%` | `746.87 ms` | `991.22 ms` | `-32.72%` | `DYNAMIC (10/10)` |

---

## 4. Honest Interpretation — Why `httpx` Numbers Are NOT Causal CDN Speedups

- **`httpx` does not implement browser HTTP caching**, and **Cloudflare returned `CF-Cache-Status: DYNAMIC` on `100%` of responses** (both before and after P1).
- Therefore, although `/static/styles.css` P50/P95 and `/static/common.js` P50/P95 dropped in this run, **unmodified control endpoints** showed comparable bidirectional jitter (`/health/live` P95 `-247.27%`, `/incidents` P95 `-284.49%`, `/incidents/demo-001` P95 `+38.79%`, `/dashboard.js` P95 `-166.32%`).
- **Do not claim the `httpx` `+28.73%` / `+67.19%` reductions as causal P1 latency improvements on a resume.** Those reflect Render Free shared-CPU / network variance. The **real, verified win of P1** is **eliminating repeat origin fetches in browsers** within the `max-age=300` window (Section 5).

---

## 5. Live Browser Verification (`https://sentinelops1-api.onrender.com`)

Desktop `1280×800` + Mobile `390×844` (read-only GET navigation; `0` CSP violations; `0` JS console errors):

| Step | Time (GMT) | Static Assets Fresh / Cached | Evidence (`Date` response header) |
|---|---|---|---|
| 1st visit `/` | `07:20:20` | `5` fresh / `0` cached | All 5 `/static/*` returned `200`, `public, max-age=300, stale-while-revalidate=3600`, `Date: 07:20:20` |
| `/dashboard` (link) | `07:20:43` | `1` fresh / `3` cached | `dashboard.js` fresh (`07:20:43`); `styles.css`, `favicon.svg`, `common.js` reused (`07:20:20`) |
| `/incidents` (link) | `07:20:53` | `1` fresh / `3` cached | `incidents.js` fresh (`07:20:53`); `styles.css`, `favicon.svg`, `common.js` reused (`07:20:20`) |
| `/incidents/demo-001` | `07:21:05` | `1` fresh / `3` cached | `incident_detail.js` fresh (`07:21:05`); `styles.css`, `favicon.svg`, `common.js` reused (`07:20:20`); expected `404` (`no-store`) on demo-001 API fetches |
| `/ingest` | `07:21:19` | `1` fresh / `3` cached | `ingest.js` fresh (`07:21:19`); `styles.css`, `favicon.svg`, `common.js` reused (`07:20:20`) |
| Repeat `/` (link) | `07:21:46` | **`0` fresh / `5` cached** | All 5 `/static/*` kept `Date: 07:20:20`; HTML + `/api/system/capabilities` + `/health/ready` fetched fresh (`07:21:46`) |
| Repeat `/dashboard` (link) | `07:21:59` | **`0` fresh / `4` cached** | `styles.css`, `favicon.svg`, `common.js` (`07:20:20`) & `dashboard.js` (`07:20:43`) reused; HTML + APIs fetched fresh (`07:21:59`) |
| Repeat `/dashboard` (`reload()`) | `07:22:14` | **`0` fresh / `4` cached** | All 4 `/static/*` reused (`07:20:20` / `07:20:43`); HTML + APIs fetched fresh (`07:22:14`) |

- **Repeat-visit browser asset origin requests:** `0` fresh `/static/*` origin fetches on repeat `/` (`5/5` reused), repeat `/dashboard` link (`4/4` reused), and normal `reload()` on `/dashboard` (`4/4` reused).
- **Repeat-visit transferred bytes:** **`NOT MEASURED`** (`webview_browser` does not expose `transferSize`, `fromDiskCache`, or `fromMemoryCache`).
- **Mobile `390×844`:** `/` and `/dashboard` both measured `html`/`body`/`main` width = `375.20px` — **zero horizontal overflow**.

---

## 6. Limitations & Next Steps

1. **No Cloudflare edge caching (`CF-Cache-Status: DYNAMIC`):** Render's managed Cloudflare layer did not serve `HIT` for `/static/*`. Edge caching would require Cloudflare/custom-domain page rules (not available on the default `onrender.com` subdomain without extra setup).
2. **Browser cache internals (`NOT MEASURED`):** Exact `fromDiskCache`/`fromMemoryCache` flags and `transferSize` bytes were not exposed by `webview_browser`.
3. **Render Free jitter:** `n=10`/`n=20` HTTP latency comparisons show wide P95 variance across both control and static endpoints; no synthetic latency-reduction claim should be made from `httpx` alone.
4. **No application regressions:** All functional, security, CSP, and isolation checks passed `100%`. Next high-impact optimization candidates from the baseline remain **P3** (remove wasted `latest_run` query on 3 `/api/v1/incidents/{id}/*` endpoints) and **P2** (consolidate `get_dashboard_summary()` from 12 SQL round trips).
