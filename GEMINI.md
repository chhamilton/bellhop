# GEMINI.md — Environment Context

Welcome to the **Bellhop** workspace.

## Immediate Context & Onboarding
1. **Core Rules & Architecture:** Loaded automatically from [AGENTS.md](./AGENTS.md).
2. **Full Project State & Handoff Dump:** Read [.agents/HANDOFF_STATE.md](./.agents/HANDOFF_STATE.md) at the start of a new task for complete context on repository architecture, state file layout, upstream Xtream / Schedules Direct / Gracenote quirks, multi-lineup + subchannel design, internal scheduling & Admin sync controls, and the next-phase **multi-IPTV-playlist** roadmap.
3. **Workspace Skills (`.agents/skills/`):**
   - `bellhop-pipeline-ops` — Activate when modifying or debugging the 5-phase `PipelineRunner`, two-sided `ThreeBandMatcher` (`src/bellhop/pipeline/matching/`), `StreamValidator`, passthrough EPG verifier, or `SchedulesDirectLineupProvider`.
   - `bellhop-web-and-daemon` — Activate when working on `bellhop serve` (`WebGuideApp`, `TunerSessionManager`, `mpegts.js`/`hls.js` streaming, TypeScript Guide/Timeline/Login/Settings/Admin UI, Docker packaging) or extending `PipelineScheduler`.

## Fresh Machine Setup
If opening this workspace in a fresh container or machine where `.venv` is missing or broken (e.g. Python path changed):
```bash
./.agents/scripts/bootstrap.sh
```
Note: `credentials.yaml`, `config.yaml`, `state/`, `cache/`, `output/`, and `logs/` are gitignored. If transferring via Git only (rather than copying the full directory), copy `credentials.yaml` and `config.yaml` (and optionally `state/` + `output/`) alongside the repository, or regenerate `state/` and `output/` via `.venv/bin/bellhop run` (`validation.enabled` defaults to `true`; pass `--skip validate` to skip live probing).
