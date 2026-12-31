"""Tests for static pinned `iptv-org` DB builder, patcher, and integrity."""

from __future__ import annotations

import gzip
import importlib.util
import io
import json
import sys
import tarfile
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from bellhop.pipeline.iptv_org import (
  IPTV_ORG_DATASETS,
  IptvOrgError,
  IptvOrgStore,
  clear_iptv_org_cache,
)
from bellhop.pipeline.matching import ThreeBandMatcher
from bellhop.pipeline.matching.models import BindingHint, MatchQuery
from bellhop.pipeline.matching.preprocessor import build_default_preprocessor

REPO_ROOT = Path(__file__).resolve().parents[1]
BUILD_SCRIPT = REPO_ROOT / "third_party" / "iptv_org" / "build.py"
PIN_PATH = REPO_ROOT / "third_party" / "iptv_org" / "pin.json"
STATIC_DB_DIR = REPO_ROOT / "src" / "bellhop" / "data" / "iptv_org"


def _load_build_module() -> ModuleType:
  spec = importlib.util.spec_from_file_location(
    "bellhop_iptv_org_build", BUILD_SCRIPT
  )
  assert spec is not None and spec.loader is not None
  mod = importlib.util.module_from_spec(spec)
  sys.modules[spec.name] = mod
  spec.loader.exec_module(mod)
  return mod


def _minimal_csvs() -> dict[str, bytes]:
  return {
    "blocklist": b"channel,reason,ref\r\n",
    "categories": b"id,name,description\r\ngeneral,General,General TV\r\n",
    "channels": (
      b"id,name,alt_names,network,owners,country,categories,"
      b"is_nsfw,launched,closed,replaced_by,website\r\n"
      b"AlphaTV.us,Alpha TV,Alpha,,,US,general,FALSE,,,,\r\n"
    ),
    "cities": (
      b"country,subdivision,code,name,wikidata_id\r\n"
      b"US,US-NY,USNYC,New York,Q60\r\n"
    ),
    "countries": b"name,code,languages,flag\r\nUnited States,US,eng,\r\n",
    "feeds": (
      b"channel,id,name,alt_names,is_main,broadcast_area,"
      b"timezones,languages,format\r\n"
      b"AlphaTV.us,HD,HD,,TRUE,ct/USNYC,America/New_York,eng,1080i\r\n"
    ),
    "languages": b"code,name\r\neng,English\r\n",
    "logos": (
      b"channel,feed,in_use,tags,width,height,format,url\r\n"
      b"AlphaTV.us,HD,TRUE,,200,100,PNG,https://img.example/alpha.png\r\n"
    ),
    "regions": b"code,name,countries\r\nNAM,North America,US\r\n",
    "subdivisions": (b"country,code,name,parent\r\nUS,US-NY,New York,\r\n"),
    "timezones": b"id,utc_offset,countries\r\nAmerica/New_York,-05:00,US\r\n",
  }


def _make_tarball(
  dest: Path,
  csvs: dict[str, bytes],
  locales: dict[str, bytes] | None = None,
) -> None:
  with tarfile.open(dest, mode="w:gz") as tf:
    # Include nested test fixtures to ensure loader picks root dirs only
    fake_nested = b"id,name\r\nwrong\r\n"
    nested_info = tarfile.TarInfo(
      "database-test/tests/__data__/input/data/channels.csv"
    )
    nested_info.size = len(fake_nested)
    tf.addfile(nested_info, io.BytesIO(fake_nested))

    fake_loc = b'{"AlphaTV.us/name": "WRONG_NESTED"}\n'
    nested_loc_info = tarfile.TarInfo(
      "database-test/tests/__data__/input/locales/es/channels.json"
    )
    nested_loc_info.size = len(fake_loc)
    tf.addfile(nested_loc_info, io.BytesIO(fake_loc))

    for name, payload in csvs.items():
      info = tarfile.TarInfo(f"database-test/data/{name}.csv")
      info.size = len(payload)
      tf.addfile(info, io.BytesIO(payload))

    for rel_path, payload in sorted((locales or {}).items()):
      info = tarfile.TarInfo(f"database-test/{rel_path}")
      info.size = len(payload)
      tf.addfile(info, io.BytesIO(payload))


def test_apply_unified_patch_strict_crlf_and_safety() -> None:
  mod = _load_build_module()
  csvs = {
    "channels": (
      b"id,name\r\nAlpha.us,Alpha\r\nBeta.us,Beta\r\nGamma.us,Gamma\r\n"
    )
  }

  # Empty patch is a clean no-op
  assert mod.apply_unified_patch(csvs, b"   \n") == csvs

  # Strict CRLF add/delete/context replacement
  patch = (
    b"diff --git a/data/channels.csv b/data/channels.csv\n"
    b"--- a/data/channels.csv\n"
    b"+++ b/data/channels.csv\n"
    b"@@ -1,4 +1,4 @@\n"
    b" id,name\r\n"
    b" Alpha.us,Alpha\r\n"
    b"-Beta.us,Beta\r\n"
    b"+BetaPlus.us,Beta+\r\n"
    b" Gamma.us,Gamma\r\n"
  )
  patched = mod.apply_unified_patch(csvs, patch)
  assert patched["channels"] == (
    b"id,name\r\nAlpha.us,Alpha\r\nBetaPlus.us,Beta+\r\nGamma.us,Gamma\r\n"
  )

  # Context mismatch raises PatchApplyError (zero fuzz)
  bad_ctx = patch.replace(b" Alpha.us,Alpha", b" Wrong.us,Wrong")
  with pytest.raises(mod.PatchApplyError, match="mismatch"):
    mod.apply_unified_patch(csvs, bad_ctx)

  # Path traversal and /dev/null targets are rejected
  traversal = patch.replace(b"b/data/channels.csv", b"b/../channels.csv")
  with pytest.raises(mod.PatchApplyError, match="Unsafe path traversal"):
    mod.apply_unified_patch(csvs, traversal)

  devnull = patch.replace(b"a/data/channels.csv", b"/dev/null")
  with pytest.raises(mod.PatchApplyError, match="/dev/null"):
    mod.apply_unified_patch(csvs, devnull)


def test_csv_coercion_and_referential_validation() -> None:
  mod = _load_build_module()
  csvs = _minimal_csvs()
  parsed: dict[str, list[dict[str, Any]]] = {
    name: mod.csv_bytes_to_rows(payload, dataset_name=name)
    for name, payload in csvs.items()
  }
  mod.validate_datasets(parsed)

  ch = parsed["channels"][0]
  assert ch["alt_names"] == ["Alpha"]
  assert ch["is_nsfw"] is False
  assert ch["network"] is None
  lg = parsed["logos"][0]
  assert lg["width"] == 200
  assert lg["in_use"] is True

  # Duplicate channel id
  dup_ch = {k: list(v) for k, v in parsed.items()}
  dup_ch["channels"] = [dict(ch), dict(ch)]
  with pytest.raises(mod.DatasetValidationError, match="Duplicate channel id"):
    mod.validate_datasets(dup_ch)

  # Duplicate feed key (case-insensitive)
  dup_fd = {k: list(v) for k, v in parsed.items()}
  fd = dup_fd["feeds"][0]
  dup_fd["feeds"] = [dict(fd), {**fd, "id": "hd"}]
  with pytest.raises(mod.DatasetValidationError, match="Duplicate feed key"):
    mod.validate_datasets(dup_fd)

  # Orphan feed referencing missing channel
  bad_fd = {k: list(v) for k, v in parsed.items()}
  bad_fd["feeds"] = [{**fd, "channel": "Missing.us"}]
  with pytest.raises(mod.DatasetValidationError, match="missing channel"):
    mod.validate_datasets(bad_fd)

  # Unknown broadcast_area city
  bad_area = {k: list(v) for k, v in parsed.items()}
  bad_area["feeds"] = [{**fd, "broadcast_area": ["ct/UNKNOWN"]}]
  with pytest.raises(mod.DatasetValidationError, match="unknown city"):
    mod.validate_datasets(bad_area)

  # Unknown timezone
  bad_tz = {k: list(v) for k, v in parsed.items()}
  bad_tz["feeds"] = [{**fd, "timezones": ["Mars/Olympus"]}]
  with pytest.raises(mod.DatasetValidationError, match="unknown timezone"):
    mod.validate_datasets(bad_tz)

  # Invalid replaced_by target
  bad_rb = {k: list(v) for k, v in parsed.items()}
  bad_rb["channels"] = [{**ch, "replaced_by": "MissingSuccessor.us"}]
  with pytest.raises(mod.DatasetValidationError, match="replaced_by"):
    mod.validate_datasets(bad_rb)

  # Orphan logo feed
  bad_lg = {k: list(v) for k, v in parsed.items()}
  bad_lg["logos"] = [{**lg, "feed": "NoSuchFeed"}]
  with pytest.raises(mod.DatasetValidationError, match="missing feed"):
    mod.validate_datasets(bad_lg)

  # channel_locales validation: valid row passes, orphan/duplicate fail
  loc_row = {
    "channel": "AlphaTV.us",
    "locale": "es",
    "name": "Alfa TV",
    "alt_names": ["Alfa"],
  }
  valid_loc = {**parsed, "channel_locales": [loc_row]}
  mod.validate_datasets(valid_loc)

  bad_loc_ch = {
    **parsed,
    "channel_locales": [{**loc_row, "channel": "Missing.us"}],
  }
  with pytest.raises(mod.DatasetValidationError, match="missing channel"):
    mod.validate_datasets(bad_loc_ch)

  dup_loc = {
    **parsed,
    "channel_locales": [loc_row, {**loc_row, "locale": "ES"}],
  }
  with pytest.raises(
    mod.DatasetValidationError, match="Duplicate channel_locales key"
  ):
    mod.validate_datasets(dup_loc)


def test_offline_reproducible_build_and_verify(tmp_path: Path) -> None:
  mod = _load_build_module()
  csvs = _minimal_csvs()
  src_repo = tmp_path / "src_repo"
  src_dir = src_repo / "data"
  src_dir.mkdir(parents=True)
  for name, payload in csvs.items():
    (src_dir / f"{name}.csv").write_bytes(payload)

  locales: dict[str, bytes] = {
    "locales/es/channels.json": json.dumps(
      {
        "AlphaTV.us/name": "Alfa TV",
        "AlphaTV.us/alt_names": ["Alfa Español", "alfa español", " "],
        "AlphaTV.us/network": "Ignored Network",
        "Orphan.us/name": "Should Skip",
      }
    ).encode("utf-8"),
    "locales/fr/channels.json": json.dumps(
      {"BetaTV.us/name": "Bêta TV"}
    ).encode("utf-8"),
    # Must be ignored: English mirrors data/*.csv
    "locales/en/channels.json": json.dumps(
      {"AlphaTV.us/name": "Alpha TV EN"}
    ).encode("utf-8"),
    # Must be ignored: feeds.json uses bare feed_id keys upstream
    "locales/es/feeds.json": json.dumps({"HD/name": "HD Español"}).encode(
      "utf-8"
    ),
  }
  for rel_path, payload in locales.items():
    dest_file = src_repo / rel_path
    dest_file.parent.mkdir(parents=True, exist_ok=True)
    dest_file.write_bytes(payload)

  tarball_path = tmp_path / "upstream.tar.gz"
  _make_tarball(tarball_path, csvs, locales=locales)

  patch_dir = tmp_path / "patches"
  patch_dir.mkdir()
  patch_path = patch_dir / "local.patch"
  patch_path.write_bytes(
    b"diff --git a/data/channels.csv b/data/channels.csv\n"
    b"--- a/data/channels.csv\n"
    b"+++ b/data/channels.csv\n"
    b"@@ -1,2 +1,3 @@\n"
    b" id,name,alt_names,network,owners,country,categories,is_nsfw,launched,closed,replaced_by,website\r\n"
    b" AlphaTV.us,Alpha TV,Alpha,,,US,general,FALSE,,,,\r\n"
    b"+BetaTV.us,Beta TV,,,,US,general,FALSE,,,,\r\n"
  )

  pin_path = tmp_path / "pin.json"
  pin_path.write_text(
    json.dumps(
      {
        "schema_version": 1,
        "repository": "https://github.com/iptv-org/database",
        "commit": "abcdef0123456789abcdef0123456789abcdef01",
        "license": "Unlicense",
        "patch": "patches/local.patch",
        "datasets": list(IPTV_ORG_DATASETS),
      }
    ),
    encoding="utf-8",
  )

  out_src = tmp_path / "out_src"
  out_tb = tmp_path / "out_tb"

  m1 = mod.build_database(
    pin_path=pin_path,
    output_dir=out_src,
    source_dir=src_repo,
    update_pin=True,
  )
  assert m1["counts"]["channels"] == 2
  assert m1["counts"]["channel_locales"] == 2

  pin_after = json.loads(pin_path.read_text(encoding="utf-8"))
  assert len(pin_after["upstream_locales_sha256"]) == 64

  m2 = mod.build_database(
    pin_path=pin_path,
    output_dir=out_tb,
    tarball=tarball_path,
  )
  assert m1["files"] == m2["files"]
  assert m1["content_digest"] == m2["content_digest"]
  for name in IPTV_ORG_DATASETS:
    fn = f"{name}.json.gz"
    assert (out_src / fn).read_bytes() == (out_tb / fn).read_bytes()

  # channels.json.gz stays unaltered (localized names NOT folded into alt_names)
  built_channels = json.loads(
    gzip.decompress((out_tb / "channels.json.gz").read_bytes()).decode("utf-8")
  )
  alpha_ch = next(c for c in built_channels if c["id"] == "AlphaTV.us")
  assert alpha_ch["alt_names"] == ["Alpha"]

  # channel_locales.json.gz contains exact non-en channel entries only
  built_locs = json.loads(
    gzip.decompress((out_tb / "channel_locales.json.gz").read_bytes()).decode(
      "utf-8"
    )
  )
  assert built_locs == [
    {
      "channel": "AlphaTV.us",
      "locale": "es",
      "name": "Alfa TV",
      "alt_names": ["Alfa Español"],
    },
    {
      "channel": "BetaTV.us",
      "locale": "fr",
      "name": "Bêta TV",
      "alt_names": [],
    },
  ]

  verified = mod.verify_built_database(pin_path=pin_path, output_dir=out_tb)
  assert verified["content_digest"] == m1["content_digest"]

  # Tampered upstream_locales_sha256 fails build verification
  bad_pin = tmp_path / "bad_pin.json"
  bad_pin_obj = {**pin_after, "upstream_locales_sha256": "0" * 64}
  bad_pin.write_text(json.dumps(bad_pin_obj), encoding="utf-8")
  with pytest.raises(mod.BuildError, match="upstream_locales_sha256"):
    mod.build_database(
      pin_path=bad_pin, output_dir=tmp_path / "out_bad", tarball=tarball_path
    )

  # Tampered channel_locales.json.gz triggers verification failure
  (out_tb / "channel_locales.json.gz").write_bytes(
    gzip.compress(b"[]", mtime=0)
  )
  with pytest.raises(mod.BuildError, match="SHA-256 mismatch"):
    mod.verify_built_database(pin_path=pin_path, output_dir=out_tb)

  # Tampered .json.gz triggers verification failure
  mod.build_database(pin_path=pin_path, output_dir=out_tb, tarball=tarball_path)
  (out_tb / "channels.json.gz").write_bytes(gzip.compress(b"[]", mtime=0))
  with pytest.raises(mod.BuildError, match="SHA-256 mismatch"):
    mod.verify_built_database(pin_path=pin_path, output_dir=out_tb)

  # Restore and test tampered manifest detection
  mod.build_database(pin_path=pin_path, output_dir=out_tb, tarball=tarball_path)
  manifest_obj = json.loads(
    (out_tb / "manifest.json").read_text(encoding="utf-8")
  )
  manifest_obj["content_digest"] = "0" * 64
  (out_tb / "manifest.json").write_text(
    json.dumps(manifest_obj), encoding="utf-8"
  )
  with pytest.raises(mod.BuildError, match="content_digest"):
    mod.verify_built_database(pin_path=pin_path, output_dir=out_tb)

  # Tampered manifest datasets list triggers verification failure
  mod.build_database(pin_path=pin_path, output_dir=out_tb, tarball=tarball_path)
  manifest_ds_obj = json.loads(
    (out_tb / "manifest.json").read_text(encoding="utf-8")
  )
  manifest_ds_obj["datasets"] = [
    d for d in manifest_ds_obj["datasets"] if d != "channel_locales"
  ]
  (out_tb / "manifest.json").write_text(
    json.dumps(manifest_ds_obj), encoding="utf-8"
  )
  with pytest.raises(mod.BuildError, match="datasets"):
    mod.verify_built_database(pin_path=pin_path, output_dir=out_tb)

  # IptvOrgStore.revision(verify_manifest=True) detects tampered or missing
  # channel_locales.json.gz while listed in manifest.datasets.
  mod.build_database(pin_path=pin_path, output_dir=out_tb, tarball=tarball_path)
  store_tb = IptvOrgStore(out_tb)
  valid_rev = store_tb.revision(verify_manifest=True)
  assert valid_rev
  (out_tb / "channel_locales.json.gz").write_bytes(
    gzip.compress(b"[]", mtime=0)
  )
  with pytest.raises(IptvOrgError, match="SHA-256 mismatch"):
    store_tb.revision(verify_manifest=True)
  (out_tb / "channel_locales.json.gz").unlink()
  with pytest.raises(IptvOrgError, match="channel_locales"):
    store_tb.revision(verify_manifest=True)

  # Without manifest.json, revision() incorporates channel_locales.json hash.
  no_manifest_dir = tmp_path / "no_manifest"
  no_manifest_dir.mkdir()
  (no_manifest_dir / "channels.json").write_text("[]", encoding="utf-8")
  (no_manifest_dir / "feeds.json").write_text("[]", encoding="utf-8")
  loc_plain = no_manifest_dir / "channel_locales.json"
  loc_plain.write_text("[]", encoding="utf-8")
  store_plain = IptvOrgStore(no_manifest_dir)
  rev_a = store_plain.revision()
  loc_plain.write_text(
    json.dumps(
      [
        {
          "channel": "AlphaTV.us",
          "locale": "es",
          "name": "Alfa TV",
          "alt_names": [],
        }
      ]
    ),
    encoding="utf-8",
  )
  rev_b = store_plain.revision()
  assert rev_a != rev_b


def test_real_pinned_iptv_org_bundle_and_local_patches() -> None:
  clear_iptv_org_cache()
  mod = _load_build_module()

  expected_commit = str(
    json.loads(PIN_PATH.read_text(encoding="utf-8"))["commit"]
  )
  assert len(expected_commit) == 40

  manifest_check = mod.verify_built_database(
    pin_path=PIN_PATH, output_dir=STATIC_DB_DIR
  )
  assert manifest_check["upstream_commit"] == expected_commit

  store = IptvOrgStore()
  assert store.data_dir == STATIC_DB_DIR
  assert store.is_available() is True

  manifest = store.load_manifest()
  assert manifest.upstream_commit == expected_commit
  assert tuple(manifest.datasets) == IPTV_ORG_DATASETS

  for ds_name in ("countries", "cities", "languages"):
    rows = store.load_dataset(
      ds_name, verify_sha256=manifest.files[f"{ds_name}.json.gz"]
    )
    assert len(rows) == manifest.counts[ds_name]

  matcher = ThreeBandMatcher.from_store(store, verify_manifest=True)
  assert matcher.has_id("ICITelevision.ca")
  assert matcher.has_id("SpaceCityHomeNetwork.us")
  assert matcher.has_id("DisneyJr.be")
  assert matcher.has_id("NTV.ca")
  assert not matcher.has_id("NBALeaguePass750.us")
  # Replaced closed channel resolves forward
  assert matcher.resolve_canonical("HallmarkDrama.us") == "HallmarkFamily.us"
  prep = build_default_preprocessor(matcher.taxonomy)
  rep = matcher.match(prep.parse("US", "Hallmark Drama"))
  assert rep.status == "matched"
  assert rep.channel_id == "HallmarkFamily.us"

  # Verify native channel_locales bundle and unaltered channels.json.gz rows
  loc_rows = store.load_dataset(
    "channel_locales", verify_sha256=manifest.files["channel_locales.json.gz"]
  )
  assert len(loc_rows) > 6000
  assert matcher.channels["DaystarTVEspanol.us"].alt_names == ()
  assert matcher.channels["EuronewsEnglish.fr"].alt_names == ()
  assert matcher.channels["EuronewsFrench.fr"].alt_names == ("Euronews FR",)
  assert matcher.channels["TeletoonFrench.ca"].alt_names == ()

  def _q(
    title: str,
    prefs: tuple[BindingHint, ...],
    *,
    primary_country: str | None,
    primary_has_lang: bool = True,
  ) -> MatchQuery:
    return MatchQuery(
      category_name="test",
      stream_name=title,
      raw_title=title,
      preferences=prefs,
      primary_country=primary_country,
      primary_has_lang=primary_has_lang,
      ota_affiliates=False,
    )

  # Localized names resolve cleanly from channel_locales.json.gz
  assert (
    matcher.match(
      _q(
        "Daystar Español",
        (BindingHint(country="US", lang="spa", fast=False),),
        primary_country="US",
      )
    ).channel_id
    == "DaystarTVEspanol.us"
  )
  assert (
    matcher.match(
      _q(
        "DAYSTAR ESPANOL",
        (BindingHint(country="US", lang="spa"),),
        primary_country="US",
      )
    ).channel_id
    == "DaystarTVEspanol.us"
  )
  assert (
    matcher.match(
      _q(
        "Super Écran",
        (BindingHint(country="CA", lang="fra", fast=False),),
        primary_country="CA",
      )
    ).channel_id
    == "SuperEcran1.ca"
  )
  assert (
    matcher.match(
      _q(
        "Cinemáx",
        (BindingHint(country="US", lang="spa"),),
        primary_country="US",
      )
    ).channel_id
    == "CinemaxLatino.us"
  )
  assert (
    matcher.match(
      _q(
        "Cinemax",
        (BindingHint(country="US", lang="eng"),),
        primary_country="US",
      )
    ).channel_id
    == "Cinemax.us"
  )
  assert (
    matcher.match(
      _q(
        "Télétoon",
        (BindingHint(country="CA", lang="fra"),),
        primary_country="CA",
      )
    ).channel_id
    == "TeletoonFrench.ca"
  )
  assert (
    matcher.match(
      _q(
        "Teletoon",
        (BindingHint(country="CA", lang="eng"),),
        primary_country="CA",
      )
    ).channel_id
    == "CartoonNetwork.ca"
  )

  # Language-qualified Band 3 resolves parent brands natively
  assert (
    matcher.match(
      _q(
        "Euronews",
        (BindingHint(country="FR", lang="eng", fast=False),),
        primary_country="FR",
      )
    ).channel_id
    == "EuronewsEnglish.fr"
  )
  assert (
    matcher.match(
      _q(
        "EURONEWS",
        (
          BindingHint(country="US", lang="eng"),
          BindingHint(country="US", lang="spa"),
        ),
        primary_country="US",
      )
    ).channel_id
    == "EuronewsEnglish.fr"
  )
  assert (
    matcher.match(
      _q(
        "euronews",
        (
          BindingHint(country="CA", lang="fra"),
          BindingHint(country="FR", lang="fra"),
        ),
        primary_country="CA",
      )
    ).channel_id
    == "EuronewsFrench.fr"
  )
  assert (
    matcher.match(
      _q(
        "CGTN",
        (
          BindingHint(country="CA", lang="fra"),
          BindingHint(country="FR", lang="fra"),
          BindingHint(lang="fra"),
        ),
        primary_country="CA",
      )
    ).channel_id
    == "CGTNFrench.cn"
  )
