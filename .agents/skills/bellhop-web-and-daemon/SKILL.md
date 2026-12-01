---
name: bellhop-web-and-daemon
description: >-
  Use this skill when modifying `bellhop serve` (`src/bellhop/serve.py`, `src/bellhop/xtream/`,
  `src/bellhop/web/`, `src/bellhop/epg/`), debugging browser live video playback (`mpegts.js` /
  `hls.js` / single-tuner relay), updating the TypeScript Cards, 2D Timeline, Login, or Settings UI,
  updating Alpine Docker packaging, or building the persistent internal scheduler.
---

# Bellhop Web Guide, Passthrough Xtream Server & Single-Tuner Proxy Guide

## Runtime Architecture (`src/bellhop/{serve.py,common,epg,xtream,web}`)
- **`logging_utils.py` & `http_utils.py` (`src/bellhop/common/`):** Shared `aiohttp.web` application factory (`create_web_app` with strict security headers—including `form-action 'self'`, intentionally omitting wildcard CORS—JSON error middleware, and `256 KiB` body limit), `_BellhopAccessLogger` (`AbstractAccessLogger` in `start_site`), 3-stream `error`/`access`/`audit` logging (`BellhopLogManager`, `ReopenableFileHandler` with `SIGHUP` logrotate reopening, `emit_audit_event`, and `contrib/{logrotate,fail2ban}/` templates), `LoginRateLimiter` (with IPv6 `/64` normalization), `constant_time_credential_match`, response helpers (`json_response`, `bytes_response`, `redirect_response`, `start_site`), `ClientSessionFactory` / `upstream_url`, and bind/LAN URL helpers (`detect_device_ip`, `resolve_bind_host`, `build_access_urls`).
- **`web/store.py` & `epg/` (`src/bellhop/web/store.py`, `src/bellhop/epg/`):**
  - `LineupGuideStore` shares a cached `MultiExportBundleReader` (`src/bellhop/common/export_bundle.py`) with `XtreamExportStore`, hot-reloading all configured `output/xtream/<key>/` bundles on file `mtime` changes and redacting `direct_source` from public API payloads without retaining bulk EPG listings in Python RAM.
  - `EpgDatabase` (`src/bellhop/epg/db.py`) manages the embedded WAL-mode SQLite 3 schema v4 database (`cache/epg.sqlite3`), keying `guide_airings` directly by canonical `channel_id` (`(channel_id, start_ts)` primary key with `idx_guide_cid_start`, no `lineup_channels` join table), serving `query_channels_window` / `query_channel_schedule` for `/api/lineup?lineup=`, `/api/epg/<channel_id>`, and per-account Xtream `get_short_epg` / `get_simple_data_table`, plus keyset-paginated `64 KB` cursor streaming for `/xmltv.php`.
  - `EpgRefreshService` (`src/bellhop/epg/refresh.py`) & `SchedulesDirectEpgClient` (`src/bellhop/epg/sd_epg.py` via shared `SchedulesDirectSession` in `sd_client.py`) dynamically sync Schedules Direct (`20141201` MD5 differential) + passthrough XMLTV backfill once across all lineups in the background and commit reconciled schedules into `epg.sqlite3`.
- **`auth.py` (`src/bellhop/web/auth.py`):** Mandatory HMAC-SHA256 `v2` signed sliding session cookies (`bellhop_session`, email + `scrypt` login; signing key persisted in `cache/session_secret.key` with live `(st_ino, st_mtime_ns, st_size)` checks so deleting the file invalidates cookies immediately; revocations persisted in `cache/session_revoked.json`), domain-separated `"typ": "pwd_reset"` single-use reset tokens (`PASSWORD_RESET_TTL_SEC = 900`), internal-only `/login?next=...` redirect handling, and `render_login_page_html` / `render_reset_password_page_html`.
- **`server.py` (`src/bellhop/web/server.py` — `WebGuideApp` & `TunerSessionManager`):**
  - `GET /api/lineup[?lineup=]` & `GET /api/epg/<channel_id>` — Categories, fractional subchannel-aware channels, `available_lineups` chooser metadata, live `progress_pct`, and upcoming schedules (accepts numeric `chno` fallback cleanly).
  - `GET /api/stream/<channel_id>.ts` — Per-account single-tuner live MPEG-TS relay (`Transfer-Encoding: chunked`) synthesizing upstream URLs from the logged-in account's `upstream_*` credentials with candidate failover (`fallback_stream_ids`, `fallback_sources`, skipping `/black.ts` placeholders).
  - `GET /api/hls/<channel_id>/index.m3u8` & `/api/hls/<channel_id>/asset?u=...` — HLS manifest rewriter + opaque station-scoped per-account token-bound segment relay with 60s `(account_id, channel_id)` edge-URL affinity (`_hls_edge_urls`).
  - `POST /api/tuner/release?client=<id>` — Scoped client teardown for the caller's `account_id` so `pagehide` beacons from reloading tabs never kill the new tab's stream.
  - `GET /api/account`, `POST /api/account/lineup`, `POST /api/account/password`, `POST /api/account/stream-credentials/regenerate` — Two-tab self-service account drawer endpoints (show/regenerate 8-char Xtream credentials, persist per-account Xtream API lineup `accounts.<id>.lineup_id`, copy external player URLs, update Web password with current-password verification and rate limiting).
  - `GET /reset-password`, `POST /api/auth/forgot-password`, `POST /api/auth/reset-password` — Optional outbound email password reset flow (enabled when `email.enabled: true` and `EmailSenderProtocol` is wired), with dual per-IP + silent per-account rate limiting, scanner-safe `GET` verification, zero account enumeration, auto-login `Set-Cookie`, and `web_server.public_base_urls` multi-host allowlist matching.
- **`frontend/` & `static/` (`src/bellhop/web/frontend/`, `src/bellhop/web/static/`):**
  - Strictly typed TypeScript sources (`api_contracts.d.ts`, `types.d.ts`, `prefs.ts`, `login.ts`, `guide_logic.ts`, `render.ts`, `player.ts`, `settings.ts`, `app.ts`) compiled via `tsc` into `static/*.js` (never edit compiled `.js` or `api_contracts.d.ts` directly).
  - `prefs.ts` implements `window.BellhopSettings`, a versioned JSON `localStorage["bellhop.settings"]` store backing Dark/Light mode (`ui.theme`) and the Web Guide fast lineup selector (`ui.lineup`), loaded synchronously in `<head>` on `/`, `/login`, and `/reset-password`.
  - Public pre-auth routes in `server.py` serve `/static/bellhop-logo.svg`, `/favicon.svg`, `/favicon.ico`, `/static/favicon.ico`, `/static/styles.css`, `/static/prefs.js`, and `/static/login.js` so `/login` renders the splash logo, favicon, and Sun/Moon theme toggle before login.
- **`serve.py` & `xtream/server.py` (`src/bellhop/`):**
  - `UnifiedServeServer` co-hosts `WebGuideApp` and `XtreamPassthroughServer` on a shared port (`0.0.0.0:8080`) or optional separate ports, fulfilling `/player_api.php`, `/player.php`, `/panel_api.php`, `/get.php` (preserving fractional `tvg-chno`), `/playlist.m3u*`, SQLite-backed `/xmltv.php` (`302` upstream fallback only if SQLite empty), and `/live/<u/>/<p>/<id>[.<ext>]` `302` passthroughs routed per account `lineup_id`.

## Critical Browser & Proxy Invariants
1. **Keep `[hidden] { display: none !important; }`** in `styles.css` (including `.settings-overlay[hidden]`, `.settings-pane[hidden]`) so flex/grid rules never override `element.hidden = true`.
2. **Always pass absolute URLs to `mpegts.createPlayer`** (`new URL(..., window.location.origin).href`) so `mpegts.js`'s `blob:` Web Worker can `fetch()` the stream.
3. **Preserve `Transfer-Encoding: chunked`** on streaming endpoints in `server.py` so reverse proxies and browser `ReadableStream`s never buffer waiting for EOF.
4. **Coordinate Tuner Access:** When adding background scheduled validation, always check `TunerSessionManager.active_info` first so scheduled probes yield immediately whenever a user is actively watching a channel!

## Next Milestone: Persistent Scheduler, Explicit Sync, Multi-Playlist & Proxied Relay
Read [persistent-daemon-blueprint.md](./references/persistent-daemon-blueprint.md) when implementing internal scheduling, explicit sync controls, and run history/progress SSE.
