# Pinned `iptv-org` Database Build Infrastructure

Bellhop uses a static, reproducible build of [`iptv-org/database`](https://github.com/iptv-org/database) (public domain / Unlicense) combined with a checked-in unified diff patch ([`patches/iptv_org_local_fixes.patch`](./patches/iptv_org_local_fixes.patch)) rather than fetching live metadata at runtime.

## Files

- [`pin.json`](./pin.json) — Pinned upstream Git commit SHA, patch SHA-256, upstream CSV SHA-256 digests, upstream `locales/*/channels.json` aggregate SHA-256 (`upstream_locales_sha256`), dataset row counts, and expected gzipped JSON output SHA-256 digests.
- [`patches/iptv_org_local_fixes.patch`](./patches/iptv_org_local_fixes.patch) — Local channel, feed, and logo fixes maintained on top of the pinned upstream commit until corresponding upstream PRs land.
- [`build.py`](./build.py) — Stdlib-only Python >= 3.10 builder and offline verifier. Reads upstream CSVs plus non-English `locales/<lang>/channels.json` (compiled into `channel_locales.json.gz`), verifies digests, applies the patch byte-exact with zero fuzz, validates schema keys and referential integrity across all 12 datasets, and writes deterministic `<dataset>.json.gz` plus `manifest.json` outputs into `src/bellhop/data/iptv_org/`.

## Build & Verify Commands

```bash
# Default: download pinned upstream tarball, verify CSV hashes, patch, validate, and build
python3 third_party/iptv_org/build.py

# Build offline from a local upstream tarball or directory
python3 third_party/iptv_org/build.py --tarball /path/to/<commit>.tar.gz
python3 third_party/iptv_org/build.py --source-dir /path/to/iptv-org-database

# Verify built artifacts (`src/bellhop/data/iptv_org/`) and patch against pin.json offline
python3 third_party/iptv_org/build.py --verify-only
```

## Migrating to a Newer Upstream Commit

1. Fetch or download the target upstream commit tarball from `https://github.com/iptv-org/database`.
2. In a clean checkout at the new upstream commit, remove any hunks from `patches/iptv_org_local_fixes.patch` that have already landed upstream and refresh the remaining diff:
   ```bash
   git diff --binary -- data/channels.csv data/feeds.csv data/logos.csv > patches/iptv_org_local_fixes.patch
   ```
   (If all local fixes have been upstreamed, leave `patches/iptv_org_local_fixes.patch` empty — `build.py` treats an empty patch as a clean no-op.)
3. Regenerate `pin.json` and rebuild `src/bellhop/data/iptv_org/`:
   ```bash
   python3 third_party/iptv_org/build.py --update-pin --commit <40-char-sha> --tarball /path/to/<commit>.tar.gz
   ```
4. Verify reproducible offline verification passes:
   ```bash
   python3 third_party/iptv_org/build.py --verify-only
   ```
