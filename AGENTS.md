# AGENTS.md — Bellhop Workspace Guide

## Project Overview
This repository implements **Bellhop**, installed via a single `bellhop` CLI (`bellhop run`, `bellhop serve`, & `bellhop test-email`) from `pyproject.toml` and organized into layered domain subpackages under `src/bellhop/`:
- **`bellhop.common` (`src/bellhop/common/`)** — Foundational owner-only file permissions (`file_utils.py`), structured `error`/`access`/`audit` logging & `SIGHUP` logrotate reopening (`logging_utils.py`), canonical station-keyed identity + subchannel dial encoding (`dial.py`, `resolve_channel_id`, `SUBCHANNEL_CHNO_BASE`), shared multi-user account/scrypt helpers (`accounts.py`), shared text/placeholder/XML helpers (`text_utils.py`), stdlib SMTP outbound mailer (`mailer.py`), shared HTTP `TypedDict` contracts & TypeScript codegen (`api_contracts.py`), `aiohttp` factories/middleware/rate-limiting (`http_utils.py`), and cached `ExportBundleReader` / `MultiExportBundleReader` / `CachedBundleStore` (`export_bundle.py`).
- **`bellhop.config` (`src/bellhop/config/`)** — Strict file-backed YAML configuration & credential normalization supporting single (`pipeline.lineup`) or named multi-lineup (`pipeline.lineups` + `default_lineup`) profiles (`model.py`, `load.py`, `manager.py`).
- **`bellhop.epg` (`src/bellhop/epg/`)** — Embedded WAL-mode SQLite 3 schema v4 store (`db.py`, `cache/epg.sqlite3`) keyed directly by lineup-independent `channel_id` (`guide_airings` PRIMARY KEY `(channel_id, start_ts)` with `idx_guide_cid_start`, no `lineup_channels` table), shared `SchedulesDirectSession` (`sd_client.py`), SD-JSON MD5 differential fetcher (`sd_epg.py`), XMLTV parser/verifier (`xmltv.py`), background refresher (`refresh.py`), and pipeline sync adapter (`sync.py`).
- **`bellhop.pipeline` (`src/bellhop/pipeline/`)** — Declarative, stateful 5-phase multi-lineup pipeline (`runner.py`) mapping one shared Xtream catalog onto unique canonical `channel_id`s across one or more North American TV lineups (`providers/`: `schedules_direct` with same-dial SD/HD simulcast collapsing + `yaml`), treating broadcast subchannels (`1_000_000 + major * 100 + minor`) as full channels, multi-signal `ChannelMatcher` (`matcher.py` + `matcher_vocab.py` with barker/origination disqualification) combined with 2-stage multi-lineup consensus (`mapping_state.py`), deduplicated candidate `StreamValidator` + `state/stream_probes.json` (`validator.py`), single global mapping (`state/channel_mapping.json` v2, migrating v1 `"slots"` & legacy `state/mappings/*.json`), per-lineup dial projections (`output/reports/<key>.json`), and **Xtream JSON** exports (`output/xtream/<key>/`, `xtream_exporter.py`).
- **`bellhop.xtream` (`src/bellhop/xtream/`)** — Upstream `player_api.php` client (`client.py`) and local multi-account `XtreamPassthroughServer` (`server.py`), routing each account's `accounts.<id>.lineup_id` to SQLite-backed XMLTV/short-EPG, on-demand dynamic M3U8 playlists via `/get.php` (preserving fractional `tvg-chno`), and per-user `302` stream passthroughs.
- **`bellhop.web` (`src/bellhop/web/`)** — Decoupled `aiohttp.web` TV Guide UI (`server.py`, `store.py`, `auth.py`), strict ES2022 TypeScript frontend (`frontend/` → `static/`), topbar fast Web lineup chooser (`?lineup=` + `ui.lineup`), two-tab Account & Player Setup drawer (`/api/account*`, including `POST /api/account/lineup` for Xtream API routing), optional email password reset (`/reset-password`, `/api/auth/forgot-password`, `/api/auth/reset-password`), and **per-account single-tuner relay** (`TunerSessionManager`) serving lineup-independent `/api/stream/<channel_id>.ts`, `/api/hls/<channel_id>/index.m3u8`, and `/api/epg/<channel_id>` routes with station-scoped HLS tokens `(account_id, channel_id)`, co-hosted with `bellhop.xtream` by `UnifiedServeServer` (`src/bellhop/serve.py`).

Long-term direction: evolve `PipelineRunner` + `bellhop serve` into a **persistent service with internal scheduling**, explicit sync controls, **multi-IPTV-playlist support**, and optional proxied stream relay.

---

## Critical Operational & Architectural Rules

1. **Per-Account Single-Tuner Limit (`max_connections: 1`) — Do Not Interrupt Active Viewing**
   - Each configured `accounts.<name>` pair maps to an upstream Xtream login (typically **1 concurrent live stream connection** per account).
   - Metadata/EPG endpoints (`player_api.php`, `xmltv.php`) do **not** consume a tuner slot, but probing `/live/<user>/<pass>/<id>.ts` or `.m3u8` **does**.
   - During development, always default to `bellhop run --dry-run` or `bellhop run --skip validate` unless the user confirms the `pipeline` account's tuner slot is free.
   - Never bypass `effective_concurrency()` or `TunerSessionManager`'s settle delay (`180ms`–`350ms` between closing one stream and opening the next).

2. **File-Backed Declarative Configuration (`config.yaml` + `credentials.yaml`, No CLI Configuration Bloat)**
   - **All** persistent settings live in `config.yaml`, and **all** user accounts (`email`, `web_password_hash`, `xtream_username`/`xtream_password`, `upstream_username`/`upstream_password`, `pipeline`, optional `lineup_id`) and optional `schedules_direct` / `email` SMTP secrets live in `credentials.yaml`. Env vars do not override YAML secrets or pipeline settings (`TZ`/`PUID`/`PGID`/`BELLHOP_PORT`/`BELLHOP_CONFIG*`/`BELLHOP_*_DIR` are for container/process paths only).
   - Plaintext `web_password` entries in `credentials.yaml` are auto-hashed with `hashlib.scrypt` on load and removed in-place; missing `xtream_username`/`xtream_password` auto-generate 8-char `[a-z0-9]` credentials (`STREAM_CREDENTIAL_LENGTH = 8`). Startup fails fast on cross-account `email`, `xtream_username`, or `upstream_username` collisions.
   - Pipeline/server configuration is file-only (no `/api/config`); authenticated users manage only their own web password (`Change Password` tab), rotatable Bellhop Xtream credentials, Xtream API active lineup (`POST /api/account/lineup`), and external player URLs in the **Account & Player Setup** drawer (`/api/account*`). When outbound `email:` is configured, unauthenticated users can initiate rate-limited single-use email password resets restricted to `web_server.public_base_urls` (or local socket fallback).
   - Do **not** add configuration flags back to the `bellhop` CLI. CLI arguments are strictly reserved for ephemeral execution control (`--config`, `--phase`, `--skip`, `--dry-run`, `--force-refresh`, `--reprobe-all`, `--reset-mapping`, `--quiet`, `--verbose`/`-v`/`-vv`, `--log-level`).

3. **Credentials, Dynamic Playlists & Git Hygiene**
   - `credentials.yaml`, `config.yaml`, `.env`, `*.bak`, `*.log*`, `cache/`, `state/`, `output/`, and `logs/` are gitignored—never commit secrets or raw provider dumps.
   - Do **not** mask passwords with `***` inside `state/channel_mapping.json`; conversely, `output/xtream/**/*.json` leaves `direct_source` / `xmltv_url` empty when `upstream_xtream.server_url` is configured because `WebGuideApp` and `XtreamPassthroughServer` synthesize upstream URLs per-account at request time. Redaction belongs in UI/API serialization (`AppConfig.to_dict(redact_secrets=True)` and `WebChannel.to_public_dict()`, which exposes `/api/stream/<channel_id>.ts`), while `session_secret.key` is auto-generated unexposed (`cache/session_secret.key`; delete it live to regenerate and invalidate cookies).
   - **Passthrough & Dynamic M3U8 Model:** External Xtream clients authenticate with their account's `xtream_username`/`xtream_password` via `XtreamPassthroughServer` (`/player_api.php`, dynamic `/get.php` / `/playlist.m3u8`, local SQLite `/xmltv.php`, and `302` `/live/...` redirects routed per account `lineup_id` and upstream credentials), while Web Guide viewers authenticate by email, select any configured lineup via the topbar chooser (`?lineup=` + `ui.lineup`), and stream via per-account isolated `/api/stream/<channel_id>.ts` and `/api/hls/<channel_id>/index.m3u8` server relays.

4. **Domain Subpackage Layering (`src/bellhop/*`) & Strict Typing**
   - Preserve the acyclic domain import DAG enforced by `tests/test_export_bundle.py::test_bellhop_domain_layer_boundaries`: `common` → `{}`; `config` → `{common}`; `epg` → `{common, config}`; `web` → `{common, epg}`; `xtream` → `{common, config, epg}`; `pipeline` → `{common, config, epg, xtream.client}`; `serve` → `{common, config, epg, web, xtream}`.
   - Maintain `mypy --strict` across `src/` and `tests/` with zero `# type: ignore` suppressions; prefer explicit `@dataclass(slots=True)` structs and `TypedDict`s (`src/bellhop/common/api_contracts.py` -> auto-generated `src/bellhop/web/frontend/api_contracts.d.ts`) over nested `dict[str, Any]`.

5. **Coding Style Preferences (Google Python Style & Strict TypeScript Frontend)**
   - **Python Style:** Follow the **Google Python Style Guide** — **no tabs, spaces only, 2-space indentation per depth**, 80-column code wrapping via `ruff format` (`E501` ignored so long URLs/strings aren't forcibly split), Google-style docstrings (`D` pydocstyle with `convention = "google"` enforced on modules, packages, public classes, and public functions; `D102`/`D105`/`D107` exempted on self-explanatory methods/`__init__`), and sorted imports via `[tool.ruff]` in `pyproject.toml`.
   - **Frontend TypeScript:** All browser JS is authored in strictly typed ES2022 TypeScript modules under `src/bellhop/web/frontend/` (`api_contracts.d.ts`, `types.d.ts`, `prefs.ts`, `login.ts`, `guide_logic.ts`, `render.ts`, `player.ts`, `settings.ts`, `app.ts`; 2-space indent, `strict: true` + `noUncheckedIndexedAccess: true`) and compiled into `src/bellhop/web/static/*.js` via `.venv/bin/node ./node_modules/typescript/bin/tsc`. Compiled `static/*.js` and generated `api_contracts.d.ts` are intentionally committed so Python-only installs work without Node at runtime, guarded against drift by `tests/test_typecheck.py`. Never hand-edit `static/*.js` or `frontend/api_contracts.d.ts`.
   - **Client-Side State (`localStorage["bellhop.settings"]`):** Store persistent browser UI preferences (theme, future view/favorite/player preferences) as structured JSON (nested dicts, arrays, strings, numbers, booleans) through `window.BellhopSettings` (`src/bellhop/web/frontend/prefs.ts`) rather than ad-hoc top-level `localStorage` keys.

---

## Repository Map

```text
.
├── config.example.yaml          # Documented template for config.yaml
├── credentials.example.yaml     # Documented template for credentials.yaml
├── requirements.lock            # Pinned runtime dependency lockfile for reproducible builds
├── data/
│   ├── lineups/bell_fibe_montreal.yaml  # Curated 355-network / 698-slot Bell Fibe MTL lineup
│   └── official_logos.json              # 339 verified tv-logo/tv-logos transparent PNG URLs
├── src/
│   └── bellhop/
│       ├── cli.py               # `bellhop run`, `bellhop serve`, & `bellhop test-email` CLI
│       ├── serve.py             # `UnifiedServeServer` co-hosting Web Guide + Xtream API (shared or split ports)
│       ├── common/              # Tier 0: `dial`, `accounts`, `text_utils`, `file_utils`, `logging_utils`, `mailer`, `api_contracts`, `http_utils`, `export_bundle` (`CachedBundleStore`)
│       ├── config/              # Tier 1: File-backed multi-lineup config & credential manager (`model.py`, `load.py`, `manager.py`)
│       ├── epg/                 # Tier 2: `constants`, WAL SQLite `db`, `models`, `sd_client`, `sd_epg`, `xmltv`, `refresh`, `sync`
│       ├── pipeline/            # Tier 3a: 5-phase `runner`, `lineup_loader`, `dial_grouping`, `iptv_org`, `lineup_retriever`, `providers/`, `catalog_fetcher`, `matcher`, `matcher_vocab`, `mapping_state`, `validator`, `playlist`, `xtream_exporter`
│       ├── xtream/              # Tier 3b: Upstream `client.py` + `XtreamPassthroughServer` (`server.py`)
│       └── web/                 # Tier 3c: `auth`, `store`, `server` (`WebGuideApp` + `TunerSessionManager`), `frontend/`, `static/`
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
.venv/bin/ruff format src tests
.venv/bin/ruff check src tests

# Typecheck & compile TypeScript frontend -> src/bellhop/web/static/*.js:
.venv/bin/node ./node_modules/typescript/bin/tsc

# Run strict static type checking across src/ and tests/:
.venv/bin/mypy

# Run full test suite (Python tests, mypy --strict, ruff check/format, tsc sync, Node & container E2E):
.venv/bin/pytest -v

# Preview pipeline changes without writing files or probing live streams:
.venv/bin/bellhop run --dry-run

# Run pipeline skipping live stream validation:
.venv/bin/bellhop run --skip validate

# Re-export Xtream JSON & diagnostics report from existing state:
.venv/bin/bellhop run --phase export

# Launch unified Bellhop Web Guide + Passthrough Xtream API server (0.0.0.0:8080):
.venv/bin/bellhop serve

# Verify SMTP TLS & App Password auth (NOOP) or send a test email:
.venv/bin/bellhop test-email --dry-run
.venv/bin/bellhop test-email
```

For full historical context, verified metrics, upstream provider quirks, and the persistent-daemon roadmap, read [.agents/HANDOFF_STATE.md](./.agents/HANDOFF_STATE.md).
