# Environment variables — changes of 2026-12-02 and full reference

Files that must stay in sync with the code:

| File | Role |
|---|---|
| `.env` | Real values, used by the running backend. **Contains secrets, never share.** |
| `env_example` | Template to copy to `.env` on a new machine (dummy values). |
| `app/core/config.py` | Reads every variable except `DATABASE_URL` (defaults live here). Every value is validated at start-up: a wrong value stops the backend with a message naming the variable. |
| `app/core/database.py` | Reads `DATABASE_URL`. |

`Backend Waveform Viewer.env` is an **old copy** (old `BMKG_URL`, no new options). The code
never reads it. It is not updated; delete it or replace its content with `.env`.

After changing `.env`, **restart the backend**. `uvicorn --reload` only reloads on code changes.

---

## 1. Changed variables

### `BMKG_URL`  (value changed, code made tolerant)

| | |
|---|---|
| Before | `http://fdsn-host.example:8081/fdsnws/dataselect/1/queryauth` (**wrong**) |
| Now | `http://fdsn-host.example:8081` |
| Rule | **Base URL only**: `scheme://host:port` (an optional path prefix is allowed, e.g. `https://host/seis`). |

Why: ObsPy appends `/fdsnws/<service>/1/...` itself. When a username/password is set it
automatically uses `.../dataselect/1/queryauth` and answers the server's **HTTP Digest**
challenge (the browser pop-up). Giving the full endpoint made ObsPy look for
`.../queryauth/fdsnws/...` and fail with `No FDSN services could be discovered`.

Code sync: `normalize_base_url()` in `app/core/fdsn_client.py`. If `BMKG_URL` still contains
`/fdsnws...`, the path is cut off and a warning is written to the log. If `BMKG_URL` is
empty, the first FDSN call raises `BMKG_URL belum dikonfigurasi di .env`.

Accepted examples:

| Value | Result |
|---|---|
| `http://fdsn-host.example:8081` | OK |
| `http://fdsn-host.example:8081/` | OK (trailing slash removed) |
| `https://geof.bmkg.go.id` | OK (previous server) |
| `http://host:8081/fdsnws/dataselect/1/queryauth` | Works, but logs a warning; fix the value |

Related variables: `BMKG_USERNAME` and `BMKG_PASSWORD` (both set = Digest auth + `queryauth`;
unset = anonymous, the server answers 403 for restricted data), `FDSN_TIMEOUT_SECONDS`,
`MAX_DOWNLOAD_ATTEMPTS`, `RETRY_DELAY_SECONDS` (unchanged).

### `DATABASE_URL`  (value changed)

| | |
|---|---|
| Before | `mysql+pymysql://root:<root password>@localhost:3306/seisviewer` |
| Now | `mysql+pymysql://seisviewer_app:<random password>@localhost:3306/seisviewer` |

`seisviewer_app` has `SELECT, INSERT, UPDATE, DELETE, CREATE, ALTER, DROP, INDEX, REFERENCES`
on `seisviewer.*` **only**. It cannot read other databases, `mysql.user`, or create users.
The SQL to create it is in the comment above `DATABASE_URL` in `env_example`.
Code: `app/core/database.py` (unchanged); only the value changed.

---

## 2. New variables

All variables below are read in `app/core/config.py`, have a default (so they are optional),
and are present as **active lines** in both `.env` and `env_example`. Invalid values stop the
backend at startup with a clear error (integers are validated; booleans are not).

Round 1 (cache correctness): the first six rows. Round 2 (downloads and limits): `PARTIAL_WINDOW_DOWNLOAD`
and the nine limit variables at the end of the table. Round 2 also changed the defaults of
`LIVE_WINDOW_CACHE_TTL_SECONDS` (120 → 300) and `LIVE_WINDOW_CACHE_MAX_ENTRIES` (60 → 200).

| Variable | Default | Valid values | What it does | Used by |
|---|---|---|---|---|
| `CACHE_SETTLE_SECONDS` | `3600` | integer ≥ 0 | A waveform window is saved permanently (disk + MySQL) only when it ended more than this many seconds ago. Newer windows are kept in RAM only, because the server may not have all data yet. `0` = save immediately (old behaviour, can store partial data as "complete"). | `waveform_provider_service.py` (`_is_settled`) |
| `LIVE_WINDOW_CACHE_TTL_SECONDS` | `300` | integer ≥ 0 | How long data that is kept in RAM only (not-yet-settled windows and the requested part of a window, see `PARTIAL_WINDOW_DOWNLOAD`) stays available. Long enough for download → load → spectrogram/PSD of one view. | `ttl_cache.py` (`live_window_cache`) |
| `LIVE_WINDOW_CACHE_MAX_ENTRIES` | `200` | integer ≥ 1 | Maximum number of such pieces in RAM (one per channel per window). | `ttl_cache.py` |
| `NO_DATA_CACHE_TTL_SECONDS` | `120` | integer ≥ 0 | How long a "server has no data" answer is remembered, so empty channels are not requested again on every load. `0` = never remembered. | `ttl_cache.py` (`no_data_cache`) |
| `NO_DATA_CACHE_MAX_ENTRIES` | `500` | integer ≥ 1 | Maximum remembered "no data" answers. | `ttl_cache.py` |
| `HVSR_BOUNDED_PEAK_SEARCH` | `false` | `true`/`1`/`yes`/`on` = on (any letter case); anything else = off | `false`: standard hvsrpy peak search. `true`: peak search limited to fp/2 … 2·fp (an application heuristic, **not** a standard method; changes peak/fn values). It is part of the HVSR cache key. | `hvsr_service.py`, `routers/hvsr.py` |

| `PARTIAL_WINDOW_DOWNLOAD` | `true` | `true`/`1`/`yes`/`on` = on (any letter case); anything else = off | `true`: only the part of a cache window that was requested is downloaded (a 5-minute view downloads 5 minutes, not 1 hour; measured 1.1 s instead of 7.2 s per channel). That part is kept in RAM only; the permanent cache (disk + MySQL) is filled only by **full** windows that are settled. `false`: always download one full window (old behaviour). | `waveform_provider_service.py` (`_effective_range`) |
| `MAX_REQUEST_DURATION_SECONDS` | `86400` | integer ≥ 1 | Longest time range of one waveform request. Longer requests are rejected with HTTP 400 *before* any download (a 6-year request would have meant 52,608 hourly downloads per channel). | `waveform_provider_service.py` (`_validate_range`) |
| `MAX_CONCURRENT_DOWNLOADS` | `8` | integer ≥ 1 | How many FDSN downloads may run at the same time; the rest wait. Protects the FDSN server and backend threads. | `waveform_service.py` (`_DOWNLOAD_SLOTS`) |
| `MAX_UPLOAD_BYTES` | `200000000` | integer ≥ 1 (bytes) | Largest MiniSEED upload. Too large → HTTP 413. Also used (with `MAX_STATIONXML_BYTES`) by the Content-Length check in `main.py`, which refuses a clearly oversized upload before reading it. | `routers/upload.py`, `main.py` |
| `MAX_STATIONXML_BYTES` | `50000000` | integer ≥ 1 (bytes) | Largest StationXML upload. | `routers/upload.py`, `main.py` |
| `MAX_UPLOAD_SESSIONS` | `10` | integer ≥ 1 | Upload sessions kept in RAM. When full, the session unused for the longest time is dropped. | `upload_storage.py` |
| `UPLOAD_SESSION_TTL_SECONDS` | `21600` | integer ≥ 60 | A session idle longer than this (6 h) is deleted by the periodic sweep. | `upload_storage.py`, `main.py` |
| `PROCESSING_CACHE_MAX_TOTAL_BYTES` | `1000000000` | integer ≥ 1 (bytes) | Size limit of the **whole** processing cache; oldest entries are dropped to stay under it. (`PROCESSING_CACHE_MAX_SIZE_BYTES` limits only a single entry.) | `processing_cache.py` |
| `MAX_EXPORT_TRACES` | `500` | integer ≥ 1 | Most traces in one MiniSEED export (also the maximum length of the `stations`, `channels` and `traces` lists). | `models/download.py`, `miniseed_export_service.py` |

Why `MAX_ENTRIES` must be ≥ 1: with 0 the cache tries to evict from an empty store and crashes.

Limits that are **not** configurable (fixed in the request models): at most 10 operations per
`/process` request, filter `corners` between 1 and 16, `max_points` between 1 and 1,000,000
(`0` used to crash the server). A violation returns HTTP 422.

Memory note: the worst case for uploads is about `MAX_UPLOAD_SESSIONS × MAX_UPLOAD_BYTES` of files
(before ObsPy expands them to arrays, which can be several times larger). Lower `MAX_UPLOAD_SESSIONS`
on a small machine.

### 2b. Added in the second round (security/performance fixes)

| Variable | Default | Valid values | What it does | Used by |
|---|---|---|---|---|
| `ENABLE_API_DOCS` | `true` (set to `false` in `.env` and `env_example`) | `true`/`1`/`yes`/`on` = on; anything else = off | `false` turns off `/docs`, `/redoc` and `/openapi.json`, so the list of endpoints is not public. Set `true` on a development machine when you want the interactive docs. | `main.py` |
| `SPECTROGRAM_MAX_CELLS` | `8000000` | integer ≥ 0 | A spectrogram larger than this (frequency rows × time columns; at 100 Hz roughly ranges over 3 h) is computed in chunks and its frequency rows are reduced to screen resolution (maximum of each group, so peaks stay visible). A 1-day spectrogram used ~1.3 GB RAM, now ~290 MB. Smaller spectrograms are drawn exactly as before. `0` = always full resolution (old behaviour). | `routers/spectrogram.py` |

Also changed in this round: all existing numeric variables are now validated with a minimum
(for example `MAX_DOWNLOAD_ATTEMPTS ≥ 1`, `PROCESSING_SWEEP_INTERVAL_SECONDS ≥ 1`, every
`*_MAX_ENTRIES ≥ 1`). Values that worked before still work; values that used to crash later
(0 entries, text instead of a number) now stop the backend at start-up with a clear message.

---

## 3. Complete reference of all backend variables

Required = no default in code; the backend refuses to start (or fails on first use) without it.

### Connection and security
| Variable | Default | Notes |
|---|---|---|
| `DATABASE_URL` | **required** | SQLAlchemy URL. Use the limited user (section 1). |
| `BMKG_URL` | **required** | Base URL only (section 1). |
| `BMKG_USERNAME` / `BMKG_PASSWORD` | none | Both → Digest auth. |
| `CORS_ORIGINS` | `http://localhost:5173,http://127.0.0.1:5173,http://localhost:5174,http://127.0.0.1:5174` | Comma separated browser origins. `.env` also lists `https://viewer.example.com`; remove it if that deployment no longer exists. Credentials (cookies) are not allowed cross-origin; the frontend does not use any. |
| `ENABLE_API_DOCS` | `true` | Section 2b. |

### Display and cache windows
| Variable | Default | Notes |
|---|---|---|
| `MAX_DISPLAY_POINTS` | **required** (`150000`) | Decimation starts above this many raw points. Keep it consistent with `MAX_POINTS` (75000) in the frontend `waveformApi.js`. Lower = lighter pages. |
| `CACHE_WINDOW_SECONDS` | **required** (`3600`) | Width of one permanent cache window (UTC aligned). With `PARTIAL_WINDOW_DOWNLOAD=true` a short view only downloads the part it needs; whole windows are downloaded (and stored permanently) only when a request covers them. |
| `HOURLY_CACHE_CLEAR_TIME` | **required** (`00:00`) | `HH:MM`, 24 h, two digits. Daily wipe of the whole waveform and response cache. |
| `CACHE_CLEANUP_RETRY_SECONDS` | `3600` | Wait before retrying a failed cleanup. |

### FDSN download
| Variable | Default | Notes |
|---|---|---|
| `FDSN_TIMEOUT_SECONDS` | `20` | Per request. |
| `MAX_DOWNLOAD_ATTEMPTS` | `3` | Total tries for timeouts/connection errors (not for "no data" or auth errors). |
| `RETRY_DELAY_SECONDS` | `2` | Pause between tries. |
| `GAP_THRESHOLD_PERCENT` | `30` | 0–100. Only used to log significant gaps. |

### In-memory caches (RAM, lost on restart)
| Variable | Default |
|---|---|
| `PROCESSING_CACHE_TTL_SECONDS` / `_MAX_ENTRIES` / `_MAX_SIZE_BYTES` | `300` / `20` / `200000000` (size limit is **per entry**) |
| `PROCESSING_CACHE_MAX_TOTAL_BYTES` | `1000000000` (limit of the **whole** cache; new, section 2) |
| `RESPONSE_CACHE_TTL_SECONDS` / `_MAX_ENTRIES` | `300` / `20` |
| `PSD_CACHE_TTL_SECONDS` / `_MAX_ENTRIES` | `300` / `20` |
| `SPECTROGRAM_CACHE_TTL_SECONDS` / `_MAX_ENTRIES` | `300` / `20` |
| `HVSR_CACHE_TTL_SECONDS` / `_MAX_ENTRIES` | `300` / `20` |
| `PROCESSING_SWEEP_INTERVAL_SECONDS` | `60` (how often expired entries are removed) |

### Analysis
| Variable | Default | Notes |
|---|---|---|
| `PPSD_LENGTH_SECONDS` | `300` | Shorter waveforms are rejected for PSD. |
| `PPSD_OVERLAP` | `0.5` | 0–1. |
| `HVSR_WINDOW_SECONDS` | `60` | |
| `HVSR_FMIN` / `HVSR_FMAX` | `0.1` / `50` | Hz; fmax is clamped to Nyquist. |
| `HVSR_REJECTION_ENABLED` | `false` | Window rejection (Cox et al. 2020). |
| `HVSR_BOUNDED_PEAK_SEARCH` | `false` | New (section 2). |
| `SPECTROGRAM_MAX_CELLS` | `8000000` | Section 2b. |

### Limits and partial downloads (new, section 2)
`PARTIAL_WINDOW_DOWNLOAD`, `MAX_REQUEST_DURATION_SECONDS`, `MAX_CONCURRENT_DOWNLOADS`, `MAX_UPLOAD_BYTES`,
`MAX_STATIONXML_BYTES`, `MAX_UPLOAD_SESSIONS`, `UPLOAD_SESSION_TTL_SECONDS`, `MAX_EXPORT_TRACES`
(defaults and meaning in section 2).

---

## 4. Frontend variables (no change)

I did not add or change any frontend variable. Current ones (all present in `.env` and `env_example`):

| Variable | Used in | Meaning |
|---|---|---|
| `VITE_API_URL` | `src/api/apiConfig.js` | Backend URL, default `http://127.0.0.1:8000`. |
| `VITE_APP_BASE_PATH` | `vite.config.js` | Base path of the built site, default `/`. |
| `VITE_MONITORING_STATION_URL` | `ViewerSidebar.jsx` | Sidebar link. |
| `VITE_INVENTARIS_ALAT_URL` | `ViewerSidebar.jsx` | Sidebar link. |

`Frontend Waveform Viewer.env` is an old copy and is not read.

---

## 5. Rollback

Originals of everything changed on 2026-12-02 are in `_backup_before_fixes_2026-12-02/`
(it includes the old `.env` with the old root password; delete the folder once you no longer
need it). To use the root database user again, put the old `DATABASE_URL` line back.
