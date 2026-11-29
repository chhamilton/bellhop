"""Focused unit tests for Phase (3) `mapping_state` 5.0-pt hysteresis rules."""

from __future__ import annotations

import json
from pathlib import Path

from bellhop.config import AppConfig, LineupConfig, StateConfig
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.mapping_state import (
  CandidateRecord,
  ChannelMappingSlot,
  MappingDocument,
  MappingUpdateSummary,
  _reconcile_single_slot,
  load_stream_probe_cache,
  merge_lineups_unique_channels,
  reconcile_rough_mapping,
  save_stream_probe_cache,
)
from bellhop.pipeline.models import (
  LineupChannel,
  ProbeResult,
  XtreamAccountInfo,
  XtreamStream,
)
from bellhop.xtream.client import XtreamCatalog


def _rds_channel() -> LineupChannel:
  return LineupChannel(
    chno=1108,
    sd_chno=108,
    name="RDS",
    group="Sports",
    language="fr",
    callsign="RDS",
    tvg_id="RDS.ca",
  )


def test_hysteresis_retains_incumbent_below_threshold_and_queues_upgrade_above() -> (
  None
):
  """Verify <5.0 gain keeps incumbent while >=5.0 queues pending validation."""
  ch = _rds_channel()
  incumbent = CandidateRecord(
    stream_id=100,
    name="QC | RDS HD",
    score=100.0,
    validation_status="valid",
  )
  old_slot = ChannelMappingSlot(
    chno=1108,
    name="RDS",
    group="Sports",
    preferred_stream_id=100,
    preferred_source="validated",
    change_status="unchanged",
    candidates=[incumbent],
  )

  # 1. +4.9 score gain (< 5.0 hysteresis): incumbent #100 retained without churn
  minor_new = CandidateRecord(
    stream_id=101,
    name="QC | RDS FHD",
    score=104.9,
    validation_status="unvalidated",
  )
  kept = _reconcile_single_slot(
    ch=ch,
    candidates=[minor_new, incumbent],
    old_slot=old_slot,
    pinned_id=None,
    catalog_ids={100, 101},
    hysteresis=5.0,
  )
  assert kept.preferred_stream_id == 100
  assert kept.preferred_source == "validated"
  assert kept.change_status == "candidates_updated"

  # 2. +6.0 score gain (>= 5.0 hysteresis) with unvalidated challenger:
  #    keeps validated incumbent #100 active for live viewers while flagging
  #    `upgraded_pending_validation` so Phase (4) probes #102!
  major_new = CandidateRecord(
    stream_id=102,
    name="QC | RDS 4K 60FPS",
    score=106.0,
    validation_status="unvalidated",
  )
  pending = _reconcile_single_slot(
    ch=ch,
    candidates=[major_new, incumbent],
    old_slot=old_slot,
    pinned_id=None,
    catalog_ids={100, 102},
    hysteresis=5.0,
  )
  assert pending.preferred_stream_id == 100
  assert pending.preferred_source == "validated"
  assert pending.change_status == "upgraded_pending_validation"
  assert pending.candidates[0].stream_id == 102


def test_reconcile_missing_invalid_pinned_and_unmatched_transitions() -> None:
  """Verify missing/invalid incumbent promotion, override, & unmatched."""
  ch = _rds_channel()
  cand_a = CandidateRecord(
    stream_id=200,
    name="QC | RDS Primary",
    score=110.0,
    validation_status="valid",
  )
  cand_b = CandidateRecord(
    stream_id=201, name="QC | RDS Backup", score=98.0, validation_status="valid"
  )

  # Initial match on empty state
  initial = _reconcile_single_slot(
    ch=ch,
    candidates=[cand_a, cand_b],
    old_slot=None,
    pinned_id=None,
    catalog_ids={200, 201},
    hysteresis=5.0,
  )
  assert initial.change_status == "new"
  assert initial.preferred_stream_id == 200
  assert initial.preferred_source == "validated"

  # Previous stream disappeared from upstream catalog -> promotes #201
  missing = _reconcile_single_slot(
    ch=ch,
    candidates=[cand_b],
    old_slot=initial,
    pinned_id=None,
    catalog_ids={201},
    hysteresis=5.0,
  )
  assert missing.change_status == "replaced_missing"
  assert missing.preferred_stream_id == 201

  # Previous stream marked invalid during probing -> promotes #201
  invalid_a = CandidateRecord(
    stream_id=200,
    name="QC | RDS Primary",
    score=110.0,
    validation_status="invalid",
  )
  replaced_inv = _reconcile_single_slot(
    ch=ch,
    candidates=[invalid_a, cand_b],
    old_slot=initial,
    pinned_id=None,
    catalog_ids={200, 201},
    hysteresis=5.0,
  )
  assert replaced_inv.change_status == "replaced_invalid"
  assert replaced_inv.preferred_stream_id == 201

  # Pinned stream overrides scoring
  pinned = _reconcile_single_slot(
    ch=ch,
    candidates=[cand_a, cand_b],
    old_slot=initial,
    pinned_id=201,
    catalog_ids={200, 201},
    hysteresis=5.0,
  )
  assert pinned.preferred_stream_id == 201
  assert pinned.preferred_source == "pinned"

  # All candidates invalid -> unmatched
  unmatched = _reconcile_single_slot(
    ch=ch,
    candidates=[invalid_a],
    old_slot=initial,
    pinned_id=None,
    catalog_ids={200},
    hysteresis=5.0,
  )
  assert unmatched.change_status == "unmatched"
  assert unmatched.preferred_stream_id is None


def test_mapping_summary_roundtrip_west_merge_probe_redaction_and_pin_cleanup(
  tmp_path: Path,
) -> None:
  """Verify summary persistence, merge, probe redaction, and pin cleanup."""
  # 1. `MappingDocument.last_summary` round-trips cleanly
  doc = MappingDocument(
    last_summary=MappingUpdateSummary(
      unchanged_slots=12,
      new_slots=3,
      upgraded_slots=1,
    )
  )
  rt = MappingDocument.from_dict(doc.to_dict())
  assert rt.last_summary.unchanged_slots == 12
  assert rt.last_summary.new_slots == 3
  assert rt.last_summary.upgraded_slots == 1

  # 2. `merge_lineups_unique_channels`: East+West does not poison `"west"`
  east = CableLineup(
    lineup_id="LU-EAST",
    provider="Cable East",
    market="East",
    postal_prefix="",
    channels=[
      LineupChannel(
        chno=200,
        name="CTV Audio",
        group="Audio",
        language="en",
        channel_id="10050",
        regions=["ca"],
      ),
      LineupChannel(
        chno=201,
        name="Shared East",
        group="General",
        language="en",
        channel_id="10051",
        regions=["ca"],
      ),
    ],
  )
  west = CableLineup(
    lineup_id="LU-WEST",
    provider="Cable West",
    market="West",
    postal_prefix="",
    channels=[
      LineupChannel(
        chno=1200,
        name="CTV HD",
        group="Broadcast",
        language="en",
        channel_id="10050",
        regions=["ca", "west"],
      ),
      LineupChannel(
        chno=202,
        name="Shared West",
        group="General",
        language="en",
        channel_id="10051",
        regions=["ca", "west"],
      ),
    ],
  )
  merged = {
    c.channel_id: c for c in merge_lineups_unique_channels([east, west])
  }
  # Non-audio representative wins over Audio even when listed second
  assert merged["10050"].name == "CTV HD"
  assert merged["10050"].regions == ["ca"]
  # `"west"` is NOT added when at least one lineup entry is non-west
  assert "west" not in merged["10051"].regions

  # 3. `save_stream_probe_cache` redacts secrets in written URLs/errors
  probe_path = tmp_path / "stream_probes.json"
  save_stream_probe_cache(
    {
      501: ProbeResult(
        stream_id=501,
        url="http://up.example/live/u/super_secret_pw/501.ts",
        ok=False,
        error="HTTP 401 at http://up.example/live/u/super_secret_pw/501.ts",
      )
    },
    probe_path,
    redact_secret="super_secret_pw",
  )
  raw_probes = probe_path.read_text(encoding="utf-8")
  assert "super_secret_pw" not in raw_probes
  assert json.loads(raw_probes)["probes"]["501"]["ok"] is False
  loaded_probes = load_stream_probe_cache(probe_path)
  assert (
    501 in loaded_probes and "super_secret_pw" not in loaded_probes[501].url
  )
  corrupt_probe_probe = tmp_path / "corrupt_probes.json"
  corrupt_probe_probe.write_text("{bad json", encoding="utf-8")
  assert load_stream_probe_cache(corrupt_probe_probe) == {}

  # v1 `"slots"` sharing canonical `channel_id` keep strongest status + pins
  merged_v1 = MappingDocument.from_dict(
    {
      "schema_version": 1,
      "slots": {
        "108": {
          "chno": 108,
          "name": "TSN",
          "group": "Sports",
          "tvg_id": "TSN.ca",
          "pinned_stream_id": 41,
          "preferred_stream_id": 41,
          "preferred_source": "rough_match",
          "candidates": [
            {"stream_id": 41, "name": "CA: TSN SD", "score": 80.0}
          ],
        },
        "1108": {
          "chno": 1108,
          "sd_chno": 108,
          "name": "TSN HD",
          "group": "Sports",
          "tvg_id": "TSN.ca",
          "preferred_stream_id": 42,
          "preferred_source": "validated",
          "candidates": [
            {
              "stream_id": 42,
              "name": "CA: TSN FHD",
              "score": 95.0,
              "validation_status": "valid",
            }
          ],
        },
      },
    }
  )
  assert len(merged_v1.channels) == 1
  tsn_slot = next(iter(merged_v1.channels.values()))
  assert tsn_slot.pinned_stream_id == 41
  assert tsn_slot.preferred_stream_id == 42

  # 4. Per-lineup pin isolation + clearing removed zombie pins from YAML
  ch_lu1 = LineupChannel(
    chno=101,
    name="AlphaNews",
    group="News",
    language="en",
    channel_id="id-1",
    aliases=["AlphaNews"],
  )
  ch_lu2 = LineupChannel(
    chno=101,
    name="BetaSports",
    group="Sports",
    language="en",
    channel_id="id-2",
    aliases=["BetaSports"],
  )
  catalog = XtreamCatalog(
    account=XtreamAccountInfo(username="u"),
    categories={"1": "News"},
    streams=[
      XtreamStream(stream_id=701, name="EN: AlphaNews HD", category_id="1"),
      XtreamStream(stream_id=702, name="EN: BetaSports HD", category_id="1"),
    ],
  )
  cfg = AppConfig(
    project_root=tmp_path,
    state=StateConfig(state_dir=tmp_path / "state"),
    default_lineup="lu1",
    lineups={
      "lu1": LineupConfig(
        lineup_id="LU-1",
        pinned_streams={101: 701},
      ),
      "lu2": LineupConfig(
        lineup_id="LU-2",
      ),
    },
  )
  lu1 = CableLineup(
    lineup_id="LU-1",
    provider="P1",
    market="M1",
    postal_prefix="",
    channels=[ch_lu1],
  )
  lu2 = CableLineup(
    lineup_id="LU-2",
    provider="P2",
    market="M2",
    postal_prefix="",
    channels=[ch_lu2],
  )
  mapped_first = reconcile_rough_mapping(
    None,
    [lu1, lu2],
    catalog,
    cfg,
  )
  assert mapped_first.channels["id-1"].pinned_stream_id == 701
  # Lineup `lu2`'s dial 101 must NOT receive `lu1`'s pin!
  assert mapped_first.channels["id-2"].pinned_stream_id is None

  # Remove pin from config and reconcile again -> zombie pin clears cleanly
  cfg_unpinned = AppConfig(
    project_root=tmp_path,
    state=StateConfig(state_dir=tmp_path / "state"),
    default_lineup="lu1",
    lineups={
      "lu1": LineupConfig(lineup_id="LU-1", pinned_streams={}),
      "lu2": LineupConfig(lineup_id="LU-2"),
    },
  )
  mapped_after = reconcile_rough_mapping(
    mapped_first,
    [lu1, lu2],
    catalog,
    cfg_unpinned,
  )
  assert mapped_after.channels["id-1"].pinned_stream_id is None
  assert mapped_after.channels["id-1"].preferred_source != "pinned"
