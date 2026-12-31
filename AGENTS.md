# AGENTS.md — Bellhop Workspace Guide

## Project Overview
This repository implements **Bellhop**, installed via a single `bellhop` CLI (`bellhop run`, `bellhop serve`, & `bellhop test-email`) from `pyproject.toml` and organized into layered domain subpackages under `src/bellhop/`:
- **`bellhop.common` (`src/bellhop/common/`)** — Foundational owner-only file permissions (`file_utils.py`), cross-process writer lock, `last_run.json` helpers & Unix-socket IPC (`ipc.py`: `PipelineLock`, `inspect_pipeline_lock`, `ServeIpcServer`), cross-instance `flock`-synchronized `TunerUsageTracker` (`tuner_usage.py`: `cache/tuner_usage.json` tracking `web_relay` / keyed-HMAC `xtream_redirect` / `validator` claims, upstream `user_info` reconciliation, teardown `releasing` state, TTL cache, & `summarize_tuner_usage`), owner-only runtime activity & invite-lifecycle store (`account_activity.py`: `cache/account_activity.json`), daily schedule window & lookahead TTL helpers (`schedule.py`), structured `error`/`access`/`audit` logging, `MemoryLogRingHandler` (256 KiB ring buffers) & `SIGHUP` logrotate reopening (`logging_utils.py`), canonical station-keyed identity + subchannel dial encoding (`dial.py`, `resolve_channel_id`, `SUBCHANNEL_CHNO_BASE`), shared multi-user account/scrypt helpers (`accounts.py`), shared text/numeric/XML helpers (`text_utils.py`), stdlib SMTP outbound mailer (`mailer.py`), shared HTTP `TypedDict` contracts & TypeScript codegen (`api_contracts.py`), `aiohttp` factories/middleware/rate-limiting (`http_utils.py`), and cached `ExportBundleReader` / `MultiExportBundleReader` / `CachedBundleStore` (`export_bundle.py`).
- **`bellhop.config` (`src/bellhop/config/`)** — Strict file-backed YAML configuration (`strict: true` option fails fast on unknown keys or rule diagnostics) & credential normalization supporting single (`pipeline.lineup`) or named multi-lineup (`pipeline.lineups` + `default_lineup`) profiles, daily `schedule`, and `alerts` (`AlertsConfig`/`HealthCheckConfig`) (`model.py`, `load.py`, `manager.py`).
- **`bellhop.logos` (`src/bellhop/logos/`)** — Self-hosted, polite station logo cache (`LogoCacheService` under `cache/logos/`), SVG rasterizer (`rsvg-convert`/`resvg`), Pillow pixel matte/ink inspector & monochrome variant synthesizer (`inspect.py`), and unauthenticated immutable `GET /logos/<16hex>.png` HTTP route (`http.py`).
- **`bellhop.epg` (`src/bellhop/epg/`)** — Embedded WAL-mode SQLite 3 schema v4 store (`db.py`, `cache/epg.sqlite3`) keyed directly by lineup-independent `channel_id` (`guide_airings` PRIMARY KEY `(channel_id, start_ts)` with `idx_guide_cid_start`, no `lineup_channels` table, promoting sports matchups onto display titles on read/XMLTV export via `format_display_title`), shared `SchedulesDirectSession` (`sd_client.py`, including lightweight `/status` health probes), SD-JSON MD5 differential fetcher (`sd_epg.py`), XMLTV parser/verifier (`xmltv.py`), background refresher (`refresh.py`), and pipeline sync adapter (`sync.py`).
- **`bellhop.scheduler` (`src/bellhop/scheduler/`)** — Daily time-of-day background & manual pipeline scheduler, persistent anomaly-only admin email alerting (`alerts.py`: `AlertManager`, `cache/alert_state.json` with per-recipient retry queue & optional `[RESOLVED]` notices), and rate-limited periodic upstream health monitoring (`health_monitor.py`: `UpstreamHealthMonitor` probing Xtream `player_api.php` and Schedules Direct `/status` through `TunerUsageTracker.pace_host_request` with confirmation re-checks) alongside `freshness.py`, `status.py`, and `service.py` (`PipelineScheduler`), inspecting `state/last_run.json` & probing backlog (`inspect_admin_pipeline_status`), and running `bellhop run --quiet` (including targeted `--failover-channel` / `--reprobe-channel` subprocesses with owner-only temp JSON inside `cache_dir`) as an isolated locked child subprocess with matching `--log-level`, scrubbed stderr forwarding, & `cache/serve.sock` hot-reload.
- **`bellhop.pipeline` (`src/bellhop/pipeline/`)** — Declarative, stateful 5-phase multi-lineup pipeline (`runner.py`, `runner_types.py`, `export_stage.py`, `targeted.py`, `models.py`, guarded by non-blocking `state/pipeline.lock`) retrieving raw Schedules Direct TV lineups (`providers/schedules_direct.py`), matching Side A (SD stations) and Side B (upstream Xtream catalog) independently via the two-sided Three-Band `iptv-org` matcher (`matching/`, Band 0 overrides with optional `fallback: true`, static pinned dataset in `src/bellhop/data/iptv_org/`, per-language strip profiles in `src/bellhop/data/languages/`, cached in `state/match_lineup_cache.json` and `state/match_provider_cache.json`; see [`MATCHER.md`](./MATCHER.md)), collapsing same-dial SD/HD simulcasts onto HD while preserving cross-dial mirrors and broadcast subchannels (`1_000_000 + major * 100 + minor`) with pure semantic `(Language × Genre)` grouping (`semantic_grouping.py`), tuner-aware flat stream-level validation (`StreamValidator` + `state/stream_probes.json`, `validation.enabled: true` by default with `max_tuner_count: 1`, `unchanged` `18h/42h` & `failed` `1h/22h` `1/N` age-paced pools keyed by upstream `stream_fingerprint`, gated and mid-run preempted via `TunerUsageTracker` with deterministic Stage-1 failure filtering, bounded preemption retries & Stage-1 rollback), Phase 5 Option 1A `"All"` + canonical HD cluster dedup (`stream_id = chno`), `missing_channels` diagnostics export (`ExportMissingChannelRecord`), EPG coalescing onto canonical stations, additive logo caching (`LogoCacheService`, with `allow_network=False` fast-export mode preserving synthesized monochrome variants), pre-flip WAL SQLite EPG sync, staged atomic switchover across `output/xtream/<key>/`, `cache/serve.sock` IPC reload ACK, recording `state/last_run.json` (preserved on targeted `--failover-channel`/`--reprobe-channel` runs), and post-ACK logo pruning.
- **`bellhop.xtream` (`src/bellhop/xtream/`)** — Upstream `player_api.php` client & `TunerUsageTracker` subscription adapter (`client.py`: `make_upstream_tuner_fetcher`, `upstream_tuner_to_account_info`) and local multi-account `XtreamPassthroughServer` (`server.py`), routing each account's `accounts.<id>.lineup_id`, `logo_theme` (`"dark"` default or `"light"`, overridable via `?logo_bg=`), and `prefix_channel_numbers` (default `true`, overridable via `?prefix_chno=`) to per-account `TunerUsageTracker`-cached upstream `exp_date`/subscription metadata on `/player_api.php` & `/panel_api.php`, coalesced SQLite-backed XMLTV/short-EPG, deduplicated default / `?category_id=1` `/get.php` M3U8 playlists (preserving fractional `tvg-chno`), immutable `/logos/<16hex>.png`, and credentialed `302` `/live/<user>/<pass>/<chno>.<ext>` stream passthroughs (recording keyed redirect claims in `TunerUsageTracker`).
- **`bellhop.web` (`src/bellhop/web/`)** — Decoupled `aiohttp.web` TV Guide UI (`server.py`, `http_helpers.py`, `auth_routes.py`, `admin.py`, `admin_accounts.py`, `relay.py`, `tuner.py`, `store.py`, `auth.py`), strict ES2022 TypeScript frontend (`frontend/` → `static/`) defaulting to `"All Distinct"` (`category=distinct`) alongside `"Full Lineup"` (`category=all`, optional `"Show Missing"` `?missing=1` greyed unavailable channel cards/rows with reason chips and admin-only **Rescan** button + inline feedback on `failed_validation` rows) flat dial views and semantic categories with 3-line Timeline category chips (`<= 640px` mobile-hidden) and live Dark/Light logo swapping (`data-logo-dark`/`data-logo-light`), sidebar fast Web lineup chooser (`?lineup=` + `ui.lineup`), persistent `ui.viewMode` (`Cards`/`Timeline`) and `ui.sidebarCollapsed` in `bellhop.settings`, auto-reload on lineup or `epg_status.last_updated` changes, two-tab Account & Player Setup drawer (`Stream & Player Setup`, `Change Password`: `/api/account*`, `?include_subscription=0` lightweight availability check, 5s `?refresh=1` cooldown, 30s / 4s-when-`releasing` auto-refresh polling while visible, `POST /api/account/lineup`, `POST /api/account/logo-theme`, `POST /api/account/channel-prefix`), dedicated full-page `GET /admin` console (`admin.html`, `admin_page.ts`, `admin.ts`, `admin_accounts.ts`, topbar link shown only for `is_admin` / `pipeline: true`, `Cache-Control: no-store`, `/static/admin.html` admin-gated) serving `/api/admin/{status,sync,rescan-failed,rescan/{channel_id},health-check,logs/{stream}}`, the Upstream Services & Alerts health strip, the multi-stream Server Logs modal, and the Account & Credential Manager (`/api/admin/accounts*`: auto-validated upstream status badges, 48h invite creation with explicit SMTP delivery status + always-shown copy link, audited 30s click-to-reveal for both `xtream_password` & `upstream_password`, dirty-gated Edit Validate, live relay teardown, & self/last-admin guards), optional email password reset & invite acceptance (`/reset-password`, `/accept-invite`, `/api/auth/{forgot-password,reset-password,accept-invite}`), and **per-account single-tuner relay** (`TunerSessionManager`, `HlsRelayState`, recording/renewing/releasing `web_relay` claims in `TunerUsageTracker`) serving lineup-independent `/api/stream/<channel_id>.ts`, `/api/hls/<channel_id>/index.m3u8`, and `/api/epg/<channel_id>` routes with station-scoped HLS tokens `(account_id, channel_id)`, rotating `/black.ts` inline failover (excluding account/limit placeholders `/expired.ts`, `/banned.ts`, `/limit.ts`), and smooth `HTTP 410 Gone` offline UI transitions, co-hosted with `bellhop.xtream` by `UnifiedServeServer` (`src/bellhop/serve.py`).

Long-term direction: evolve `PipelineScheduler` + `bellhop serve` with **multi-IPTV-playlist support** and optional proxied admin-tuner sharing.

---

## Critical Operational & Architectural Rules

1. **Per-Account Single-Tuner Limit (`max_connections: 1`) — Do Not Interrupt Active Viewing**
   - Each configured `accounts.<name>` pair maps to an upstream Xtream login (typically **1 concurrent live stream connection** per account).
   - Metadata/EPG endpoints (`player_api.php`, `xmltv.php`) do **not** consume a tuner slot, but probing `/live/<user>/<pass>/<id>.ts` or `.m3u8` **does**.
   - Live stream validation (`pipeline.validation.enabled: true` by default, `max_tuner_count: 1`, `unchanged` `18h/42h` & `failed` `1h/22h` `1/N` age policies) checks preflight tuner availability and yields mid-run via `TunerUsageTracker` whenever viewers occupy the account's tuner slot (`--skip validate` bypasses probing for manual runs).
   - Mutating `bellhop run` invocations acquire non-blocking `state/pipeline.lock` (`PipelineLock`, exiting `3` if busy). Never bypass `effective_concurrency()` or `TunerSessionManager`'s settle delay (`180ms`–`350ms` between closing one stream and opening the next).

2. **File-Backed Declarative Configuration (`config.yaml` + `credentials.yaml`, No CLI Configuration Bloat)**
   - **All** persistent settings live in `config.yaml`, and **all** user accounts (`email`, `web_password_hash`, `xtream_username`/`xtream_password`, `upstream_username`/`upstream_password`, `pipeline`, optional `lineup_id`, optional `logo_theme`, optional `prefix_channel_numbers`) and optional `schedules_direct` / `email` SMTP secrets live in `credentials.yaml`. Env vars do not override YAML secrets or pipeline settings (`TZ`/`PUID`/`PGID`/`BELLHOP_PORT`/`BELLHOP_CONFIG*`/`BELLHOP_*_DIR`/`BELLHOP_TUNER_STATE_FILE` are for container/process paths only).
   - Plaintext `web_password` entries in `credentials.yaml` are auto-hashed with `hashlib.scrypt` on load and removed in-place; missing `xtream_username`/`xtream_password` auto-generate 8-char `[a-z0-9]` credentials (`STREAM_CREDENTIAL_LENGTH = 8`). Startup fails fast on cross-account `email`, `xtream_username`, or `upstream_username` collisions.
   - Pipeline/server configuration is file-only (no `/api/config`); authenticated users manage only their own web password (`Change Password` tab), rotatable Bellhop Xtream credentials, Xtream API active lineup (`POST /api/account/lineup`), logo style (`POST /api/account/logo-theme`), channel-number prefix (`POST /api/account/channel-prefix`), and external player URLs (`Stream & Player Setup` tab), while `pipeline: true` accounts access the dedicated **`GET /admin`** console (`/api/admin/*`) via the topbar Admin link to view sync/probing health & multi-stream logs, trigger manual syncs/rescans, and manage accounts/invites/secrets (`/api/admin/accounts*`). When outbound `email:` is configured, unauthenticated users can initiate rate-limited single-use email password resets restricted to `web_server.public_base_urls` (or local socket fallback); invite links (`/accept-invite`, `/api/auth/accept-invite`) work both via email and direct copy-link delivery even when SMTP is disabled.
   - Do **not** add configuration flags back to the `bellhop` CLI. CLI arguments are strictly reserved for ephemeral execution control (`--config`, `--phase`, `--skip`, `--dry-run`, `--force-refresh`, `--validate`, `--reprobe-all`, `--reprobe-failed`, `--reprobe-channel`, `--failover-channel`, `--failed-sids`, `--active-sid`, `--result-json`, `--reset-mapping`, `--quiet`, `--verbose`/`-v`/`-vv`, `--log-level`).

3. **Credentials, Dynamic Playlists & Git Hygiene**
   - `credentials.yaml`, `config.yaml`, `.env`, `*.bak`, `*.log*`, `cache/`, `state/`, `output/`, and `logs/` are gitignored—never commit secrets or raw provider dumps.
   - Do **not** mask passwords with `***` inside `state/channel_mapping.json`; conversely, `output/xtream/**/*.json` leaves `direct_source` / `xmltv_url` empty when `upstream_xtream.server_url` is configured because `WebGuideApp` and `XtreamPassthroughServer` synthesize upstream URLs per-account at request time. Redaction belongs in UI/API serialization (`AppConfig.to_dict(redact_secrets=True)` and `WebChannel.to_public_dict()`, which exposes `/api/stream/<channel_id>.ts`), while `session_secret.key` is auto-generated unexposed (`cache/session_secret.key`; delete it live to regenerate and invalidate cookies).
   - **Passthrough & Dynamic M3U8 Model:** External Xtream clients authenticate with their account's `xtream_username`/`xtream_password` via `XtreamPassthroughServer` (`/player_api.php`, dynamic `/get.php` / `/playlist.m3u8`, local SQLite `/xmltv.php`, and `302` `/live/...` redirects routed per account `lineup_id` and upstream credentials), while Web Guide viewers authenticate by email, select any configured lineup via the sidebar lineup chooser (`?lineup=` + `ui.lineup`), and stream via per-account isolated `/api/stream/<channel_id>.ts` and `/api/hls/<channel_id>/index.m3u8` server relays.

4. **Domain Subpackage Layering (`src/bellhop/*`) & Strict Typing**
   - Preserve the acyclic domain import DAG enforced by `tests/test_export_bundle.py::test_bellhop_domain_layer_boundaries`: `common` → `{}`; `config` → `{common}`; `logos` → `{common}`; `epg` → `{common, config}`; `scheduler` → `{common, config}`; `web` → `{common, epg, logos}`; `xtream` → `{common, config, epg, logos}`; `pipeline` → `{common, config, epg, logos, xtream.client}`; `serve` → `{common, config, epg, logos, scheduler, web, xtream}`.
   - Maintain `mypy --strict` across `src/` and `tests/` with zero `# type: ignore` suppressions; prefer explicit `@dataclass(slots=True)` structs and `TypedDict`s (`src/bellhop/common/api_contracts.py` -> auto-generated `src/bellhop/web/frontend/api_contracts.d.ts`) over nested `dict[str, Any]`.

5. **Coding Style Preferences (Google Python Style & Strict TypeScript Frontend)**
   - **Python Style:** Follow the **Google Python Style Guide** — **no tabs, spaces only, 2-space indentation per depth**, 80-column code wrapping via `ruff format` (`E501` ignored so long URLs/strings aren't forcibly split), Google-style docstrings (`D` pydocstyle with `convention = "google"` enforced on modules, packages, public classes, and public functions; `D102`/`D105`/`D107` exempted on self-explanatory methods/`__init__`), and sorted imports via `[tool.ruff]` in `pyproject.toml`.
   - **Frontend TypeScript:** All browser JS is authored in strictly typed ES2022 TypeScript modules under `src/bellhop/web/frontend/` (`api_contracts.d.ts`, `types.d.ts`, `prefs.ts`, `login.ts`, `guide_logic.ts`, `render.ts`, `player.ts`, `settings.ts`, `admin.ts`, `admin_accounts.ts`, `admin_page.ts`, `app.ts`; 2-space indent, `strict: true` + `noUncheckedIndexedAccess: true`) and compiled into `src/bellhop/web/static/*.js` via `.venv/bin/node ./node_modules/typescript/bin/tsc`. Compiled `static/*.js` and generated `api_contracts.d.ts` are intentionally committed so Python-only installs work without Node at runtime, guarded against drift by `tests/test_typecheck.py`. Never hand-edit `static/*.js` or `frontend/api_contracts.d.ts`.
   - **Client-Side State (`localStorage["bellhop.settings"]`):** Store persistent browser UI preferences (theme, future view/favorite/player preferences) as structured JSON (nested dicts, arrays, strings, numbers, booleans) through `window.BellhopSettings` (`src/bellhop/web/frontend/prefs.ts`) rather than ad-hoc top-level `localStorage` keys.

---

## Repository Map

```text
.
├── config.example.yaml          # Documented template for config.yaml
├── credentials.example.yaml     # Documented template for credentials.yaml
├── MATCHER.md                   # Two-sided Three-Band matcher overview & rule schema
├── requirements.lock            # Pinned runtime dependency lockfile for reproducible builds
├── third_party/
│   └── iptv_org/                # Reproducible static `iptv-org/database` pin, patch, & builder
├── src/
│   └── bellhop/
│       ├── cli.py               # `bellhop run`, `bellhop serve`, & `bellhop test-email` CLI
│       ├── cli_ui.py            # Rich console panels, startup banner, & live CLI progress UI
│       ├── scheduler/           # `freshness.py`, `status.py`, `service.py`, `alerts.py`, `health_monitor.py` — `PipelineScheduler`, `AlertManager`, & `UpstreamHealthMonitor`
│       ├── serve.py             # `UnifiedServeServer` co-hosting Web Guide + Xtream API + Scheduler (shared or split ports)
│       ├── data/                # Pinned `iptv_org/*.json.gz` dataset + `languages/*.yaml` strip profiles
│       ├── common/              # Tier 0: `dial`, `accounts`, `account_activity`, `tuner_usage`, `schedule`, `text_utils`, `file_utils`, `ipc`, `logging_utils`, `mailer`, `api_contracts`, `http_utils`, `export_bundle` (`CachedBundleStore`)
│       ├── config/              # Tier 1: File-backed multi-lineup config & credential manager (`model.py`, `load.py`, `manager.py`)
│       ├── logos/               # Tier 1: Self-hosted polite logo downloader, SVG rasterizer, Pillow inspector, & `/logos/` HTTP handler
│       ├── epg/                 # Tier 2: `constants`, WAL SQLite `db`, `models`, `sd_client`, `sd_epg`, `xmltv`, `refresh`, `sync`
│       ├── pipeline/            # Tier 3a: 5-phase `runner`, `runner_types`, `export_stage`, `targeted`, `models`, `lineup_loader`, `semantic_grouping`, `iptv_org`, `lineup_retriever`, `providers/`, `catalog_fetcher`, `matching/`, `mapping_state`, `validator`, `playlist`, `xtream_exporter`
│       ├── xtream/              # Tier 3b: Upstream `client.py` + `XtreamPassthroughServer` (`server.py`)
│       └── web/                 # Tier 3c: `auth`, `store`, `tuner` (`TunerSessionManager`, `HlsRelayState`), `http_helpers`, `auth_routes`, `admin`, `admin_accounts`, `relay`, `server` (`WebGuideApp`), `frontend/`, `static/`
├── contrib/                     # Example host integrations (`logrotate/bellhop`, `fail2ban/{filter.d,jail.d}/`)
├── Dockerfile                   # Multi-stage Alpine container (`node:22-alpine` -> `python:3.13-alpine`)
├── docker/                      # `entrypoint.sh`, `bellhop-shim.sh` (`PUID`/`PGID`), `config.docker.yaml`, `credentials.docker.yaml`
├── docker-compose.example.yml   # Example Docker Compose stack with `/config`, `/data/{state,cache,output,logs}`
├── .env.example                 # Example container runtime environment variables (TZ, PUID, PGID, BELLHOP_PORT)
├── tsconfig.json                # Strict ES2022 TypeScript compiler config (`frontend/*.ts` -> `static/*.js`)
├── package.json                 # Dev-only TypeScript toolchain manifest (`npm ci` locked via `package-lock.json`)
└── tests/                       # Unit, contract, Node & Docker E2E suite (`pytest`, `pytest-cov >= 85%`)
```

---

## Common Commands

```bash
# Bootstrap or verify environment (Python .venv + Ruff + Node/TypeScript):
./.agents/scripts/bootstrap.sh

# Format & lint Python (Google style, 2-space indent, zero tabs):
.venv/bin/ruff format src tests third_party
.venv/bin/ruff check src tests third_party

# Typecheck & compile TypeScript frontend -> src/bellhop/web/static/*.js:
.venv/bin/node ./node_modules/typescript/bin/tsc

# Run strict static type checking across src/ and tests/:
.venv/bin/mypy

# Run full test suite (Python tests, mypy --strict, ruff check/format, tsc sync, Node & container E2E):
.venv/bin/pytest -v

# Preview pipeline changes without writing files or probing live streams:
.venv/bin/bellhop run --dry-run

# Run default enabled phases (lineup, catalog, match, validate, export):
.venv/bin/bellhop run

# Force-enable live validation for one run (when `pipeline.validation.enabled: false`):
.venv/bin/bellhop run --validate

# Re-export Xtream JSON & diagnostics report from existing state:
.venv/bin/bellhop run --phase export

# Reprobe failed channels or a single canonical channel, or record inline failover:
.venv/bin/bellhop run --reprobe-failed [--dry-run]
.venv/bin/bellhop run --reprobe-channel <channel_id> [--dry-run]
.venv/bin/bellhop run --failover-channel <channel_id> --failed-sids <id1,id2> [--active-sid <id>]

# Launch unified Bellhop Web Guide + Passthrough Xtream API server (0.0.0.0:8080):
.venv/bin/bellhop serve

# Verify SMTP TLS & App Password auth (NOOP) or send a test email:
.venv/bin/bellhop test-email --dry-run
.venv/bin/bellhop test-email
```

For full historical context, verified metrics, upstream provider quirks, and the persistent-daemon roadmap, read [.agents/HANDOFF_STATE.md](./.agents/HANDOFF_STATE.md).
