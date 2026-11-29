# Provider Wire Formats & Matcher Scoring Reference

## 1. `ChannelMatcher` Scoring Summary (`src/bellhop/pipeline/matcher.py` & `matcher_vocab.py`)
- **Hard disqualifiers:** Category banners, `24/7`, `PPV`, `VOD`, `catchup`, `18+`/`XXX`, `audio only` (note: `Adult Swim` and `Radio-Canada` are explicitly whitelisted), generic Gracenote barker/origination placeholders (`EPG Local Origination`, `Local Origination`, `PPV Barker`), per-channel `exclude` phrases, identity baseline `< 40.0`, or total score `< 45.0`.
- **Additive signals:**
  - Manual pin (`pinned_streams`): `1000.0`
  - Exact core alias match: `+65.0` to `+69.0` (`+60.0` phrase match with benign qualifiers; heavy `-15.0` penalty per unrequested spin-off modifier like `2`, `Plus`, `Sci-Fi`, `West`, `Toronto`)
  - Plausible native EPG (`_is_plausible_native_epg`): `+32.0` (exact `tvg_id`) or `+22.0` (verified name/callsign match)
  - Callsign token (`CBFT`, `CFCF`, `WVNY`): `+18.0` (`+56.0` if callsign-only match)
  - Regional alignment: Configured city FSA `+24`, sub-region `+16`, Canada `+12`, US `+12`, East TZ `+5`, FR hint `+5` (penalties: Foreign `-45`, UK `-40`, out-of-region francophone `-28`, unrequested West `-22`, timeshift `+1/+2` `-18`)
  - Quality tier: `4K` `+15`, `FHD/1080p` `+14`, `RAW/60fps` `+11` (or `+4` bonus), `HD` `+10` (category HD `+5.5`), `HEVC` `+2`, `SD` `-8`, `(BK)/Backup` `-10`

## 2. Schedules Direct / Gracenote SD-JSON Wire Format (`src/bellhop/epg/sd_client.py` & `src/bellhop/pipeline/providers/schedules_direct.py`)
Base URL: `https://json.schedulesdirect.org/20141201`
- **Auth:** `POST /token` with `{"username": "...", "password": "<lowercase_sha1_hex>"}` → returns `{"code": 0, "token": "..."}`. Pass header `token: <token>` on all subsequent requests; re-authenticate on HTTP `401`/`403` or JSON `code` in `{4001, 4003, 4004, 4007, 4009}`.
- **Discovery:** `GET /headends?country=CAN&postalcode=M5V2T6` (no spaces in Canadian postal codes) or US 5-digit ZIP auto-resolved to `country=USA`.
- **Subscription & Retrieval:** `PUT /lineups/{ID}` (if `code == 2100` and `auto_add_lineup=True`), then `GET /lineups/{ID}` → `{"map": [...], "stations": [...], "metadata": {...}}`. Same-dial SD+HD simulcasts collapse onto the HD station, while distinct colliding slots and `atscMajor`/`atscMinor` subchannels (`"channel": "206-1"`) encode deterministically to `1_000_000 + major * 100 + minor` via `src/bellhop/common/dial.py`.
