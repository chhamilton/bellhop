---
name: bellhop-pipeline-ops
description: >-
  Use this skill when modifying, debugging, or running the 5-phase Bellhop pipeline
  (`PipelineRunner`), two-sided `ThreeBandMatcher` (`src/bellhop/pipeline/matching/`),
  stream validation (`StreamValidator`), passthrough EPG & Xtream exports, or
  Schedules Direct lineup retrieval (`SchedulesDirectLineupProvider`).
---

# Bellhop 5-Phase Pipeline Operations & Development

## Phase Flow (`src/bellhop/pipeline/{runner,runner_types,export_stage,targeted}.py`)
`PipelineRunner(config).run(options)` acquires `PipelineLock` (`state/pipeline.lock`, exiting `3` in CLI if busy), computes `config.schedule_window()` via `bellhop.common.schedule` so `is_cache_fresh` treats any input expiring before the next scheduled occurrence (`next_run_ts`) as stale, executes active phases in order across all configured lineups (`pipeline.lineups` or `pipeline.lineup`), and records outcome telemetry to `state/last_run.json` (`BELLHOP_RUN_TRIGGER_ENV`, skipped cleanly on `--dry-run`, with `bellhop.scheduler` logging sync completion summaries including preemption deferrals). Targeted single-channel modes (`--failover-channel` / `--reprobe-channel`, implemented in `targeted.py`) preserve `state/last_run.json` and `doc.last_summary`, poll teardown release on rescan preflight (`wait_for_teardown=True`), and fast-export via `targeted.fast_export_from_mapping` (delegating to `export_stage.py`) with `allow_network=False` so synthesized logo variants are preserved without network fetches:
1. `lineup` (`src/bellhop/pipeline/lineup_retriever.py` + `src/bellhop/pipeline/providers/schedules_direct.py`) — `30d` TTL (evaluated against `next_run_ts`) in `state/lineups/` retrieving raw Schedules Direct SD-JSON v2 snapshots (preserving broadcast subchannels as `1_000_000 + major * 100 + minor`)
2. `catalog` (`src/bellhop/pipeline/catalog_fetcher.py` + `src/bellhop/xtream/client.py`) — `24h` TTL (evaluated against `next_run_ts`) in `state/catalogs/` fetched once using `config.pipeline_account`
3. `match` (`src/bellhop/pipeline/matching/` + `src/bellhop/pipeline/mapping_state.py`, see `MATCHER.md`) — Independent fingerprinted Side A (SD stations -> `state/match_lineup_cache.json`) and Side B (Xtream streams + preprocessor + external language profiles in `src/bellhop/data/languages/` -> `state/match_provider_cache.json`) via `ThreeBandMatcher` (`engine.py`), post-Side-A dial projection (same-dial HD simulcast collapse, ordinal subchannels, pure semantic `(Language × Genre)` grouping via `semantic_grouping.py`), global Side A/B join onto `state/channel_mapping.json` (v2 keyed by canonical `channel_id`), and `strict: true` diagnostic checks
4. `validate` (`src/bellhop/pipeline/validator.py` + `mapping_state.py`) — Enabled by default (`validation.enabled: true`, `max_tuner_count: 1`, `unchanged: 18h/42h`, `failed: 1h/22h`); gated preflight and mid-run preempted/scaled with bounded preemption retries (`PREEMPTION_API_RETRY_DELAYS_SEC`) via `TunerUsageTracker` (`cache/tuner_usage.json`, ignoring deterministic Stage-1 local/TLS/placeholder errors via `_is_deterministic_stream_failure` and rolling back Stage-1 failed slots on viewer preemption via `rolled_back_sids`), deduplicated flat stream probing across all matched candidate `stream_id`s via `state/stream_probes.json` (keyed by upstream `(category, name, url)` `stream_fingerprint`, paced at `1 / ceil(max_age_hours / 24)` per daily cycle; zero-tuner in-memory sync when fresh; checkpoints every 20 streams)
5. `export` (`src/bellhop/logos/` + `semantic_grouping.py` + `playlist.py` + `xtream_exporter.py` + `epg/xmltv.py` + `epg/sync.py`) — Additive logo cache sync (`prune=False`, `allow_network=False` on fast-export to preserve synthesized variants, evaluating logo TTLs against `next_run_ts`), canonical cluster dedup (Option 1A `"1": "All"` + deduplicated semantic categories, `stream_id = chno`, EPG coalesced onto canonical `channel_id`), sanitized `missing_channels` diagnostics export (`ExportMissingChannelRecord` with optional `channel_id` for admin rescan), `output/lineup_report.json` (single-lineup) or per-lineup `output/reports/<key>.json`, staged `output/xtream/<key>/bellhop_xtream_playlist.json`, ~4 KB upstream `xmltv.php` check, pre-flip SQLite EPG sync via `StaticGuideStore` (`cache/epg.sqlite3` v4), atomic `os.replace` across all lineups, `cache/serve.sock` IPC reload ACK, and post-ACK `prune_deferred_orphans()`

## Safe Verification Workflow
1. Always test logic, `iptv-org` dataset parity, and strict static types first:
   ```bash
   python3 third_party/iptv_org/build.py --verify-only
   .venv/bin/pytest -v
   ```
2. Preview pipeline changes against real workspace state without mutating disk or opening stream connections:
   ```bash
   .venv/bin/bellhop run --dry-run
   ```
3. Run offline export regeneration (after lineup/logo/template edits) or targeted single-channel operations:
   ```bash
   .venv/bin/bellhop run --phase export
   .venv/bin/bellhop run --reprobe-failed --dry-run
   .venv/bin/bellhop run --reprobe-channel <channel_id> --dry-run
   .venv/bin/bellhop run --failover-channel <channel_id> --failed-sids <id1,id2> [--active-sid <id>]
   ```

## Matching, Language Profiles & Pinned `iptv-org` Data
1. High-level matcher design, YAML schemas (`preprocess_file`, `overrides_file`), `strict: true` diagnostics, and cache keys live in `MATCHER.md`.
2. Add or edit language strip profiles under `src/bellhop/data/languages/<iso639_3>.yaml`; side caches invalidate automatically via `compute_languages_digest()`.
3. Maintain pinned upstream CSV patches in `third_party/iptv_org/` per `third_party/iptv_org/README.md`.

## Detailed Scoring & Provider Reference
Read [provider-and-matcher-quirks.md](./references/provider-and-matcher-quirks.md) when debugging Three-Band matcher heuristics, candidate ranking, upstream IPTV naming edge cases, or Schedules Direct / Gracenote wire formats.
