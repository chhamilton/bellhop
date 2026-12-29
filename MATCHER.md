# Two-Sided Channel Matcher

Bellhop resolves provider channels and upstream IPTV streams onto a common canonical reference—the pinned [`iptv-org/database`](third_party/iptv_org/README.md) channel and feed IDs—before joining them into [`state/channel_mapping.json`](README.md#data--state-structure-layouts).

## 1. Two-Sided Architecture

```text
Side A: Schedules Direct stations ──▶ SdLineupImporter ──▶ ThreeBandMatcher ─┐
                                                                            ├──▶ Join on (channel_id, feed_id)
Side B: Xtream (category, title) ───▶ PlaylistPreprocessor ─▶ ThreeBandMatcher┘    (with channel_id fallback)
```

Instead of matching every stream directly against every lineup channel, each side matches once into canonical `iptv-org` `(channel_id, feed_id)` targets via the same [`ThreeBandMatcher`](src/bellhop/pipeline/matching/engine.py):

- **Side A (Lineup):** Normalizes raw Schedules Direct stations (`SdLineupImporter`) with inferred metro/region hints, callsigns, languages, and optional SD overrides (`pipeline.lineup.schedules_direct.overrides_file` or `pipeline.lineups.<key>.schedules_direct.overrides_file`), resolving each unique SD station ID.
- **Side B (Provider):** Preprocesses unique `(category, title)` stream pairs (`PlaylistPreprocessor`) and optional provider overrides (`upstream_xtream.overrides_file`) into cleaned query titles, flags, and priority-ordered `BindingHint` preferences.
- **Join & Projection:** Matches each SD station to candidate streams sharing `(channel_id, feed_id)` (or falling back to `channel_id`), projects dials onto each configured lineup (collapsing same-dial SD/HD simulcasts onto HD while preserving cross-dial mirrors and broadcast subchannels), and builds global candidate lists in `state/channel_mapping.json`.

## 2. Independent Side Caches & Incremental Rebuilds

Matching state is split across two independent caches stored under `state/`:

- `state/match_lineup_cache.json` (Side A, keyed by SD station ID)
- `state/match_provider_cache.json` (Side B, keyed by `(category, title)`)

Each side recomputes **only** when its own inputs or shared matcher artifacts change:

- **Side A recomputes** when raw SD lineup metadata or configured SD override files change.
- **Side B recomputes** when the unique set of `(category, title)` pairs, `upstream_xtream.preprocess_file`, or `upstream_xtream.overrides_file` changes.
- **Both recompute** when the pinned `iptv-org` dataset manifest, language strip profiles (`src/bellhop/data/languages/`), or `MATCHER_ALGO_VERSION` change, or when running `bellhop run --reset-mapping`.
- **URL-only refreshes:** If stream URLs change without changing `(category, title)`, Bellhop updates candidate URLs in `state/channel_mapping.json` and invalidates affected stream validations in place (while preserving queued `upgraded_pending_validation` and `unmatched` slots) without re-running matching.

## 3. Three-Band Matching Engine

Both Side A and Side B pass `MatchQuery` objects through `ThreeBandMatcher` (`src/bellhop/pipeline/matching/engine.py`):

1. **Band 0 — Manual Overrides (`overrides.py`):** Exact canonical assignments (`channel: "Channel.cc"` or `"Channel.cc@Feed"`, optionally marked `fallback: true` for provider-mislabeled swaps) or explicit exclusions (`drop: true`).
2. **Band 1 — Normalized Name & Alias Lookup:** Exact hash lookups against indexed `iptv-org` names, `alt_names`, localized names from `channel_locales.json.gz` (indexed at the `alt` tier so localized primary names never collide with English primary names), callsigns, and feed labels. Language-specific article and media-noun stripping uses external YAML profiles in [`src/bellhop/data/languages/`](src/bellhop/data/languages/) (`eng.yaml`, `fra.yaml`, `spa.yaml`). Add `<iso639_3>.yaml` to support another language without modifying code.
3. **Band 2 — Prefix & Token Fallbacks:** Conservative fallback matching when Band 1 yields no direct hit (for example, stripping recognized prefix tokens or recovering unambiguous callsign/brand variants).
4. **Band 3 — Disambiguation, Language-Qualified Parent Brands & Feed Selection:** Evaluates suffix/symmetric language stripping, language-qualified parent-brand resolution (e.g., `Euronews` + `eng` -> `Euronews English` locked strictly to `tier.lang == p0_lang` and primary names), priority-ordered `BindingHint` conjuncts (`country`, `region`, `subdivision`, `lang`, `fast`), feed direction/timezone alignment (e.g., East/West/Pacific), and `is_main` preference to select the winning `(channel_id, feed_id)`.

## 4. Configuration: Preprocessor, Overrides & `strict: true`

### Provider Preprocessor (`upstream_xtream.preprocess_file`)

Top-down YAML rules normalize messy provider titles and extract location/language hints before Side B matching:

```yaml
version: 1
rules:
  - id: ca_news
    category_regex: '^CA\s*\|'
    category_not_regex: '\bVOD\b'   # optional exclusion
    title_regex: '^(?:CA|CAN)[:|\s]+' # optional title filter
    if_no_preferences: false          # optional guard
    drop: false                       # drop matching streams early
    stop: false                       # stop evaluating later rules
    strip: always                     # always | optional | never
    tech_tag: true                    # strip matching HD/FHD/4K tag into tech_tags
    subdivision_country: CA           # parse named `(?P<state>...)` hints under CA
    flags:                            # optional query booleans (e.g. ota_affiliates)
      ota_affiliates: true
    max_matches: 500                  # optional over-match ceiling
    preferences:                      # priority-ordered BindingHint list
      - {country: "CA", lang: "eng"}
      - {country: "CA"}
```

### Band 0 Overrides (`overrides_file`)

Both `upstream_xtream.overrides_file` (Side B) and per-lineup `schedules_direct.overrides_file` (`pipeline.lineup.schedules_direct.overrides_file` / `pipeline.lineups.<key>.schedules_direct.overrides_file` for Side A) share the same override file schema:

```yaml
version: 1
overrides:
  - id: pin_ctv_mtl
    source_id: "12345"                # optional SD station ID (Side A)
    group_regex: '^CA\s*\|'           # optional category/group regex
    title_regex: '^CTV\s+Montreal\b'  # optional stream/station title regex
    channel: "CFCF.ca@SD"             # "Channel.cc" or "Channel.cc@Feed"
    fallback: false                   # optional: true demotes provider-mislabeled swaps below working native streams
    max_matches: 1                    # defaults to 1 when `channel` is set
  - id: drop_barker
    title_regex: '\bBarker\b'
    drop: true                        # mutually exclusive with `channel` and `fallback`
```

### Rule Diagnostics & `strict: true`

- Both preprocessor rules and overrides record **`zero_hit`** diagnostics (matched 0 distinct inputs) and **`over_match`** diagnostics (exceeded `max_matches`, which defaults to `1` for `channel:` overrides).
- Diagnostics are persisted in Side A and Side B caches. With `strict: false` (default), Bellhop logs warnings; with `strict: true` in `config.yaml`, `bellhop run` fails fast on unknown config keys or any rule diagnostic—even on cached runs—until resolved.

## 5. Post-Side-A Projection & Candidate Ranking

After joining Side A and Side B into global channels (`two_sided.py` and `mapping_state.py`):

- **Subchannels & Simulcast Projection:** ATSC/cable subchannels (`5.1`, `206-1`) encode to `1_000_000 + major * 100 + minor` (with ordinal inference on ordered SD maps) while preserving fractional display dials. Same-dial SD/HD simulcasts collapse onto HD; cross-dial SD/HD/mirror slots remain intact in projection and deduplicate onto canonical HD winners (`HD > non-SD > +1000/+600 offset > tier > lowest dial`) during Phase 5 export (`resolve_emitted_groups_and_dedup`).
- **Semantic Grouping & Filters:** Channels receive pure semantic `(Language × Genre)` groups via [`semantic_grouping.py`](src/bellhop/pipeline/semantic_grouping.py) (`SEMANTIC_GROUP_MIN_COUNT = 4` language/theme split, dedicated `Shopping`/`Religious` buckets, single-language minority pool naming) and optional `excluded_channels` / `exclude_audio` filters.
- **Candidate Ordering:** Joined streams rank by canonical feed alignment, **measured `ffprobe` resolution and frame rate over provider title tags** (`4K` > `FHD` > `HD` > `SD`, with sub-480p SD penalized), backup-stream demotion (`(BK)`, `⁽ᴮᴷ⁾`, `BACKUP`), and validated health (`state/stream_probes.json`), while `is_4k` stations require genuine 4K-eligible feeds and reject probed non-4K streams without tainting non-4K slots. Normal Band 0 overrides tie `Band1` primary exact-name precision, whereas `fallback: true` overrides (used for provider-mislabeled swaps) sort strictly behind all working native candidates so they only apply when no working native stream exists.

## 6. Pinned `iptv-org` Dataset & Code Map

See [`third_party/iptv_org/README.md`](third_party/iptv_org/README.md) for upstream dataset pinning, local patches (`patches/iptv_org_local_fixes.patch`), `channel_locales.json.gz` compilation, and offline verification (`build.py --verify-only`).

| Module (`src/bellhop/pipeline/matching/`) | Responsibility |
|---|---|
| [`models.py`](src/bellhop/pipeline/matching/models.py) | `MatchQuery`, `MatchResult`, `BindingHint`, normalizers, diagnostics |
| [`languages.py`](src/bellhop/pipeline/matching/languages.py) | Per-language YAML strip profile loader (`src/bellhop/data/languages/`) |
| [`taxonomy.py`](src/bellhop/pipeline/matching/taxonomy.py) | Country, region, subdivision, and city lookups from pinned `iptv-org` data |
| [`preprocessor.py`](src/bellhop/pipeline/matching/preprocessor.py) | Single-pass YAML playlist preprocessor and preference compiler |
| [`overrides.py`](src/bellhop/pipeline/matching/overrides.py) | Shared Band 0 override compiler and diagnostic evaluator |
| [`lineup_importer.py`](src/bellhop/pipeline/matching/lineup_importer.py) | Schedules Direct raw station normalizer and logo selector |
| [`engine.py`](src/bellhop/pipeline/matching/engine.py) | `ThreeBandMatcher` Bands 0–3 indexing and resolution logic |
| [`side_caches.py`](src/bellhop/pipeline/matching/side_caches.py) | Fingerprinted Side A / Side B caches and cached runners |
| [`two_sided.py`](src/bellhop/pipeline/matching/two_sided.py) | Dial projection, same-dial HD simulcast collapse, and Side A/B join |
| [`../semantic_grouping.py`](src/bellhop/pipeline/semantic_grouping.py) | Pure semantic `(Language × Genre)` grouping, 4K isolation, & dedup |
| [`../mapping_state.py`](src/bellhop/pipeline/mapping_state.py) | Incremental reconciliation into `state/channel_mapping.json` |
