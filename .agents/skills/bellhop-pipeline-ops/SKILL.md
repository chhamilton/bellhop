---
name: bellhop-pipeline-ops
description: >-
  Use this skill when modifying, debugging, or running the 5-phase Bellhop pipeline
  (`PipelineRunner`), channel matching (`ChannelMatcher`), stream validation
  (`StreamValidator`), passthrough EPG & Xtream exports, or lineup backends
  (`schedules_direct`, `yaml`).
---

# Bellhop 5-Phase Pipeline Operations & Development

## Phase Flow (`src/bellhop/pipeline/runner.py`)
`PipelineRunner(config).run(options)` executes canonical phases in order across all configured lineups (`pipeline.lineups` or legacy `pipeline.lineup`):
1. `lineup` (`src/bellhop/pipeline/lineup_retriever.py` + `src/bellhop/pipeline/providers/`) — `30d` TTL in `state/lineups/` (shared `SchedulesDirectLineupProvider` collapsing same-dial SD+HD simulcasts onto HD stations, `IptvOrgClient` with country/language-conflict guards, and callsign metro/Pacific region inference; preserves broadcast subchannels as `1_000_000 + major * 100 + minor`)
2. `catalog` (`src/bellhop/pipeline/catalog_fetcher.py` + `src/bellhop/xtream/client.py`) — `24h` TTL in `state/catalogs/` fetched once using `config.pipeline_account`
3. `match` (`src/bellhop/pipeline/matcher.py` + `src/bellhop/pipeline/matcher_vocab.py` + `src/bellhop/pipeline/mapping_state.py`) — Incremental reconciliation of one global station-keyed `state/channel_mapping.json` (v2 keyed by canonical `channel_id`, migrating v1 `"slots"` & legacy `state/mappings/*.json` history) via 2-stage per-lineup independent matching + cross-lineup consensus (`_match_multi_lineup_consensus`), `upgrade_hysteresis_score = 5.0` (with `legacy_alias` rebrand escape), and barker/origination disqualification
4. `validate` (`src/bellhop/pipeline/validator.py`) — Sequential candidate-only probing via `config.pipeline_account`, deduplicated per `stream_id` across all channels via `state/stream_probes.json` (`only_changed: true` by default; checkpoints every 20 slots)
5. `export` (`src/bellhop/pipeline/playlist.py` + `src/bellhop/pipeline/xtream_exporter.py` + `src/bellhop/epg/xmltv.py` + `src/bellhop/epg/sync.py`) — Projects validated `channel_id` bindings onto per-lineup `output/reports/<key>.json` and credential-free `output/xtream/<key>/`, runs a single ~4 KB upstream `xmltv.php` passthrough check (`verify_epg_endpoint`), and hydrates station-keyed SQLite v4 EPG (`cache/epg.sqlite3`, keyed directly by `channel_id` with no `lineup_channels` table)

## Safe Verification Workflow
1. Always test logic and strict static types first:
   ```bash
   .venv/bin/pytest -v
   ```
2. Preview pipeline changes against real workspace state without mutating disk or opening stream connections:
   ```bash
   .venv/bin/bellhop run --dry-run
   ```
3. Run offline export regeneration (after lineup/logo/template edits):
   ```bash
   .venv/bin/bellhop run --phase export
   ```

## Adding a New Lineup Backend
1. Subclass `LineupProvider` in `src/bellhop/pipeline/providers/base.py`.
2. Implement `supports(lineup_id, backend_hint)` and `retrieve_lineup(...)`.
3. Convert raw channel rows to `RawProviderSlot` and pass through `normalize_provider_slots()` (`src/bellhop/pipeline/providers/normalizer.py`) so SD/HD pairing, alias cleanup, 2D dial grouping, and per-lineup sibling exclusion rules (`RDS` vs `RDS 2`, skipping identical `channel_id`s and sanitized across lineups via `_sanitize_channel_exclusions`) apply automatically.
4. Register the provider in `build_default_providers()` (`src/bellhop/pipeline/lineup_retriever.py`) and add `MockHttpServer` tests in `tests/test_lineup_providers.py`.

## Detailed Scoring & Provider Reference
Read [provider-and-matcher-quirks.md](./references/provider-and-matcher-quirks.md) when tuning candidate scoring weights, handling upstream IPTV naming edge cases, or debugging Schedules Direct / Gracenote wire formats.
