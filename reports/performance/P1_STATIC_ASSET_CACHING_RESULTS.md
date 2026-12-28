# SentinelOps1.0 — P1: Static Asset Caching Results

> **Status:** Implemented and **locally verified** (unit tests + browser caching QA). **Production deployment & Render verification pending explicit approval** (do not deploy automatically).  
> **Immutable baseline reference:** `reports/performance/PERFORMANCE_BASELINE.md` and `reports/performance/baseline-results.json` (deployed commit `8d97270`).

---

## 1. Root Cause

In `sentinelops/ingestion/security.py`, `SecurityHeadersMiddleware` applied `Cache-Control: no-store` to API routes (`/api/v1/*`, `/api/demo/*`, `/api/system/*`) and CSP headers to UI routes, **but emitted no `Cache-Control` header for `/static/*` responses**.

Although Starlette's `StaticFiles` already returned `ETag` and `Last-Modified` headers, the missing `Cache-Control` header caused:
- `CF-Cache-Status: DYNAMIC` on Cloudflare/Render edge responses.
- Repeat browser requests back to the Render Free origin on every page load (`styles.css` P50 `223.29 ms`, max `2,280.96 ms`; `common.js` P50 `485.65 ms`, max `846.93 ms`).

---

## 2. Implementation Details

### Caching Policy
Added **only** in `sentinelops/ingestion/security.py` (`SecurityHeadersMiddleware`):

```text
Cache-Control: public, max-age=300, stale-while-revalidate=3600
```

Scoped strictly by four guards:
1. HTTP method is `GET` or `HEAD`.
2. Request path starts with `/static/`.
3. Extension is in `{".css", ".js", ".svg"}` (covers all 9 static assets: `styles.css`, 6 ES modules, `architecture.svg`, `favicon.svg`).
4. Response status is `200` or `304`, and no `cache-control` header is already present.

Explicitly preserved:
- `/api/v1/*`, `/api/demo/*`, `/api/system/*` → `Cache-Control: no-store` and `default-src 'none'; frame-ancestors 'none'`.
- HTML pages (`/`, `/dashboard`, `/incidents`, `/incidents/{id}`, `/ingest`) → unchanged (no `Cache-Control` added).
- Missing `/static/*` (`404`) → not publicly cached.
- All CSP, HSTS, `nosniff`, `DENY`, `Referrer-Policy`, `Permissions-Policy`, and Brotli compression behavior → unchanged.

### Asset Versioning Decision
HTML templates and JS ES module imports currently use unversioned `/static/*` URLs (no content hashes).  
- **Choice:** Short-TTL caching (`max-age=300`, `stale-while-revalidate=3600`) **without `immutable`**, combined with Starlette's existing `ETag`/`304` validation.
- **Rationale:** Adding a manual `?v=0.2.0` across 5 HTML templates and 5 JS module imports risks silent version skew if forgotten on future CSS/JS-only edits, whereas `max-age=300` naturally bounds staleness to 5 minutes without requiring extra build tooling or template rendering overhead. Automated content-hashed filenames should be introduced before ever upgrading to `max-age=31536000, immutable`.

---

## 3. Automated Test Verification

Added `test_static_asset_caching_headers_and_isolation()` in `sentinelops/tests/test_web_ui_and_demo.py` covering:
1. All 9 `/static/*` assets (`.css`, `.js`, `.svg`) return `200` with `Cache-Control: public, max-age=300, stale-while-revalidate=3600` (and no `immutable`).
2. `HEAD` and conditional `If-None-Match` (`304`) responses preserve the `Cache-Control` policy.
3. Correct MIME `Content-Type` headers, `ETag`, CSP (`default-src 'self'; script-src 'self'`), and all security headers remain intact.
4. Missing `/static/*.{js,css,svg}` return `404` without `Cache-Control`.
5. All 5 HTML pages do **not** inherit the static asset `Cache-Control` header.
6. `/api/system/capabilities`, `/api/demo/summary`, `/api/demo/incidents`, and unauthenticated `/api/v1/incidents` (`401`) retain `Cache-Control: no-store` and `default-src 'none'`.

### Exact Commands & Results
```powershell
.venv\Scripts\python.exe -m pytest sentinelops\tests\test_web_ui_and_demo.py sentinelops\tests\test_api_security.py -v
# 29 passed, 1 skipped, 1 warning in 4.75s

.venv\Scripts\python.exe -m compileall -q sentinelops
.venv\Scripts\python.exe -m pytest sentinelops\tests
# 113 passed, 42 skipped, 1 warning in 4.97s
```
*(42 PostgreSQL integration tests skipped locally because Docker Desktop is not running; zero existing tests modified or weakened.)*

---

## 4. Local Browser Verification (`http://127.0.0.1:8765`, zero-DB preview)

Tested in built-in browser subagent (`1280×800` desktop, `390×844` mobile, read-only GET navigation).  
*Note: The zero-DB preview raises on DB access, so `/health/ready` returned `500` as expected in preview mode; `/incidents/demo-001` API fetches returned `404` because demo seed IDs are UUIDs (e.g., `11111111-demo-4000-8000-000000000001`).*

### Cache Headers & Repeat-Visit Evidence

| Navigation Step | Time (GMT) | Static Assets Observed | Cache Evidence (`Date` header / network log) | API `Cache-Control` |
|---|---|---|---|---|
| 1st visit `/` | `07:06:34` | 5/5 fetched fresh | All 5 `/static/*` returned `200`, `public, max-age=300, stale-while-revalidate=3600`, `Date: 07:06:34` | `/api/system/capabilities`: `no-store` |
| 1st visit `/dashboard` | `07:06:53` | 1 fresh, **3 cached** | `dashboard.js` fresh (`07:06:53`); `styles.css`, `favicon.svg`, `common.js` kept `Date: 07:06:34` | `/api/demo/summary`, `/api/system/capabilities`: `no-store` |
| 1st visit `/incidents` | `07:07:06` | 1 fresh, **3 cached** | `incidents.js` fresh (`07:07:06`); `styles.css`, `favicon.svg`, `common.js` kept `Date: 07:06:34` | `/api/demo/incidents`: `no-store` |
| 1st visit `/incidents/demo-001` | `07:07:16` | 1 fresh, **3 cached** | `incident_detail.js` fresh (`07:07:16`); `styles.css`, `favicon.svg`, `common.js` kept `Date: 07:06:34` | `/api/system/capabilities`, `/api/demo/*`: `no-store` |
| 1st visit `/ingest` | `07:07:28` | 1 fresh, **3 cached** | `ingest.js` fresh (`07:07:28`); `styles.css`, `favicon.svg`, `common.js` kept `Date: 07:06:34` | *(none)* |
| Repeat visit `/` (link) | `07:07:41` | 0 fresh, **5/5 cached** | All 5 `/static/*` kept `Date: 07:06:34` (API fetched fresh at `07:07:41`) | `/api/system/capabilities`: `no-store` |
| Repeat visit `/dashboard` (link) | `07:07:59` | 0 fresh, **4/4 cached** | `styles.css` & `favicon.svg` **omitted** from network log; `dashboard.js` (`07:06:53`) & `common.js` (`07:06:34`) kept cached `Date` | `/api/demo/summary`, `/api/system/capabilities`: `no-store` |
| Normal `reload()` `/dashboard` | `07:08:11` | 0 fresh, **4/4 cached** | All 4 `/static/*` kept original `Date` headers (no `If-None-Match` sent); HTML & APIs fetched fresh at `07:08:11` | `/api/demo/summary`, `/api/system/capabilities`: `no-store` |

- **CSP violations / JS runtime errors:** `0` across all 5 pages.
- **Mobile `390×844`:** `/` and `/dashboard` both measured `html`/`body`/`main` width = `375.2px` (`390px` minus scrollbar) — **no horizontal overflow**.

---

## 5. Before-and-After Comparison Table

| Metric | Environment | Method | Baseline | After | Improvement |
|---|---|---|---:|---:|---:|
| CSS P50 (`/static/styles.css`) | Render Free | `httpx`, `n=10` | `223.29 ms` | `TBD (pending deploy)` | `TBD` |
| JS P50 (`/static/common.js`) | Render Free | `httpx`, `n=10` | `485.65 ms` | `TBD (pending deploy)` | `TBD` |
| JS P50 (`/static/dashboard.js`) | Render Free | `httpx`, `n=10` | `160.90 ms` | `TBD (pending deploy)` | `TBD` |
| CSS P95 (`/static/styles.css`) | Render Free | `httpx`, `n=10` | `1,469.15 ms` | `TBD (pending deploy)` | `TBD` |
| JS P95 (`/static/common.js`) | Render Free | `httpx`, `n=10` | `776.09 ms` | `TBD (pending deploy)` | `TBD` |
| Repeat-visit `/static/*` origin fetches (`/` normal nav) | Local Browser | Same browser session (`1280×800`) | `NOT MEASURED` *(no pre-P1 local run)* | **`0` fresh origin fetches** *(5/5 cached; post-implementation observation)* | `NOT VERIFIED` *(no comparable pre-P1 local baseline)* |
| Repeat-visit `/static/*` origin fetches (`/dashboard` reload) | Local Browser | Same browser session (`1280×800`) | `NOT MEASURED` *(no pre-P1 local run)* | **`0` fresh origin fetches** *(4/4 cached; post-implementation observation)* | `NOT VERIFIED` *(no comparable pre-P1 local baseline)* |
| Repeat-visit transferred bytes (Browser) | Local Browser | Same browser session | `NOT MEASURED` (`page.evaluate` disabled) | `NOT MEASURED` (`page.evaluate` disabled) | `NOT MEASURED` |
| Cloudflare CDN cache status (`CF-Cache-Status`) | Render Free | `curl`/`httpx` | `DYNAMIC` | `TBD (pending deploy)` | `TBD` |

> **Important methodological note:**  
> - The local browser results (`5/5` cached on repeat `/` navigation and `4/4` cached on `/dashboard` reload within `max-age=300`) are **post-implementation observations**, **not** verified `100%` before-and-after percentage improvements, because no comparable local pre-P1 browser baseline was captured before modifying `security.py`.  
> - **Do not compare local measurements against Render measurements.** Render Free HTTP P50/P95 comparisons remain `TBD` until this change is approved, committed, deployed, and re-measured with `baseline_http.py`.  
> - `httpx` does **not** implement browser HTTP caching, so post-deploy `httpx` P50/P95 will measure **only** any Cloudflare edge caching change (`CF-Cache-Status: HIT` vs `DYNAMIC`) — browser repeat-visit savings must be measured separately in a real browser.  
> - Local `webview_browser` does not expose `fromMemoryCache`/`fromDiskCache` or `transferSize` directly; exact repeat-visit **byte** reduction is honestly marked `NOT MEASURED`.

---

## 6. Production Verification Procedure (Run After Approved Deploy — GET Only)

1. Verify headers on static assets (expect `Cache-Control: public, max-age=300, stale-while-revalidate=3600`, `ETag`, `Content-Encoding: br`, strict CSP, and observe whether Cloudflare transitions `CF-Cache-Status` from `DYNAMIC` to `HIT`):
   ```powershell
   foreach ($p in @('/static/styles.css','/static/common.js','/static/dashboard.js','/static/favicon.svg','/static/architecture.svg')) {
     Write-Output "=== $p ==="
     curl.exe -sS -I --max-time 20 "https://sentinelops1-api.onrender.com$p" | Select-String -Pattern "^(HTTP/|cache-control|etag|cf-cache-status|content-type|content-security-policy|x-content-type-options|strict-transport-security)"
   }
   ```
2. Verify HTML pages remain without the static `Cache-Control` header:
   ```powershell
   foreach ($p in @('/','/dashboard','/incidents','/ingest')) {
     curl.exe -sS -I --max-time 20 "https://sentinelops1-api.onrender.com$p" | Select-String -Pattern "^(HTTP/|cache-control|content-security-policy)"
   }
   ```
3. Verify API responses retain `Cache-Control: no-store`:
   ```powershell
   curl.exe -sS -i --max-time 20 "https://sentinelops1-api.onrender.com/api/system/capabilities" | Select-String -Pattern "^(HTTP/|cache-control|content-security-policy|x-ratelimit)"
   curl.exe -sS -i --max-time 20 "https://sentinelops1-api.onrender.com/api/demo/summary" | Select-String -Pattern "^(HTTP/|cache-control|content-security-policy|x-ratelimit)"
   ```
4. Re-run `baseline_http.py` (saving to a **new** file, never overwriting `baseline-results.json`) with identical `n=10` / `n=20` settings and compute percentage deltas using the baseline formulas.
5. Verify in Chrome DevTools (`Network` tab, Disable Cache **unchecked**) that repeat navigation within 5 minutes serves `/static/*` from `(memory cache)` / `(disk cache)`, and confirm no CDN/browser staleness issues after a subsequent deploy.

---

## 7. Limitations

- **Not yet deployed to Render:** Production HTTP before/after percentages and `CF-Cache-Status` (`HIT` vs `DYNAMIC`) cannot be claimed yet.
- **No `page.evaluate` / DevTools protocol access in built-in browser tool:** `transferSize` bytes and explicit `fromDiskCache`/`fromMemoryCache` booleans are marked `NOT MEASURED`.
- **Local Docker Desktop stopped:** 42 PostgreSQL integration tests skipped locally (CI will verify them on PR).
- **No content-hashed filenames yet:** Appropriate for `max-age=300`, not for `max-age=31536000, immutable`.
