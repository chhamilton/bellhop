# Blueprint: Persistent Internal Scheduler & Web Configuration/Monitoring App

This document captures the architectural plan for evolving `PipelineRunner` (`src/bellhop/pipeline/runner.py`) + `WebGuideApp` (`src/bellhop/web/server.py`) into a single self-scheduling, web-managed daemon.

## 0. Implemented Cross-Process & Scheduler Foundation (`bellhop.common.{ipc,schedule}`, `scheduler.py`, `runner.py`, `serve.py`)
The cross-process coordination primitives and daily background scheduler are built:
- **`PipelineLock` (`state/pipeline.lock`):** Non-blocking advisory `fcntl.flock` preventing overlapping mutating `bellhop run` processes (`PipelineLockBusyError` -> CLI exit `3`).
- **Staged Phase 5 & Unix-Socket IPC (`cache/serve.sock`):** `PipelineRunner` keeps old bundles untouched while staging `bellhop_xtream_playlist.json` and committing pre-flip SQLite WAL EPG updates via `StaticGuideStore`, then flips atomically (`os.replace`), awaits `notify_serve_reload()` ACK from `UnifiedServeServer.reload_from_disk()`, and prunes obsolete logo files afterward (`prune_deferred_orphans()`).
- **Opt-In Validation & Startup Warnings:** `ValidationConfig.enabled` defaults to `false` (`--validate` overrides per run), and `check_startup_data_freshness()` (`src/bellhop/scheduler.py`) warns on missing/stale data at startup without auto-running heavy work.
- **Daily Background Scheduler & Next-Run Horizon (`ScheduleConfig`, `src/bellhop/scheduler.py`, `src/bellhop/common/schedule.py`):** Configured via `schedule: { enabled: true, time: "04:00", timezone: null }`. `compute_schedule_window()` + `is_cache_fresh()` evaluate lineup, catalog, and logo caches against whether they expire before the next scheduled occurrence, and `PipelineScheduler` inside `UnifiedServeServer` launches `bellhop run --quiet` as an isolated child subprocess when exports are missing or lookahead-stale.

## 1. Unified Tuner Arbitration (Viewer Always Wins)
Because `max_connections == 1`, live viewing and Phase (4) stream validation share one upstream tuner:
- Introduce a shared `TunerCoordinator`:
  - **Interactive Viewer Priority:** When a user opens `/api/stream/<channel_id>.ts` or `/api/hls/<channel_id>/index.m3u8`, any in-progress background Phase (4) validation task immediately pauses/cancels its current probe (checkpointing already-probed channels to `state/channel_mapping.json`) and yields the tuner within `<200ms`.
  - **Idle-Window Validation:** Scheduled `validate` runs execute during the configured `schedule.time` off-hours window and only while `active_viewer == None`.

## 2. Explicit Sync & Run History Extensions (Building on `PipelineScheduler`)
Future extensions to `PipelineScheduler`:
- Append `PipelineRunResult.to_dict()` to `state/run_history.jsonl` (capped to e.g. last 100 runs) alongside explicit on-demand triggers.

## 3. Control-Plane REST / SSE Endpoints
Extend `WebGuideApp` with admin endpoints:
- `GET /api/admin/status` — Active tuner state, scheduler next-run timestamp, current running phase/progress, and latest `PipelineRunResult`.
- `GET /api/admin/history` — Recent `PipelineRunResult` entries from `state/run_history.jsonl`.
- `POST /api/admin/run` — Trigger an immediate background run (`{phases, skip_phases, dry_run, force_refresh, reprobe_all}`), streaming live phase/slot progress via `GET /api/admin/events` (`text/event-stream` SSE).
- `GET /api/admin/config` — Future lineup-customization endpoint backed by `ConfigManager` returning strictly non-secret lineup/pipeline settings without exposing `web_server`, `xtream_server`, filesystem `paths`, or `credentials.yaml` secrets.
- `PUT /api/admin/config` — Validates and atomically persists future lineup-customization updates to `config.yaml` via `ConfigManager`, preserving YAML comments while leaving infrastructure settings and `credentials.yaml` secrets read-only from this endpoint.
- `GET /api/admin/discover-lineups` — Wraps `discover_provider_lineups()` so users can search Schedules Direct / Gracenote lineups by ZIP/postal code right from a dropdown in the web UI!

## 4. Web UI Additions (`Admin / Settings` Drawer or Tab)
Add a clean **Settings & Sync Status** view alongside `Guide` and `Timeline`:
- **Dashboard:** Last sync timestamp, channel coverage metrics, EPG item count, active tuner badge, and one-click buttons (`Sync Now (Skip Validation)`, `Dry-Run Preview`, `Full Off-Hours Validate`).
- **Lineup Picker:** Search by postal/ZIP code (`schedules_direct`), add/manage `pipeline.lineups`, toggle `collapse_sd_dupes` / `exclude_audio`, and pin/exclude specific channel slots interactively.
