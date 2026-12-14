# Provider Wire Formats & Two-Sided Matcher Reference

## 1. Two-Sided Three-Band Matcher (`src/bellhop/pipeline/matching/` & `MATCHER.md`)
- **Side A (`SdLineupImporter`, `lineup_importer.py` -> `state/match_lineup_cache.json`):** Normalizes Schedules Direct station dicts (`stationID`, `callsign`, `name`, `affiliate`, `broadcastLanguage`, `bcastFlag`, `logo`, `lineup_types`) into `MatchQuery` objects, stripping non-linear/boilerplate titles (Barker/PPV/VOD/Local Origination) and inferring North American metro/Pacific location hints and override matching (`schedules_direct.overrides_file`).
- **Side B (`PlaylistPreprocessor`, `preprocessor.py` + `overrides.py` -> `state/match_provider_cache.json`):** Evaluates top-down YAML directives (built-in default rules or `upstream_xtream.preprocess_file`) across unique `(category, title)` pairs, stripping separators, extracting tech tags, location hints, direction tags, and priority-ordered `BindingHint` preferences (`country`, `region`, `subdivision`, `lang`, `fast`), plus Band 0 provider overrides (`upstream_xtream.overrides_file`).
- **Three-Band Engine (`ThreeBandMatcher`, `engine.py`):**
  - **Band 0:** Manual canonical `channel: "Channel.cc"` / `"Channel.cc@Feed"` or `drop: true` overrides.
  - **Band 1:** Exact lookup across `exact_norm`, `folded_norm`, and `compact_norm` indices of `iptv-org` channel/feed names, `alt_names`, and callsigns, using external per-language article/media-noun strip profiles (`src/bellhop/data/languages/*.yaml`).
  - **Band 2:** Conservative fallback recovery when Band 1 returns no match.
  - **Band 3:** Conjunctive `BindingHint` tier evaluation (`BindingHint.matches_feed`), feed direction/timezone alignment, FAST channel demotion, and `is_main` preference.
- **Post-Side-A Projection & Join (`two_sided.py`, `semantic_grouping.py`, `mapping_state.py`):**
  - Projects dials per lineup (collapsing same-dial SD+HD simulcasts onto HD while preserving cross-dial mirrors and ordinal subchannels), assigns pure semantic `(Language × Genre)` categories (`semantic_grouping.py`, `SEMANTIC_GROUP_MIN_COUNT = 4`), joins Side A & Side B on `(channel_id, feed_id)` (with `channel_id` fallback), and ranks candidate streams by feed match + resolution (`4K` > `FHD` > `HD` > `RAW` > `SD`) + FPS/HEVC + verified `state/stream_probes.json` status. Phase 5 export deduplicates mirrors via `(tvg_id, feed_res_stem, is_4k)` onto canonical HD winners while emitting all dial slots under Option 1A `"All"` (`stream_id = chno`) and coalescing EPG onto the canonical station.
  - Rule diagnostics (`zero_hit` and `over_match` against `max_matches`, defaulting to `1` on `channel:` overrides) fail fast when `strict: true`.

## 2. Schedules Direct / Gracenote SD-JSON Wire Format (`src/bellhop/epg/sd_client.py` & `src/bellhop/pipeline/providers/schedules_direct.py`)
Base URL: `https://json.schedulesdirect.org/20141201`
- **Auth:** `POST /token` with `{"username": "...", "password": "<lowercase_sha1_hex>"}` → returns `{"code": 0, "token": "..."}`. Pass header `token: <token>` on all subsequent requests; re-authenticate on HTTP `401`/`403` or JSON `code` in `{4001, 4003, 4004, 4007, 4009}`.
- **Discovery:** `GET /headends?country=CAN&postalcode=M5V2T6` (no spaces in Canadian postal codes) or US 5-digit ZIP auto-resolved to `country=USA`.
- **Subscription & Retrieval:** `PUT /lineups/{ID}` (if `code == 2100` and `auto_add_lineup=True`), then `GET /lineups/{ID}` → `{"map": [...], "stations": [...], "metadata": {...}}`. Same-dial SD+HD simulcasts collapse onto the HD station, while distinct colliding slots and `atscMajor`/`atscMinor` subchannels (`"channel": "206-1"`) encode deterministically to `1_000_000 + major * 100 + minor` via `src/bellhop/common/dial.py`.
