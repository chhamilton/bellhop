# Bellhop

**Bellhop** is a declarative, stateful Python IPTV lineup pipeline (`bellhop`), Web TV Guide & single-tuner live player, and passthrough Xtream Codes server (`bellhop serve`).

It maps a raw **Xtream Codes** live stream catalog onto one or more official North American cable/satellite/OTA TV lineups simultaneously (`pipeline.lineups` + `default_lineup` via **Schedules Direct / Gracenote**) through Bellhop's static pinned `iptv-org` dataset, treats broadcast subchannels (`5.1`, `206.1`) as first-class channel entities (`1_000_000 + major * 100 + minor`), validates **only** unique candidate streams, and serves both:

1. **Bellhop Web TV Guide & Live Browser Player** (`mpegts.js` + `hls.js`) with a sidebar fast lineup chooser (`ui.lineup` persisted in `localStorage` + `?lineup=` query), per-account isolated single-tuner relays with station-scoped HLS tokens, 2D sticky Timeline EPG, stateful deep-link URLs, email-based `scrypt` login, optional email password reset & invite acceptance (`/accept-invite`), a 2-tab Account & Player Setup drawer (**Stream & Player Setup**, **Change Password**), and a dedicated full-page **`/admin`** console for `pipeline: true` owners.
2. **Multi-Account Passthrough Xtream Codes & M3U8 Server** (`player_api.php`, `player.php`, `panel_api.php`, `get.php`, `xmltv.php`, `/live/...`) routing each account's configured active Xtream lineup (`accounts.<id>.lineup_id`, selectable in the Account drawer via `POST /api/account/lineup`) to curated categories, fractional `tvg-chno` dials, official logos, dynamic M3U8 playlists, SQLite-backed XMLTV, and per-account `302` stream passthroughs.

---

## Quickstart

```bash
# 1. Bootstrap or verify Python virtual environment:
./.agents/scripts/bootstrap.sh
source .venv/bin/activate

# 2. Configure host paths, accounts/credentials, and lineup settings:
cp credentials.example.yaml credentials.yaml
cp config.example.yaml config.yaml

# 3. Run the 5-phase pipeline (skip live stream checks via `--skip validate` if desired):
bellhop run

# 4. Launch the unified Bellhop Web Guide + Passthrough Xtream API server (default 0.0.0.0:8080):
bellhop serve
```

---

## Architecture Overview

### 1. Five-Phase Stateful Pipeline (`bellhop run`)
Executed by `PipelineRunner` (`src/bellhop/pipeline/runner.py`) and driven exclusively by `config.yaml`:

1. **`lineup` — Multi-Lineup Retrieval & Raw Snapshots** *(30-day TTL in `state/lineups/`)*
   - Retrieves full raw Schedules Direct (`SD-JSON 20141201`) lineup snapshots via `SchedulesDirectLineupProvider` (`src/bellhop/pipeline/providers/schedules_direct.py` + `src/bellhop/epg/sd_client.py`), preserving raw stations, maps, and broadcast subchannels (`5.1`, `206-1`, `atscMajor`/`atscMinor`) as full channels (`1_000_000 + major * 100 + minor`) in fractional dial order. When `schedule.enabled: true`, snapshots that would expire before the next scheduled run are refreshed proactively.
2. **`catalog` — Shared Upstream IPTV Catalog Fetch** *(24-hour TTL in `state/catalogs/`)*
   - Fetches `player_api.php` once across all configured lineups, snapshots daily state, and computes stream additions/removals/renames. Refresh checks apply the same next-run cache horizon so a 24-hour catalog refreshes reliably on the configured daily run rather than slipping to 48 hours.
3. **`match` — Two-Sided `iptv-org` Channel Matcher & Projection** *(see [MATCHER.md](MATCHER.md))*
   - Matches Side A (SD stations -> `iptv-org`, cached in `state/match_lineup_cache.json`) and Side B (Xtream streams -> `iptv-org`, cached in `state/match_provider_cache.json`) independently via `ThreeBandMatcher` (`src/bellhop/pipeline/matching/`) against Bellhop's pinned `iptv-org` dataset ([`third_party/iptv_org/`](third_party/iptv_org/README.md)) and external language strip profiles (`src/bellhop/data/languages/`), joins both halves onto `state/channel_mapping.json` (v2 keyed by canonical `channel_id`), collapses same-dial SD/HD simulcasts onto HD while preserving cross-dial mirrors and broadcast subchannels, assigns pure semantic `(Language × Genre)` groups (`semantic_grouping.py`), and enforces `strict: true` rule diagnostics. Url-only upstream refreshes update URLs and invalidate stale probes without re-matching.
4. **`validate` — Tuner-Aware Candidate Live Stream Validation** *(enabled by default via `pipeline.validation.enabled: true`)*
   - Coordinates upstream tuner capacity across local Bellhop instances via `TunerUsageTracker` (`cache/tuner_usage.json`, capping concurrency at `min(max_tuner_count, max_connections)`, aborting preflight if all tuner slots are occupied, and scaling down / preempting with bounded retries and Stage-1 rollback if a viewer tunes mid-run while ignoring deterministic local/TLS/placeholder errors), partitions all unique matched candidate `stream_id`s in `state/channel_mapping.json` by upstream `(category, name, url)` `stream_fingerprint` into new/changed, `unchanged` (`18h`/`42h` default), and `failed` (`1h`/`22h` default) pools paced at `1 / ceil(max_age_hours / 24)` per daily cycle (`max_age_hours: null` disables revalidation), syncs purely in memory when zero live probes are due, rejects offline `/black.ts` placeholder redirects, verifies Stage-2 codecs & audio language via `ffprobe`, and detects Stage-3 black feeds via `ffmpeg -vf blackdetect`.
5. **`export` — Self-Hosted Logo Cache, Per-Lineup Projections, Staged Atomic Flip & IPC Hot-Reload**
   - `bellhop.logos` (`src/bellhop/logos/`) politely fetches unique candidate logos (SD `stationLogo`, matched `iptv-org` `logos.json`, upstream `stream_icon`), rasterizes SVGs (`rsvg-convert` / `resvg`), inspects alpha/matte/ink polarity via Pillow (`cache/logos/`), synthesizes theme-contrasting monochrome variants when needed, and adds new assets additively (`prune=False`). Phase 5 deduplicates cross-dial SD/HD/mirror clusters onto canonical HD winners with Option 1A `"All"` (`category_id: "1"`) + deduplicated semantic categories and dial-slot `stream_id = chno`, emits sanitized non-playable `missing_channels` diagnostics for the Web Guide, coalesces duplicate slots' EPG guide metadata onto the canonical station (`cache/epg.sqlite3` v4), writes diagnostics (`output/lineup_report.json` or per-lineup `output/reports/<key>.json`), runs a ~4 KB upstream `xmltv.php` passthrough check, stages `bellhop_xtream_playlist.json`, flips all lineup bundles atomically via `os.replace`, notifies a running `bellhop serve` over owner-only Unix socket IPC (`cache/serve.sock`), records sync telemetry in `state/last_run.json`, and prunes orphaned logo assets only after the IPC reload acknowledgement.

### 2. Unified Runtime Server (`bellhop serve`)
- **Co-Existing or Split `aiohttp.web` Listeners (`src/bellhop/serve.py`):**
  - Built on `aiohttp` (`aiohttp.web` server + `aiohttp.ClientSession` upstream client) and backed by mtime-cached `ConfigManager` (`config/manager.py`). By default, both the Bellhop Web Guide UI and the Passthrough Xtream Codes API share a single `aiohttp.web` application listener (`0.0.0.0:8080`) with clean route isolation, strict security headers (intentionally omitting wildcard CORS), and request body size limits. Setting `xtream_server.port` (or `host`) in `config.yaml` binds the Xtream server on its own dedicated listener. Logs non-blocking startup warnings if exported bundles are empty or snapshots exceed configured TTLs, accepts owner-only reload requests over `cache/serve.sock` (`bellhop.common.ipc`), shares upstream subscription & cross-instance tuner state via `TunerUsageTracker` (`cache/tuner_usage.json`, overridable via `BELLHOP_TUNER_STATE_FILE`), and runs `PipelineScheduler` ([scheduler/](src/bellhop/scheduler/)) daily at `schedule.time` (default `"04:00"`) or on manual Web Admin triggers (`POST /api/admin/sync`, `POST /api/admin/rescan-failed`, `POST /api/admin/rescan/{channel_id}`) and inline `/black.ts` failover persistence to spawn `bellhop run --quiet` with matching `--log-level` and scrubbed stderr forwarding.
- **Bellhop Web TV Guide & Single-Tuner Proxy (`src/bellhop/web/`):**
  - **Views, Lineup Switcher & Filtering:** Sidebar fast lineup chooser (`#lineup-select` inside `#category-sidebar`, `ui.lineup` persisted client-side in `localStorage["bellhop.settings"]`), `"All Distinct"` (default, hiding `is_duplicate` slots) and `"Full Lineup"` flat dial views (Cards & Timeline without section headers, plus a 3rd-line ellipsized category chip in Timeline), persistent **Cards** / 4-hour 2D sticky **Timeline** view (`ui.viewMode`, URL > `localStorage` > default) and collapsible sidebar (`ui.sidebarCollapsed`), a **Show Missing** toggle (`?missing=1`) to display unavailable (`unmatched` / `no_stream` / `dropped` / `excluded` / `failed_validation`) lineup channels as non-interactive greyed-out cards/rows with status chips in `"Full Lineup"` (plus an admin-only **Rescan** button and inline status feedback on `failed_validation` rows with `channel_id`), live search, category-relative counts, automatic client hot-reload on lineup or `epg_status.last_updated` changes, and stateful URL query parameters (`?lineup=&cat=&missing=1&q=&view=timeline&offset=&mode=hls&ch=`).
  - **Theming, Branding & Client Settings (`src/bellhop/web/frontend/`):** Strictly typed ES2022 TypeScript modules (`api_contracts.d.ts`, `types.d.ts`, `prefs.ts`, `login.ts`, `guide_logic.ts`, `render.ts`, `player.ts`, `settings.ts`, `admin.ts`, `admin_accounts.ts`, `admin_page.ts`, `app.ts` compiled to `src/bellhop/web/static/*.js`) featuring the Bellhop Play Bell SVG logo & multi-size favicon, complementary **Dark / Light Mode** with live dark/light station logo switching (`data-logo-dark` / `data-logo-light` served immutably from unauthenticated `GET /logos/<16hex>.png`), incremental 30s EPG progress updates, modal focus trapping & Timeline navigation, and an extensible JSON `localStorage` client settings store (`bellhop.settings`).
  - **Per-Account Single-Tuner Stream Relay (`TunerSessionManager`):** Proxies live MPEG-TS (`/api/stream/<channel_id>.ts`) and HLS (`/api/hls/<channel_id>/index.m3u8` with 60s `(account_id, channel_id)` edge-URL affinity and station-scoped per-account segment tokens via `?u=...`), records/renews/releases active tuner claims in `TunerUsageTracker`, enforces settle delays between channel switches, isolated per-user tuner handoffs, bounded rotating batch failover across `fallback_stream_ids` / `fallback_sources` (accepting numeric `chno` fallback cleanly), inline channel-offline placeholder detection (`/black.ts`, `/offline.ts`, `/dummy.ts`, `/unavailable.ts` — excluding account/limit errors `/expired.ts`, `/banned.ts`, `/limit.ts`) that persists replacements or demotions via `--failover-channel` (skipped when cached upstream account status is inactive), and smooth `HTTP 410 Gone` offline UI transitions in the Web player (with `502` retry/switch guidance when a batch or upstream check fails transiently). Upstream credentials never leave the server when viewing through the Web Guide.
  - **Embedded WAL-Mode SQLite v4 EPG Store (`src/bellhop/epg/`):** Syncs Schedules Direct SD-JSON (`20141201` MD5 differential) and upstream `xmltv.php` backfill once across the union of all lineups' stations without consuming the live-stream tuner, persisting station-deduplicated schedules directly in `cache/epg.sqlite3` (`guide_airings` keyed by `(channel_id, start_ts)`) with incremental auto-vacuum and 14-day retention.
  - **Email Auth (`scrypt`), Invites, Password Reset, Account Drawer & Dedicated `/admin` Console:** Mandatory signed HMAC-SHA256 `v2` session cookies (`bellhop_session`, auto-generated secret in `cache/session_secret.key`—delete live to revoke all sessions immediately; persistent `jti` revocations in `cache/session_revoked.json`), scrypt password verification & in-place YAML auto-hashing, IPv6 `/64`-aware rate limiting (`429` + `Retry-After`), CSRF validation, strict `Content-Security-Policy` (`script-src 'self' blob:; form-action 'self'`), internal-only `/login?next=...` redirects, the 2-tab **Account & Player Setup** drawer (**Stream & Player Setup**, **Change Password**: `/api/account[?include_subscription=0|?refresh=1]` with a 5s manual cooldown and 30s / 4s-when-`releasing` Stream-tab polling, Xtream lineup/logo/prefix selectors via `POST /api/account/{lineup,logo-theme,channel-prefix}`, password updates), the dedicated full-page **`GET /admin`** console (`Cache-Control: no-store`, linked via the admin-only topbar button, `/static/admin.html` gated for `pipeline: true` accounts) serving `/api/admin/{status,sync,rescan-failed,rescan/{channel_id},logs/{stream}}`, the multi-stream **Server Logs** console, and the **Account & Credential Manager** (`/api/admin/accounts*`: automatic upstream validity badges, 48h invite creation with explicit SMTP delivery status + always-shown copy link, audited 30s click-to-reveal for `xtream_password` & `upstream_password`, dirty-gated Edit validation, live relay teardown, & runtime activity stored in `cache/account_activity.json`), single-use `48h` invite acceptance (`GET /accept-invite`, `POST /api/auth/accept-invite`, works with or without SMTP), and optional single-use `15`-minute email password resets (`GET /reset-password`, `POST /api/auth/forgot-password`, `POST /api/auth/reset-password`, dual per-IP + silent per-account cooldowns, scanner-safe `GET`s, URL token scrubbing, auto-login, and `web_server.public_base_urls` multi-host allowlist matching).
- **Multi-Account Passthrough Xtream Codes API (`src/bellhop/xtream/server.py`):**
  - Supports `/player_api.php`, `/player.php`, `/panel_api.php` (forwarding per-account `TunerUsageTracker`-cached upstream subscription status & `exp_date`, plus Option 1A `"1": "All"` full dial lineup + semantic categories `"2"+` containing canonical deduplicated channels, with `"<chno> - <name>"` prefixes controlled per account via `accounts.<id>.prefix_channel_numbers`, default `true`, or `?prefix_chno=0|1`), on-demand `/get.php` (`m3u` & `m3u_plus`, `ts` & `hls`/`m3u8`, deduplicated by default or full lineup under `?category_id=1`, preserving fractional `tvg-chno`), `/playlist.m3u`, `/playlist.m3u8`, local SQLite-backed `get_short_epg` / `get_simple_data_table` & coalesced chunked `/xmltv.php` (one `<channel>` and schedule per canonical station; `302` upstream fallback only if SQLite is empty), and credentialed HTTP `302` upstream redirects for `/live/<user>/<pass>/<chno>[.<ext>]` (recording keyed HMAC redirect claims in `TunerUsageTracker`, resolving each dial slot's `upstream_stream_id` and per-account `upstream_*` credentials), serving theme-selected `/logos/<16hex>.png` icons honoring `accounts.<id>.logo_theme` (`"dark"` default or `"light"`, overridable via `?logo_bg=`).
  - **Security Note on Passthrough Redirects:** While `/player_api.php` and exported JSON strips `direct_source` credentials, `302` passthrough redirects on `/live/...` necessarily include that account's upstream provider URL and credentials in the HTTP `Location` header returned to authenticated Xtream clients so video streams directly from the provider without double-proxying. Use dedicated per-account `xtream_username`/`xtream_password` credentials on trusted LANs/VPNs, or use the Web TV Guide for fully server-proxied playback.
- **Structured 3-Stream Logging, `logrotate` & `fail2ban` ([logging_utils.py](src/bellhop/common/logging_utils.py), [contrib/](contrib/)):**
  - Configures independent `error`, `access`, and `audit` streams (`stderr`, `stdout`, `none`, `file`, or custom path) in `config.yaml` with runtime `-q`, `-v`/`-vv`, and `--log-level` CLI overrides, `MemoryLogRingHandler` 256 KiB in-memory ring buffers on `stderr`/`stdout` backing `/api/admin/logs/{stream}`, credential/query redaction across access and error logs, symlink/FIFO-safe `0600`/`0700` `WatchedFileHandler` files with zero-downtime `SIGHUP` descriptor reopening, and ready-to-adapt templates in [contrib/logrotate/bellhop](contrib/logrotate/bellhop) and [contrib/fail2ban/](contrib/fail2ban/).
- **Domain Subpackage Layering (`src/bellhop/*`):**
  - `src/bellhop/` is structured into acyclic domain layers (`common`, `config`, `logos`, `epg`, `scheduler`, `pipeline`, `xtream`, `web`, plus `serve` / `cli`) enforced on every test run by `test_bellhop_domain_layer_boundaries`.

---

## Configuration (`config.yaml` & `credentials.yaml`)

All settings live strictly in `config.yaml` and `credentials.yaml` (see [config.example.yaml](config.example.yaml) and [credentials.example.yaml](credentials.example.yaml)):

- **`config.yaml`:** `credentials_file`, `strict`, `paths` (`cache_dir`, `state_dir`, `log_dir`, `mapping_path`, `report_path`, `xtream_output_dir`, `seed_json`, `xmltv_file`), `web_server` (`host`, `port`, `settle_ms`, `session_ttl_hours`, `public_base_urls` multi-host allowlist, reverse-proxy trust), `xtream_server`, `upstream_xtream` (`server_url`, `stream_format`, `preprocess_file`, `overrides_file`, timeouts/TTL), `pipeline` (single `lineup` or named `lineups` + `default_lineup`, `schedules_direct.overrides_file`, `validation`, `logos`, `epg`), `logging` (`level`, `access_verbosity`, `audit_verbosity`, `error`, `access`, `audit`), `schedule` (`enabled`, 24h `time`, optional IANA `timezone`), and optional `email` (`enabled`, `smtp_host`, `smtp_port`, `tls_mode`, `from_name`, `from_address`, `send_as`, `timeout_sec`).
- **`credentials.yaml`:** `accounts:` (each entry defines `email`, `web_password` or auto-hashed `scrypt$` `web_password_hash`, `xtream_username`/`xtream_password`, `upstream_username`/`upstream_password`, optional `lineup_id`, optional `logo_theme`, optional `prefix_channel_numbers`, and optional `pipeline: true`), `schedules_direct` (`username`, `password`, `auto_add_lineup` for SD lineup retrieval & SD-JSON EPG), and optional `email` (`username`, `password` / Google App Password).

---

## Data & State Structure Layouts

All persistent state files, exported playlists, and HTTP API payloads are backed by `@dataclass(slots=True)` structs and `TypedDict` schemas (checked under `mypy --strict` with PEP 561 `py.typed` markers):

| Artifact / Endpoint | Typed Model / Schema | Key Structure Layout |
|---|---|---|
| `config.yaml` + `credentials.yaml` | `AppConfig`, `UserAccount`, `AccountInfoResponseDict` ([config/](src/bellhop/config/), [accounts.py](src/bellhop/common/accounts.py), [api_contracts.py](src/bellhop/common/api_contracts.py)) | File-backed multi-lineup config + multi-account `accounts:` (`email`, `web_password_hash`, `xtream_*`, `upstream_*`, `lineup_id`, `pipeline`). `/api/account*` exposes only the caller's Xtream credentials, Xtream lineup selector, player URLs, and password change. |
| `state/lineups/<id>.json` | `LineupRetrievalResult`, `RawSdLineup`, `CableLineup` ([lineup_retriever.py](src/bellhop/pipeline/lineup_retriever.py), [lineup_loader.py](src/bellhop/pipeline/lineup_loader.py)) | `{schema_version: 2, saved_timestamp, lineup_id, raw_sd, last_diff, projection_digest, lineup: CableLineup}` (monthly raw SD snapshot + cached projected dial map). |
| `state/match_{lineup,provider}_cache.json` | `SideACacheDocument`, `SideBCacheDocument` ([side_caches.py](src/bellhop/pipeline/matching/side_caches.py)) | Fingerprinted independent Side A (SD stations) and Side B (unique provider `(category, title)` pairs) match caches with persisted rule diagnostics. |
| `state/catalogs/iptv_catalog_*.json` | `CatalogFetchResult`, `CatalogDiff`, `XtreamStream` ([catalog_fetcher.py](src/bellhop/pipeline/catalog_fetcher.py)) | `{saved_timestamp, account, categories, stream_count, last_diff, streams: [...]}`. |
| `state/channel_mapping.json`, `state/stream_probes.json`, `state/last_run.json`, & `state/pipeline.lock` | `MappingDocument`, `ChannelMappingSlot`, `ProbeResultDict`, `AdminLastRunDict` ([mapping_state.py](src/bellhop/pipeline/mapping_state.py), [pipeline/models.py](src/bellhop/pipeline/models.py), [api_contracts.py](src/bellhop/common/api_contracts.py)) | `{schema_version: 2, lineup_id, last_summary, channels: {"<channel_id>": {preferred_stream_id, preferred_source, change_status, candidates: [...]}}}`, deduplicated stream probes (`stream_probes.json`), latest pipeline outcome (`last_run.json`), and writer lock (`pipeline.lock`). |
| `output/lineup_report.json` / `output/reports/<key>.json` | `LineupDiagnosticsReport`, `ReportSummaryStats`, `GroupCoverageStats`, `ReportChannelRecord` ([playlist.py](src/bellhop/pipeline/playlist.py)) | `{generated_at, lineup_id, summary, groups: {"<cat>": {total, active, failed_validation, unmatched}}, channels: [...]}`. |
| `output/xtream/<key>/*.json` | `XtreamExportBundle`, `ExportedCategory`, `ExportedLiveStream`, `ExportedStreamGuideMeta`, `ExportedChannelGuideBinding` ([xtream_exporter.py](src/bellhop/pipeline/xtream_exporter.py)) | `bellhop_xtream_playlist.json` (`{user_info, server_info: {xmltv_url}, lineup_info, live_categories, live_streams, missing_channels, epg_guide}`), `get_live_streams.json`, `get_live_categories.json` (served via `MultiExportBundleReader`). |
| `cache/epg.sqlite3`, `cache/logos/`, `cache/tuner_usage.json`, & `cache/account_activity.json` | `EpgDatabase`, `LogoCacheService`, `TunerUsageTracker`, `AccountActivityStore` ([db.py](src/bellhop/epg/db.py), [logos/](src/bellhop/logos/), [tuner_usage.py](src/bellhop/common/tuner_usage.py), [account_activity.py](src/bellhop/common/account_activity.py)) | Embedded WAL-mode SQLite 3 schema v4 (`guide_airings` keyed by `(channel_id, start_ts)`), content-addressed logo PNGs (`GET /logos/<16hex>.png`), owner-only cross-process `flock` tuner claim & subscription cache (`tuner_usage.json`), and runtime login/invite/redirect telemetry (`account_activity.json`). |
| `GET /api/lineup` & `/api/epg/<channel_id>` | `GuideCategory`, `WebChannel`, `ExportMissingChannelRecord`, `ProgramItemDict`, `AdminChannelRescanResponseDict` ([store.py](src/bellhop/web/store.py), [export_bundle.py](src/bellhop/common/export_bundle.py), [api_contracts.py](src/bellhop/common/api_contracts.py)) | `{server_timestamp, active_lineup, available_lineups, lineup, epg_status, categories: [GuideCategoryDict], channels: [PublicChannelDict], missing_channels: [MissingChannelDict]}` (`direct_source` stripped; local `/api/stream/<channel_id>.ts` URLs; optional `channel_id` on missing channels for admin rescan via `POST /api/admin/rescan/{channel_id}`). |
| `localStorage["bellhop.settings"]` | `BellhopClientSettings`, `BellhopSettingsApi` ([types.d.ts](src/bellhop/web/frontend/types.d.ts), [prefs.ts](src/bellhop/web/frontend/prefs.ts)) | Versioned structured JSON object (`{version: 1, ui: {theme, lineup, sidebarCollapsed, viewMode}}`) synced across tabs. |
| Xtream Passthrough API | `PassthroughCategory`, `PassthroughStream`, `PlayerApiStreamDict` ([server.py](src/bellhop/xtream/server.py)) | `/player_api.php`, `/panel_api.php`, `/get.php` (`m3u` / `m3u_plus`), SQLite `/xmltv.php`, and `302` upstream redirects on `/live/<u>/<p>/<id>.<ext>`. |

---

## CLI Reference

```bash
# Common options across subcommands: -c/--config <path>, -V/--version,
# -q/--quiet, -v/-vv, or --log-level {debug,info,warning,error}

# Run default enabled pipeline phases (lineup, catalog, match, validate, export):
# Holds non-blocking `state/pipeline.lock` (exits 3 if another mutating run is active).
bellhop run

# Force-enable validation if disabled in config.yaml, or bypass age policies for all streams:
bellhop run --validate --reprobe-all

# Targeted failed-channel batch rescan & single-channel reprobe (preserve `state/last_run.json` on no-op / single):
bellhop run --reprobe-failed [--dry-run]
bellhop run --reprobe-channel <channel_id> [--dry-run]

# Internal scheduler-invoked flags (`argparse.SUPPRESS`):
# bellhop run --failover-channel <channel_id> --failed-sids <id1,id2> [--active-sid <id>] [--result-json <path>]

# Preview lineup/catalog/matching changes without writing files, acquiring lock, or probing streams:
bellhop run --dry-run

# Run or skip specific phase(s) (`lineup`, `catalog`, `match`, `validate`, `export` / `epg`):
bellhop run --phase lineup,catalog,match
bellhop run --skip validate
bellhop run --phase export

# Bypass cache TTLs (`lineup`, `catalog`, `logos`, `epg`, or all) or rebuild mapping:
bellhop run --force-refresh catalog,logos,epg
bellhop run --reset-mapping

# Start unified Bellhop Web Guide + Passthrough Xtream Codes API server:
# (Optional verbosity overrides across subcommands: -q/--quiet, -v/-vv, or --log-level {debug,info,warning,error})
bellhop serve

# Verify outbound SMTP TLS + App Password auth without sending mail:
bellhop test-email --dry-run

# Send a test email (defaults to primary account email when omitted):
bellhop test-email [recipient@example.com]
```

---

## Docker & Docker Compose (Alpine Linux)

Bellhop ships with a multi-stage Alpine Linux [Dockerfile](Dockerfile) (`node:22-alpine` TypeScript builder → `python:3.13-alpine` runtime with `tzdata`, `su-exec`, `ca-certificates`, `rsvg-convert`, and `ffmpeg`/`ffprobe`), an example [.env.example](.env.example), and [docker-compose.example.yml](docker-compose.example.yml).

```bash
# 1. Copy example env & compose files, plus Docker (or host) config/credentials templates into ./docker-data/config/:
cp .env.example .env
cp docker-compose.example.yml docker-compose.yml
mkdir -p docker-data/config && cp docker/config.docker.yaml docker-data/config/config.yaml && cp docker/credentials.docker.yaml docker-data/config/credentials.yaml && chmod 600 docker-data/config/credentials.yaml

# 2. Build and start Bellhop (`bellhop serve` on port 8080):
docker compose up -d --build

# 3. Run the pipeline inside the container (hot-reloads the running `serve` process via `/data/cache/serve.sock`):
docker compose exec bellhop bellhop run
```

### Local Docker Image Builds & Publishing

The canonical package version is stored in [VERSION](VERSION), consumed dynamically by [pyproject.toml](pyproject.toml), surfaced by `bellhop --version`, and stamped into container OCI labels (`org.opencontainers.image.*`) via [Dockerfile](Dockerfile).

Create a gitignored `.docker-build.local` (for example `BELLHOP_DOCKER_IMAGE=<dockerhub-user>/bellhop` and `BELLHOP_DOCKER_PLATFORMS=linux/amd64`) and use `./scripts/docker-build.sh`:

```bash
# Preview resolved version, OCI metadata, tags, and Docker commands:
./scripts/docker-build.sh --dry-run

# Run Docker E2E verification, build locally, smoke test `bellhop --version`, and push `<version>`, `sha-<commit>`, `latest`:
./scripts/docker-build.sh --test --push

# Override target platforms (multi-arch builds require --push):
./scripts/docker-build.sh --platform linux/amd64,linux/arm64 --push
```

### Container Mount Points & Environment Variables

| Mount Point | Purpose |
|---|---|
| `/config` | `config.yaml` and `credentials.yaml` (auto-seeded from [docker/](docker/) templates on first boot) |
| `/data/state` | Monthly raw SD snapshots (`lineups/`), daily catalog snapshots, Side A/B match caches, global station-keyed `channel_mapping.json` (v2), shared `stream_probes.json`, `last_run.json`, and `pipeline.lock` |
| `/data/cache` | Embedded WAL SQLite v4 EPG store (`epg.sqlite3`), logo cache (`logos/`), cross-process tuner state (`tuner_usage.json`), runtime account activity/invites (`account_activity.json`), `serve.sock` IPC socket, SD token (`sd_token.json`), persistent session signing key (`session_secret.key`), and revocations (`session_revoked.json`) |
| `/data/output` | Diagnostics report (`lineup_report.json` or per-lineup `reports/<key>.json`) and exported `xtream/<key>/*.json` bundles |
| `/data/logs` | Optional file-backed `error.log`, `access.log`, and `audit.log` streams (`0600`, `SIGHUP` / `WatchedFileHandler` logrotate-ready; see [contrib/logrotate/bellhop](contrib/logrotate/bellhop) and [contrib/fail2ban/](contrib/fail2ban/)) |

- **`TZ`** (default `UTC`, e.g. `America/New_York` or `America/Toronto`): Configures container timezone via Alpine `tzdata`.
- **`PUID` / `PGID`** (default `1000` / `1000`): Maps non-root process execution and volume ownership via `su-exec` (both at container boot and automatically on `docker compose exec bellhop bellhop ...` commands).

---

## Dependencies & Local Bootstrap

Run `./.agents/scripts/bootstrap.sh` to create `.venv`, install all Python runtime + dev dependencies, install the TypeScript compiler, build frontend JS, and run the full test suite:

- **Python Runtime (`pyproject.toml` & pinned `requirements.lock`):** Python `>=3.10`, `aiohttp`, `pillow`, `pyyaml`, `ruamel.yaml`, `rich` (plus optional system `ffmpeg`/`ffprobe` for Phase 4 codec probing and `rsvg-convert` (`librsvg`) for SVG logo rasterization; `ffmpeg` skippable in Docker via `--build-arg INSTALL_FFMPEG=0`).
- **Python Dev (`pip install -e ".[dev]"`):** `mypy`, `types-PyYAML`, `ruff`, `pytest`, `pytest-asyncio`, `pytest-cov`, `nodejs-wheel` (provides self-contained `node` + `npm` inside `.venv`).
- **Frontend Dev (`package.json` & `package-lock.json`):** `typescript` (compiles `src/bellhop/web/frontend/*.ts` → `src/bellhop/web/static/*.js`; vendored player versions & SHA-256 digests are recorded in [VERSIONS.md](src/bellhop/web/static/vendor/VERSIONS.md)).

---

## Coding Style, Type Checking & Tests

- **Python Style (Google Python Style Guide):** Spaces only (zero tabs), **2-space indentation**, 80-column soft wrapping via `ruff format` (`E501` exempted for long URLs/strings), Google-style docstrings enforced via `ruff` `pydocstyle` (`D` with `convention = "google"` across modules, packages, public classes, and public functions; `D102`/`D105`/`D107` exempted on self-explanatory methods/`__init__`), and strict `mypy --strict` typing (zero `# type: ignore`) configured in [pyproject.toml](pyproject.toml).
- **Frontend TypeScript (`src/bellhop/web/frontend/`):** Edit `.ts` ES2022 module sources (2-space indent, `strict: true`, `noUncheckedIndexedAccess: true` in [tsconfig.json](tsconfig.json)) and compile to `src/bellhop/web/static/*.js` via `tsc`. Both `static/*.js` and generated `frontend/api_contracts.d.ts` are intentionally committed so `pip install .` requires no Node toolchain at runtime; `test_typescript_strict_and_compiled_assets_in_sync` enforces exact parity on every test run.
- **Automated Verification (`pytest`):** Enforces `>= 85%` branch+statement coverage (`pytest-cov`), `--strict-markers` (`docker`, `slow`, `real_outputs`), Python unit/contract/`FakeXtreamServer` & Alpine Docker E2E tests, `mypy --strict`, `ruff check` & `ruff format --check`, zero-tab checks, `tsc --noEmit` + asset sync, and 8 Node unit test suites (`tests/frontend/{prefs,guide,player,settings,admin,render,login,app}.test.mjs`):

```bash
# Format & lint Python (Google style, 2-space indent, pydocstyle D):
.venv/bin/ruff format src tests third_party
.venv/bin/ruff check src tests third_party

# Typecheck & compile TypeScript frontend -> src/bellhop/web/static/*.js:
.venv/bin/node ./node_modules/typescript/bin/tsc

# Run strict Python typecheck and complete test suite (with coverage & Docker E2E):
.venv/bin/mypy
.venv/bin/pytest -v

# Fast hermetic non-Docker subset / opt-in local output check:
.venv/bin/pytest -m "not docker"
.venv/bin/pytest -m real_outputs --run-real-outputs
```

---

## License

Licensed under the [Apache License, Version 2.0](LICENSE). Third-party browser media player attributions are listed in [NOTICE](NOTICE) and [VERSIONS.md](src/bellhop/web/static/vendor/VERSIONS.md).
