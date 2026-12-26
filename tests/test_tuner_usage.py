"""Tests for cross-process `TunerUsageTracker` & latency reconciliation."""

from __future__ import annotations

import asyncio
import json
import os
import stat
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web

import bellhop.pipeline.validator as validator_mod
from bellhop.common.accounts import UserAccount
from bellhop.common.tuner_usage import (
  BELLHOP_TUNER_STATE_ENV,
  MAX_REDIRECT_CLAIMS_PER_KEY,
  MAX_STATE_FILE_BYTES,
  SharedTunerStore,
  TunerUsageTracker,
  UpstreamTunerInfo,
  client_key_for,
  tuner_key_for,
)
from bellhop.config import load_config
from bellhop.pipeline.lineup_loader import CableLineup
from bellhop.pipeline.mapping_state import (
  CandidateRecord,
  ChannelMappingSlot,
  MappingDocument,
  load_stream_probe_cache,
  save_stream_probe_cache,
  validate_mapping_candidates,
)
from bellhop.pipeline.models import LineupChannel, ProbeResult, XtreamStream
from bellhop.pipeline.runner import (
  PipelineRunner,
  PipelineRunOptions,
  _format_probe_failure,
)
from bellhop.pipeline.validator import StreamValidator
from bellhop.serve import UnifiedServeServer
from tests.conftest import (
  TEST_PASSWORD_HASH,
  TEST_WEB_PASSWORD,
  make_mock_sd_lineup_payload,
  make_test_account,
  write_minimal_xtream_export,
  write_mock_sd_snapshot,
)
from tests.fake_xtream_server import FakeStreamDef, FakeXtreamServer
from tests.http_mock import TestHttpClient


@dataclass(slots=True)
class _SimConn:
  conn_id: int
  label: str
  visible_at: float
  closed_at: float | None = None
  teardown_at: float | None = None


@dataclass
class SimulatedUpstreamProvider:
  """Virtual-clock upstream Xtream emulator with onset/teardown lag."""

  max_connections: int = 1
  onset_lag_sec: float = 8.0
  teardown_lag_sec: float = 12.0
  status: str = "Active"
  exp_date: str | None = "1893456000"
  now: float = 100.0
  fail_next: int = 0
  fetch_count: int = 0
  evicted_count: int = 0
  evicted_labels: list[str] = field(default_factory=list)
  _seq: int = 0
  _conns: list[_SimConn] = field(default_factory=list)

  def advance(self, seconds: float) -> float:
    self.now += seconds
    return self.now

  def _prune(self) -> None:
    self._conns = [
      c
      for c in self._conns
      if c.closed_at is None
      or (c.teardown_at is not None and self.now < c.teardown_at)
    ]

  def live_connections(self) -> list[_SimConn]:
    self._prune()
    return [c for c in self._conns if c.closed_at is None]

  def open_stream(self, label: str) -> int:
    """Open an upstream stream; steals oldest live connection if at limit."""
    self._prune()
    live = [c for c in self._conns if c.closed_at is None]
    while len(live) >= self.max_connections:
      victim = live.pop(0)
      victim.closed_at = self.now
      victim.teardown_at = self.now + self.teardown_lag_sec
      self.evicted_count += 1
      self.evicted_labels.append(victim.label)
    self._seq += 1
    self._conns.append(
      _SimConn(
        conn_id=self._seq,
        label=label,
        visible_at=self.now + self.onset_lag_sec,
      )
    )
    return self._seq

  def stop_stream(self, conn_id: int) -> None:
    for conn in self._conns:
      if conn.conn_id == conn_id and conn.closed_at is None:
        conn.closed_at = self.now
        conn.teardown_at = self.now + self.teardown_lag_sec
        return

  def reported_active_cons(self) -> int:
    self._prune()
    count = 0
    for conn in self._conns:
      if self.now >= conn.visible_at and (
        conn.closed_at is None
        or (conn.teardown_at is not None and self.now < conn.teardown_at)
      ):
        count += 1
    return count

  async def fetcher(
    self, _server_url: str, _account: UserAccount
  ) -> UpstreamTunerInfo | None:
    self.fetch_count += 1
    if self.fail_next > 0:
      self.fail_next -= 1
      return None
    return UpstreamTunerInfo(
      status=self.status,
      exp_date=self.exp_date,
      is_trial=False,
      active_connections=self.reported_active_cons(),
      max_connections=self.max_connections,
      fetched_at=self.now,
    )


def _assert_no_secrets_in_file(path: Path, *forbidden: str) -> None:
  raw = path.read_text(encoding="utf-8")
  for item in forbidden:
    assert item not in raw, f"Unexpected secret/identifier {item!r} in {path}"


def test_tuner_usage_privacy_env_override_and_permissions(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify secret-free keys, file permissions, & env path override."""
  assert tuner_key_for("http://TV.EXAMPLE.COM:8080/", "alice") == tuner_key_for(
    "https://tv.example.com:8080", "alice"
  )
  assert tuner_key_for("tv.example.com:8080", "alice") == tuner_key_for(
    "https://TV.EXAMPLE.COM:8080/", "alice"
  )
  assert tuner_key_for("http://", "alice") == ""
  assert tuner_key_for("", "alice") == ""
  assert tuner_key_for("http://tv.example.com", "") == ""
  assert client_key_for("10.0.0.5", "TiviMate/4.7") != client_key_for(
    "10.0.0.6", "TiviMate/4.7"
  )

  custom_path = tmp_path / "shared" / "custom_tuner.json"
  monkeypatch.setenv(BELLHOP_TUNER_STATE_ENV, str(custom_path))
  cfg_path = tmp_path / "config.yaml"
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xt_a"
    xtream_password: "xt_apw"
    upstream_username: "secret_up_user"
    upstream_password: "secret_up_pw"
""",
    encoding="utf-8",
  )
  cfg_path.write_text(
    f'credentials_file: "{creds_path}"\n',
    encoding="utf-8",
  )
  cfg = load_config(cfg_path)
  assert cfg.tuner_usage_path() == custom_path.resolve()

  clock = [500.0]
  tracker = TunerUsageTracker(
    custom_path,
    clock=lambda: clock[0],
  )
  acct = cfg.accounts[0]
  tracker.record_web_relay(
    "http://private.upstream.local:8080",
    acct,
    session_token="s1",
  )
  tracker.record_xtream_redirect(
    "http://private.upstream.local:8080",
    acct,
    client_key=client_key_for("192.168.1.44", "VLC"),
  )

  mode = stat.S_IMODE(custom_path.stat().st_mode)
  assert mode == 0o600
  _assert_no_secrets_in_file(
    custom_path,
    "secret_up_user",
    "secret_up_pw",
    "private.upstream.local",
    "192.168.1.44",
    "xt_apw",
  )


@pytest.mark.asyncio
async def test_cross_instance_atomic_rendezvous_ttl_and_surf_dedup(
  tmp_path: Path,
) -> None:
  """Verify two processes share state atomically without PID checks."""
  state_path = tmp_path / "cache" / "tuner_usage.json"
  sim = SimulatedUpstreamProvider(max_connections=2, now=100.0)
  acct = make_test_account(
    account_id="alice",
    upstream_username="up_alice",
    upstream_password="up_alice_pw",
  )
  url = "http://up.example:8080"

  serve_tracker = TunerUsageTracker(
    state_path,
    upstream_fetcher=sim.fetcher,
    instance_id="serve-container:1",
    clock=lambda: sim.now,
  )
  cli_tracker = TunerUsageTracker(
    state_path,
    upstream_fetcher=sim.fetcher,
    instance_id="cli-container:1",
    clock=lambda: sim.now,
  )

  # Concurrent mutations across instances preserve both claims atomically.
  await asyncio.gather(
    asyncio.to_thread(
      serve_tracker.record_web_relay,
      url,
      acct,
      session_token="web-1",
      ttl_sec=10.0,
    ),
    asyncio.to_thread(
      cli_tracker.acquire_validator_claim,
      url,
      acct,
      slots=1,
      ttl_sec=10.0,
    ),
  )

  # Second instance observes both claims & cached upstream with 0 fetches.
  snap1 = await serve_tracker.get_usage(url, acct)
  assert sim.fetch_count == 1
  assert snap1.bellhop_active == 2
  assert snap1.free_slots == 0

  snap2 = await cli_tracker.get_usage(url, acct)
  assert sim.fetch_count == 1
  assert snap2.bellhop_active == 2
  assert snap2.free_slots == 0

  # Stale session_token cannot release newer web session.
  serve_tracker.record_web_relay(
    url,
    acct,
    session_token="web-2",
    ttl_sec=10.0,
  )
  assert (
    serve_tracker.release_web_relay(url, acct, session_token="web-1") is False
  )
  assert serve_tracker.get_local_usage(url, acct).bellhop_active == 2

  # Channel-surfing same client_key deduplicates to 1 redirect slot;
  # a second distinct device adds a second slot.
  serve_tracker.release_web_relay(url, acct, session_token="web-2")
  cli_tracker.release_validator_claim(url, acct)
  ck_tv = client_key_for("10.0.0.10", "TiviMate")
  ck_phone = client_key_for("10.0.0.11", "UHF")
  serve_tracker.record_xtream_redirect(url, acct, client_key=ck_tv)
  serve_tracker.record_xtream_redirect(url, acct, client_key=ck_tv)
  assert serve_tracker.get_local_usage(url, acct).redirect_pending == 1
  serve_tracker.record_xtream_redirect(url, acct, client_key=ck_phone)
  assert serve_tracker.get_local_usage(url, acct).redirect_pending == 2

  # Simulated crash: TTL expiry prunes claims cleanly across instances.
  sim.advance(25.0)
  snap_after = cli_tracker.get_local_usage(url, acct)
  assert snap_after.effective_active == 0
  assert snap_after.free_slots == 2


@pytest.mark.asyncio
async def test_n1_all_three_paths_and_decision_matrix(tmp_path: Path) -> None:
  """Verify N=1 onset/teardown lag across Web, Redirect, & Direct paths."""
  state_path = tmp_path / "cache" / "tuner_usage.json"
  sim = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=8.0, teardown_lag_sec=12.0, now=1000.0
  )
  acct = make_test_account(upstream_username="u1", upstream_password="p1")
  url = "http://up.example:8080"
  tracker = TunerUsageTracker(
    state_path,
    upstream_fetcher=sim.fetcher,
    upstream_ttl_sec=25.0,
    error_ttl_sec=30.0,
    bellhop_claim_ttl_sec=30.0,
    redirect_ttl_sec=20.0,
    onset_settle_sec=12.0,
    teardown_settle_sec=15.0,
    clock=lambda: sim.now,
  )

  # Cold start populates upstream cleanly (0/1).
  s0 = await tracker.get_usage(url, acct)
  assert (s0.effective_active, s0.max_connections, s0.free_slots) == (0, 1, 1)
  assert sim.fetch_count == 1

  # Path 1: Web Guide starts streaming (upstream still says 0 due to 8s lag).
  conn_w1 = sim.open_stream("web-ch1")
  tracker.record_web_relay(
    url,
    acct,
    session_token="w1",
  )
  s_w0 = await tracker.get_usage(url, acct)
  assert sim.fetch_count == 1  # No extra upstream fetch needed
  assert (s_w0.bellhop_active, s_w0.external_active, s_w0.effective_active) == (
    1,
    0,
    1,
  )
  assert s_w0.free_slots == 0

  # Preflight validation sees local exhaustion and short-circuits (0 fetches).
  preflight_busy = await tracker.get_usage(
    url, acct, purpose="validation_preflight"
  )
  assert preflight_busy.free_slots == 0
  assert sim.fetch_count == 1

  # At t+9s (U now flipped 0->1), still inside onset_settle_sec, force status:
  sim.advance(9.0)
  assert sim.reported_active_cons() == 1
  s_w9 = await tracker.get_usage(url, acct, force_refresh=True)
  assert sim.fetch_count == 2
  # Delta +1 reconciles web_relay without double-counting (still 1/1).
  assert (s_w9.bellhop_settled, s_w9.bellhop_pending, s_w9.external_active) == (
    1,
    0,
    0,
  )
  assert (s_w9.effective_active, s_w9.free_slots) == (1, 0)

  # Channel switch in Web Guide while U=1 still lags:
  sim.stop_stream(conn_w1)
  tracker.release_web_relay(url, acct, session_token="w1")
  sim.advance(0.2)
  conn_w2 = sim.open_stream("web-ch2")
  tracker.record_web_relay(
    url,
    acct,
    session_token="w2",
  )
  s_switch = await tracker.get_usage(url, acct)
  assert (s_switch.raw_effective_active, s_switch.effective_active) == (1, 1)

  # Stop Web Guide -> upstream teardown lag lasts 12s.
  sim.stop_stream(conn_w2)
  tracker.release_web_relay(url, acct, session_token="w2")
  sim.advance(3.0)
  assert sim.reported_active_cons() == 1
  s_td3 = await tracker.get_usage(url, acct)
  assert sim.fetch_count == 2  # Within first 5s step, resolved locally
  assert (s_td3.effective_active, s_td3.free_slots) == (1, 0)
  assert s_td3.is_releasing is True

  # First teardown step (+5s -> +6s): upstream still 1 -> stays releasing.
  sim.advance(3.0)
  assert sim.reported_active_cons() == 1
  s_td6 = await tracker.get_usage(url, acct)
  assert sim.fetch_count == 3
  assert (s_td6.effective_active, s_td6.free_slots) == (1, 0)
  assert s_td6.is_releasing is True

  # Past teardown lag -> stepped poll observes 0 and clears releasing.
  sim.advance(10.0)
  assert sim.reported_active_cons() == 0
  s_td16 = await tracker.get_usage(url, acct)
  assert sim.fetch_count == 4
  assert (s_td16.effective_active, s_td16.free_slots) == (0, 1)
  assert s_td16.is_releasing is False

  # Path 2: Bellhop Xtream 302 redirect (client connects; U flips at +8s).
  ck = client_key_for("10.1.2.3", "TiviMate")
  tracker.record_xtream_redirect(url, acct, client_key=ck)
  conn_r = sim.open_stream("xt-ch3")
  s_r0 = await tracker.get_usage(url, acct)
  assert sim.fetch_count == 4  # Resolved locally right after redirect
  assert (s_r0.redirect_pending, s_r0.effective_active, s_r0.free_slots) == (
    1,
    1,
    0,
  )

  # Past onset_settle_sec (12s): tracker auto-polls upstream & reconciles.
  sim.advance(13.0)
  assert sim.reported_active_cons() == 1
  s_r13 = await tracker.get_usage(url, acct)
  assert sim.fetch_count == 5
  assert (
    s_r13.redirect_pending,
    s_r13.external_active,
    s_r13.effective_active,
  ) == (
    0,
    1,
    1,
  )

  # Unfollowed 302 self-heals after 20s redirect_ttl_sec:
  sim.stop_stream(conn_r)
  sim.advance(30.0)
  s_idle = await tracker.get_usage(url, acct)
  assert (s_idle.effective_active, s_idle.free_slots) == (0, 1)
  tracker.record_xtream_redirect(url, acct, client_key=ck)
  assert tracker.get_local_usage(url, acct).effective_active == 1
  sim.advance(21.0)
  s_healed = await tracker.get_usage(url, acct)
  assert (s_healed.redirect_pending, s_healed.effective_active) == (0, 0)

  # Path 3: Direct external viewer caught on preflight or TTL.
  conn_ext = sim.open_stream("direct-external")
  sim.advance(9.0)
  assert sim.reported_active_cons() == 1
  s_ext_pf = await tracker.get_usage(url, acct, purpose="validation_preflight")
  assert (s_ext_pf.external_active, s_ext_pf.free_slots) == (1, 0)
  sim.stop_stream(conn_ext)
  sim.advance(15.0)

  # Error handling: status backs off; preflight reports upstream_error.
  prev_fetches = sim.fetch_count
  sim.fail_next = 2
  s_err1 = await tracker.get_usage(url, acct, purpose="validation_preflight")
  assert s_err1.upstream_error is True
  assert sim.fetch_count == prev_fetches + 1
  # Passive status check respects error_ttl_sec backoff (0 fetches).
  sim.advance(5.0)
  s_backoff = await tracker.get_usage(url, acct, purpose="status")
  assert sim.fetch_count == prev_fetches + 1
  assert s_backoff.upstream_error is True


@pytest.mark.asyncio
async def test_n2_three_paths_partial_reconcile_and_net_zero_race(
  tmp_path: Path,
) -> None:
  """Verify N=2 accounting across simultaneous local, redirect, & external."""
  state_path = tmp_path / "cache" / "tuner_usage.json"
  sim = SimulatedUpstreamProvider(
    max_connections=2, onset_lag_sec=8.0, teardown_lag_sec=12.0, now=2000.0
  )
  acct = make_test_account(upstream_username="u2", upstream_password="p2")
  url = "http://up.example:8080"
  tracker = TunerUsageTracker(
    state_path,
    upstream_fetcher=sim.fetcher,
    upstream_ttl_sec=25.0,
    onset_settle_sec=12.0,
    teardown_settle_sec=15.0,
    redirect_ttl_sec=20.0,
    clock=lambda: sim.now,
  )

  # Case A: Remote #1 already settled (U=1), Web #2 starts (t=0, U still 1).
  conn_rem1 = sim.open_stream("remote-1")
  sim.advance(9.0)
  s_init = await tracker.get_usage(url, acct)
  assert (
    s_init.external_active,
    s_init.effective_active,
    s_init.free_slots,
  ) == (
    1,
    1,
    1,
  )

  conn_web2 = sim.open_stream("web-2")
  tracker.record_web_relay(
    url,
    acct,
    session_token="tok2",
  )
  s_a0 = await tracker.get_usage(url, acct)
  # CRITICAL for N>1: must be 2/2 immediately (not 1/2!).
  assert (
    s_a0.bellhop_active,
    s_a0.external_active,
    s_a0.effective_active,
    s_a0.free_slots,
  ) == (1, 1, 2, 0)

  # At t+13s, U flips 1->2 and reconciles Web #2 cleanly (still 2/2).
  sim.advance(13.0)
  assert sim.reported_active_cons() == 2
  s_a13 = await tracker.get_usage(url, acct)
  assert (
    s_a13.bellhop_settled,
    s_a13.bellhop_pending,
    s_a13.external_active,
    s_a13.effective_active,
    s_a13.free_slots,
  ) == (1, 0, 1, 2, 0)

  # Web #2 stops; after teardown settles, drops back to 1/2 cleanly.
  sim.stop_stream(conn_web2)
  tracker.release_web_relay(url, acct, session_token="tok2")
  sim.advance(16.0)
  s_a_done = await tracker.get_usage(url, acct)
  assert (
    s_a_done.external_active,
    s_a_done.effective_active,
    s_a_done.free_slots,
  ) == (
    1,
    1,
    1,
  )

  # Case B: Net-zero race (Remote #1 drops -1 while Redirect #2 joins +1).
  sim.stop_stream(conn_rem1)
  ck_r2 = client_key_for("10.0.0.2", "TiviMate")
  tracker.record_xtream_redirect(url, acct, client_key=ck_r2)
  conn_r2 = sim.open_stream("redir-2")
  s_race0 = await tracker.get_usage(url, acct)
  assert s_race0.effective_active == 2
  assert s_race0.free_slots == 0
  # At t+13s: Remote #1 finished teardown (-1) & Redirect #2 appeared -> U=1.
  sim.advance(13.0)
  assert sim.reported_active_cons() == 1
  s_race13 = await tracker.get_usage(url, acct, force_refresh=True)
  assert s_race13.effective_active == 2  # Conservative inside 20s redirect TTL
  # At t+21s: redirect TTL expires -> self-heals to U=1 -> 1/2 (1 free!).
  sim.advance(8.0)
  s_race21 = await tracker.get_usage(url, acct)
  assert (
    s_race21.redirect_pending,
    s_race21.effective_active,
    s_race21.free_slots,
  ) == (
    0,
    1,
    1,
  )

  # Clear all, then Case C: Two staggered redirects -> partial U 0->1 then 1->2.
  sim.stop_stream(conn_r2)
  sim.advance(26.0)
  s_clean = await tracker.get_usage(url, acct)
  assert s_clean.effective_active == 0

  ck_1 = client_key_for("10.0.0.1", "TiviMate")
  ck_2 = client_key_for("10.0.0.2", "Infuse")
  tracker.record_xtream_redirect(url, acct, client_key=ck_1)
  c1 = sim.open_stream("redir-a")
  sim.advance(3.0)
  tracker.record_xtream_redirect(url, acct, client_key=ck_2)
  c2 = sim.open_stream("redir-b")
  s_both = tracker.get_local_usage(url, acct)
  assert (
    s_both.redirect_pending,
    s_both.effective_active,
    s_both.free_slots,
  ) == (
    2,
    2,
    0,
  )

  # At t=9s since c1 (t=6s since c2): U flips 0->1 -> only redir-a reconciles!
  sim.advance(6.0)
  assert sim.reported_active_cons() == 1
  s_part = await tracker.get_usage(url, acct, force_refresh=True)
  assert (
    s_part.redirect_pending,
    s_part.external_active,
    s_part.effective_active,
  ) == (
    1,
    2,
    2,
  )

  # At t=12s since c1: U flips 1->2 -> redir-b reconciles cleanly!
  sim.advance(3.0)
  assert sim.reported_active_cons() == 2
  s_full = await tracker.get_usage(url, acct, force_refresh=True)
  assert (
    s_full.redirect_pending,
    s_full.external_active,
    s_full.effective_active,
  ) == (
    0,
    2,
    2,
  )
  sim.stop_stream(c1)
  sim.stop_stream(c2)


@pytest.mark.asyncio
async def test_n3_three_paths_mixed_and_validator_budget(
  tmp_path: Path,
) -> None:
  """Verify N=3 mixes all 3 paths and validator self-exclusion."""
  state_path = tmp_path / "cache" / "tuner_usage.json"
  sim = SimulatedUpstreamProvider(
    max_connections=3, onset_lag_sec=8.0, teardown_lag_sec=12.0, now=3000.0
  )
  acct = make_test_account(upstream_username="u3", upstream_password="p3")
  url = "http://up.example:8080"
  tracker = TunerUsageTracker(
    state_path,
    upstream_fetcher=sim.fetcher,
    onset_settle_sec=12.0,
    teardown_settle_sec=15.0,
    redirect_ttl_sec=20.0,
    clock=lambda: sim.now,
  )

  # Remote #1 settled (U=1) + Web #2 settled (U=2) + Validator (1 slot) = 3/3!
  c_ext = sim.open_stream("ext-1")
  c_web = sim.open_stream("web-2")
  tracker.record_web_relay(
    url,
    acct,
    session_token="w2",
  )
  sim.advance(13.0)
  s_two = await tracker.get_usage(url, acct)
  assert (s_two.bellhop_active, s_two.external_active, s_two.free_slots) == (
    1,
    1,
    1,
  )

  val_cid = tracker.acquire_validator_claim(url, acct, slots=1)
  s_val = tracker.get_local_usage(url, acct)
  assert (
    s_val.bellhop_active,
    s_val.external_active,
    s_val.effective_active,
  ) == (
    2,
    1,
    3,
  )
  # Validator's own free budget ignores its own claim -> sees 1 slot for itself!
  assert (
    s_val.free_slots_for_validator(
      baseline_external=s_two.upstream_external_active,
      exclude_claim_id=val_cid,
    )
    == 1
  )

  # External user #3 hits redirect -> Validator loses last free slot.
  tracker.record_xtream_redirect(
    url, acct, client_key=client_key_for("10.9.9.9", "Kodi")
  )
  s_three = tracker.get_local_usage(url, acct)
  assert (
    s_three.free_slots_for_validator(
      baseline_external=s_two.upstream_external_active,
      exclude_claim_id=val_cid,
    )
    == 0
  )
  sim.stop_stream(c_ext)
  sim.stop_stream(c_web)


def _setup_pipeline_workspace(
  tmp_path: Path,
  server_url: str,
  *,
  stations: Sequence[tuple[int, str, int, str]],
  concurrency: int = 2,
  with_epg: bool = False,
) -> Path:
  state_dir = tmp_path / "state"
  sd_stations = [
    {
      "stationID": str(st_id),
      "name": name,
      "callsign": name.replace(" ", "")[:8].upper(),
      "broadcastLanguage": ["en"],
    }
    for st_id, name, _chno, _epg in stations
  ]
  sd_map = [
    {"stationID": str(st_id), "channel": str(chno)}
    for st_id, _name, chno, _epg in stations
  ]
  write_mock_sd_snapshot(
    state_dir,
    make_mock_sd_lineup_payload(
      lineup_id="CAN-0000001-X",
      provider="Sample Fiber TV",
      market="Montréal, QC",
      postal_prefix="H3B",
      stations=sd_stations,
      channel_map=sd_map,
    ),
  )
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "up_user"
    upstream_password: "up_pass"
    pipeline: true
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  state_dir: "{state_dir}"
  cache_dir: "{tmp_path / "cache"}"
  report_path: "{tmp_path / "output" / "report.json"}"
  xtream_output_dir: "{tmp_path / "output" / "xtream"}"
upstream_xtream:
  server_url: "{server_url}"
web_server:
  enabled: true
  host: "127.0.0.1"
  port: 0
xtream_server:
  enabled: true
  host: null
  port: null
schedule:
  enabled: false
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  validation:
    enabled: true
    max_tuner_count: {concurrency}
    unchanged:
      min_age_hours: 18.0
      max_age_hours: 42.0
    failed:
      min_age_hours: 1.0
      max_age_hours: 6.0
  logos:
    enabled: false
  epg:
    verify: {str(with_epg).lower()}
""",
    encoding="utf-8",
  )
  return cfg_path


@pytest.mark.asyncio
async def test_pipeline_runner_validation_preflight_busy_failclosed_and_local_bypass(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  """Verify Runner skips when busy/failing closed and bypasses HTTP locally."""
  monkeypatch.setattr(validator_mod, "DEFAULT_USE_FFPROBE", False)
  monkeypatch.setattr(validator_mod, "DEFAULT_INTER_PROBE_DELAY_SEC", 0.01)
  monkeypatch.setattr(validator_mod, "DEFAULT_MIN_BYTES_TO_READ", 4096)
  api_hits: list[str] = []
  stream_hits: list[int] = []
  sim_state: dict[str, Any] = {"active_cons": "1", "fail_api": False}

  async def handle_api(request: web.Request) -> web.Response:
    action = request.query.get("action", "")
    if not action:
      api_hits.append("auth")
      if sim_state["fail_api"]:
        return web.Response(status=503, text="Upstream error")
      return web.json_response(
        {
          "user_info": {
            "username": "up_user",
            "status": "Active",
            "auth": 1,
            "active_cons": sim_state["active_cons"],
            "max_connections": "1",
          },
          "server_info": {"server_protocol": "http"},
        }
      )
    if action == "get_live_categories":
      return web.json_response([{"category_id": "1", "category_name": "CA"}])
    return web.json_response(
      [
        {
          "stream_id": 501,
          "name": "CA: YTV",
          "category_id": "1",
          "epg_channel_id": "YTV.ca",
        }
      ]
    )

  async def handle_stream(request: web.Request) -> web.Response:
    sid = int(request.match_info["sid"].split(".", 1)[0])
    stream_hits.append(sid)
    return web.Response(status=200, body=b"G" + b"\x00" * 5000)

  app = web.Application()
  app.router.add_get("/player_api.php", handle_api)
  app.router.add_get("/live/{u}/{p}/{sid}", handle_stream)
  runner = web.AppRunner(app)
  await runner.setup()
  site = web.TCPSite(runner, "127.0.0.1", 0)
  await site.start()
  try:
    port = int(runner.addresses[0][1])
    cfg_path = _setup_pipeline_workspace(
      tmp_path,
      f"http://127.0.0.1:{port}",
      stations=[(10552, "YTV", 552, "YTV.ca")],
    )
    cfg = load_config(cfg_path)

    # First run matches only (populate catalog + match state, skip validate)
    await PipelineRunner(cfg).run(PipelineRunOptions(skip_phases=["validate"]))

    # 1. Upstream active_cons=1 -> validation defers without probing.
    api_hits.clear()
    res_busy = await PipelineRunner(cfg).run(
      PipelineRunOptions(phases=["validate", "export"])
    )
    assert res_busy.validation_skipped_reason is not None
    assert "Upstream tuner busy" in res_busy.validation_skipped_reason
    assert "validate" in res_busy.skipped_phases
    assert stream_hits == []
    assert len(api_hits) == 1

    # 2. Local Bellhop peer holds web_relay -> skips with 0 upstream API hits!
    peer = TunerUsageTracker(cfg.tuner_usage_path(), instance_id="peer-serve")
    peer.record_web_relay(
      cfg.xtream.server_url,
      cfg.accounts[0],
      session_token="s1",
    )
    api_hits.clear()
    res_local_web = await PipelineRunner(cfg).run(
      PipelineRunOptions(phases=["validate", "export"])
    )
    assert res_local_web.validation_skipped_reason is not None
    assert "Upstream tuner busy" in res_local_web.validation_skipped_reason
    assert api_hits == []
    assert stream_hits == []
    peer.release_web_relay(cfg.xtream.server_url, cfg.accounts[0])

    # 3. Peer holds xtream_redirect -> also skips with 0 upstream API hits!
    peer.record_xtream_redirect(
      cfg.xtream.server_url,
      cfg.accounts[0],
      client_key=client_key_for("10.0.0.2", "TiviMate"),
    )
    res_local_redir = await PipelineRunner(cfg).run(
      PipelineRunOptions(phases=["validate", "export"])
    )
    assert res_local_redir.validation_skipped_reason is not None
    assert "Upstream tuner busy" in res_local_redir.validation_skipped_reason
    assert api_hits == []
    await peer.close()

    # 4. Wait until redirect expires -> upstream API fails -> fail closed!
    (cfg.tuner_usage_path()).unlink()
    sim_state["fail_api"] = True
    res_err = await PipelineRunner(cfg).run(
      PipelineRunOptions(phases=["validate", "export"])
    )
    assert res_err.validation_skipped_reason == (
      "Upstream Xtream account status unavailable (tuner availability unknown)"
    )
    assert "validate" in res_err.skipped_phases
    assert stream_hits == []

    # 5. N=2 preflight clamps concurrency to remaining free slots.
    sim_state["fail_api"] = False
    cfg_n2_path = _setup_pipeline_workspace(
      tmp_path / "n2_runner",
      f"http://127.0.0.1:{port}",
      stations=[(10552, "YTV", 552, "YTV.ca")],
      concurrency=4,
    )
    cfg_n2 = load_config(cfg_n2_path)
    await PipelineRunner(cfg_n2).run(
      PipelineRunOptions(skip_phases=["validate"])
    )

    async def handle_api_n2(request: web.Request) -> web.Response:
      action = request.query.get("action", "")
      if not action:
        return web.json_response(
          {
            "user_info": {
              "username": "up_user",
              "status": "Active",
              "auth": 1,
              "active_cons": sim_state["active_cons"],
              "max_connections": "2",
            },
            "server_info": {"server_protocol": "http"},
          }
        )
      return await handle_api(request)

    app_n2 = web.Application()
    app_n2.router.add_get("/player_api.php", handle_api_n2)
    app_n2.router.add_get("/live/{u}/{p}/{sid}", handle_stream)
    r_n2 = web.AppRunner(app_n2)
    await r_n2.setup()
    s_n2 = web.TCPSite(r_n2, "127.0.0.1", 0)
    await s_n2.start()
    try:
      n2_url = f"http://127.0.0.1:{int(r_n2.addresses[0][1])}"
      cfg_n2.xtream.server_url = n2_url
      sim_state["active_cons"] = "2"
      res_n2_full = await PipelineRunner(cfg_n2).run(
        PipelineRunOptions(phases=["validate"])
      )
      assert res_n2_full.validation_skipped_reason is not None
      assert "2/2 active" in res_n2_full.validation_skipped_reason

      sim_state["active_cons"] = "1"
      res_n2_one = await PipelineRunner(cfg_n2).run(
        PipelineRunOptions(phases=["validate"])
      )
      assert res_n2_one.validation_skipped_reason is None
      assert res_n2_one.validation_probed_streams == 1
    finally:
      await r_n2.cleanup()
  finally:
    await runner.cleanup()


def _make_mapping_doc_and_lineups(
  channels: Sequence[tuple[int, str, int]],
) -> tuple[MappingDocument, list[CableLineup]]:
  lu_channels = [
    LineupChannel(
      chno=chno,
      channel_number=str(chno),
      channel_id=str(cid),
      name=name,
      group="General",
      language="en",
    )
    for cid, name, chno in channels
  ]
  doc = MappingDocument.empty("CAN-01")
  for cid, name, chno in channels:
    doc.channels[str(cid)] = ChannelMappingSlot(
      chno=chno,
      channel_number=str(chno),
      channel_id=str(cid),
      name=name,
      group="General",
      language="en",
      preferred_stream_id=cid,
      preferred_source="matched",
      candidates=[
        CandidateRecord(
          stream_id=cid,
          name=name,
          direct_source=f"http://up.example/live/u/p/{cid}.ts",
          score=100.0,
        )
      ],
    )
  return doc, [
    CableLineup(
      lineup_id="CAN-01",
      provider="Test",
      market="MTL",
      postal_prefix="H3B",
      channels=lu_channels,
    )
  ]


def _make_valid_probe(sid: int) -> ProbeResult:
  return ProbeResult(
    stream_id=sid,
    url=f"http://up.example/live/u/p/{sid}.ts",
    ok=True,
    http_status=200,
    bytes_read=16384,
    ts_sync_verified=True,
    ffprobe_checked=True,
    video_codec="h264",
    audio_codec="aac",
    audio_languages=["en"],
  )


class _ScriptedValidator(StreamValidator):
  """Validator with scripted probe outcomes and shared tuner event hooks."""

  def __init__(
    self,
    config: Any,
    account: Any,
    outcomes: dict[int, ProbeResult],
    *,
    on_probe: Any = None,
    **kwargs: Any,
  ) -> None:
    super().__init__(config, account, **kwargs)
    self._outcomes = outcomes
    self._on_probe = on_probe
    self.probed_order: list[int] = []

  async def _execute_two_stage_probe(
    self,
    stream: XtreamStream,
    client: aiohttp.ClientSession,
    *,
    allow_audio_only: bool = False,
  ) -> ProbeResult:
    _ = (client, allow_audio_only)
    self.probed_order.append(stream.stream_id)
    if self._on_probe is not None:
      res = self._on_probe(stream.stream_id)
      if asyncio.iscoroutine(res):
        await res
    return self._outcomes[stream.stream_id]


@pytest.mark.asyncio
async def test_validator_n1_midrun_local_and_remote_preemption(
  tmp_path: Path,
) -> None:
  """Verify N=1 mid-run yield, remote preemption, & false-alarm recovery."""
  cfg_path = _setup_pipeline_workspace(
    tmp_path,
    "http://up.example:8080",
    stations=[(101, "C1", 101, "C1"), (102, "C2", 102, "C2")],
    concurrency=1,
  )
  cfg = load_config(cfg_path)
  acct = cfg.accounts[0]

  async def _no_sleep(_sec: float) -> None:
    await asyncio.sleep(0)

  # Case 1: Peer web_relay appears after ch 101 -> ch 102 stays unvalidated.
  sim1 = SimulatedUpstreamProvider(max_connections=1, now=100.0)
  tracker1 = TunerUsageTracker(
    tmp_path / "t1.json",
    upstream_fetcher=sim1.fetcher,
    clock=lambda: sim1.now,
  )
  peer1 = TunerUsageTracker(
    tmp_path / "t1.json",
    instance_id="peer-serve",
    clock=lambda: sim1.now,
  )
  doc1, lus1 = _make_mapping_doc_and_lineups(
    [(101, "C1", 101), (102, "C2", 102), (103, "C3", 103)]
  )

  def _on_probe_local(sid: int) -> None:
    if sid == 101:
      peer1.record_web_relay(
        cfg.xtream.server_url,
        acct,
        session_token="user1",
      )

  val1 = _ScriptedValidator(
    cfg,
    None,
    {s: _make_valid_probe(s) for s in (101, 102, 103)},
    on_probe=_on_probe_local,
    tuner_usage=tracker1,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc1, lus1, cfg, validator=val1)
  assert val1.aborted_by_tuner_busy is True
  assert val1.probed_order == [101]
  assert doc1.channels["101"].preferred_source == "validated"
  assert doc1.channels["102"].preferred_source == "matched"
  assert doc1.channels["102"].candidates[0].validation_status == "unvalidated"
  assert doc1.channels["103"].candidates[0].validation_status == "unvalidated"
  assert (
    tracker1.get_local_usage(cfg.xtream.server_url, acct).bellhop_active == 1
  )

  # Case 2: Remote Stage 1->2 steal -> discards 102 probe, preserves 101.
  sim2 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, now=200.0
  )
  tracker2 = TunerUsageTracker(
    tmp_path / "t2.json",
    upstream_fetcher=sim2.fetcher,
    clock=lambda: sim2.now,
  )
  doc2, lus2 = _make_mapping_doc_and_lineups(
    [(101, "C1", 101), (102, "C2", 102), (103, "C3", 103)]
  )

  def _on_probe_remote_steal(sid: int) -> None:
    if sid == 102:
      sim2.open_stream("direct-viewer")

  outcomes2 = {
    101: _make_valid_probe(101),
    102: ProbeResult(
      stream_id=102,
      url="http://up.example/live/u/p/102.ts",
      ok=False,
      http_status=200,
      ffprobe_checked=True,
      error="ffprobe failed: End of file",
    ),
    103: _make_valid_probe(103),
  }
  val2 = _ScriptedValidator(
    cfg,
    None,
    outcomes2,
    on_probe=_on_probe_remote_steal,
    tuner_usage=tracker2,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc2, lus2, cfg, validator=val2)
  assert val2.aborted_by_tuner_busy is True
  assert val2.probed_order == [101, 102]
  assert doc2.channels["101"].preferred_source == "validated"
  assert doc2.channels["102"].candidates[0].validation_status == "unvalidated"
  assert 102 not in val2._probe_cache

  # Case 3: Genuine dead stream (Stage 2 fail while upstream is 0/1).
  sim3 = SimulatedUpstreamProvider(max_connections=1, now=300.0)
  tracker3 = TunerUsageTracker(
    tmp_path / "t3.json",
    upstream_fetcher=sim3.fetcher,
    clock=lambda: sim3.now,
  )
  doc3, lus3 = _make_mapping_doc_and_lineups(
    [(101, "C1", 101), (102, "C2", 102), (103, "C3", 103)]
  )
  val3 = _ScriptedValidator(
    cfg,
    None,
    outcomes2,
    tuner_usage=tracker3,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc3, lus3, cfg, validator=val3)
  assert val3.aborted_by_tuner_busy is False
  assert val3.probed_order == [101, 102, 103]
  assert doc3.channels["101"].preferred_source == "validated"
  assert doc3.channels["102"].candidates[0].validation_status == "invalid"
  assert doc3.channels["103"].preferred_source == "validated"

  # Case 4: 3 consecutive Stage 1 failures trigger preemption & burst purge.
  sim4 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, now=400.0
  )
  tracker4 = TunerUsageTracker(
    tmp_path / "t4.json",
    upstream_fetcher=sim4.fetcher,
    clock=lambda: sim4.now,
  )
  doc4, lus4 = _make_mapping_doc_and_lineups(
    [(i, f"C{i}", i) for i in (101, 102, 103, 104, 105)]
  )

  def _on_probe_burst(sid: int) -> None:
    if sid == 102:
      sim4.open_stream("direct-viewer")

  outcomes4: dict[int, ProbeResult] = {
    101: _make_valid_probe(101),
    **{
      s: ProbeResult(
        stream_id=s,
        url=f"http://up.example/live/u/p/{s}.ts",
        ok=False,
        http_status=503,
        error="HTTP 503",
      )
      for s in (102, 103, 104, 105)
    },
  }
  val4 = _ScriptedValidator(
    cfg,
    None,
    outcomes4,
    on_probe=_on_probe_burst,
    tuner_usage=tracker4,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc4, lus4, cfg, validator=val4)
  assert val4.aborted_by_tuner_busy is True
  assert val4.probed_order == [101, 102, 103, 104]
  for burst_sid in (102, 103, 104):
    assert burst_sid not in val4._probe_cache
  assert doc4.channels["101"].preferred_source == "validated"
  assert doc4.channels["105"].candidates[0].validation_status == "unvalidated"

  # Case 5: Single HTTP 403 triggers immediate remote preemption check.
  sim5 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, now=450.0
  )
  tracker5 = TunerUsageTracker(
    tmp_path / "t5.json",
    upstream_fetcher=sim5.fetcher,
    clock=lambda: sim5.now,
  )
  doc5, lus5 = _make_mapping_doc_and_lineups(
    [(101, "C1", 101), (102, "C2", 102), (103, "C3", 103)]
  )

  def _on_probe_403(sid: int) -> None:
    if sid == 102:
      sim5.open_stream("direct-viewer")

  outcomes5 = {
    101: _make_valid_probe(101),
    102: ProbeResult(
      stream_id=102,
      url="http://up.example/live/u/p/102.ts",
      ok=False,
      http_status=403,
      error="HTTP 403 Forbidden",
    ),
    103: _make_valid_probe(103),
  }
  val5 = _ScriptedValidator(
    cfg,
    None,
    outcomes5,
    on_probe=_on_probe_403,
    tuner_usage=tracker5,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc5, lus5, cfg, validator=val5)
  assert val5.aborted_by_tuner_busy is True
  assert val5.probed_order == [101, 102]
  assert 102 not in val5._probe_cache
  assert doc5.channels["101"].preferred_source == "validated"
  assert doc5.channels["102"].candidates[0].validation_status == "unvalidated"
  assert doc5.channels["103"].candidates[0].validation_status == "unvalidated"


@pytest.mark.asyncio
async def test_validator_n2_concurrency_clamping_and_midrun_scale_down(
  tmp_path: Path,
) -> None:
  """Verify N=2 clamps concurrency, scales 2->1 on viewer join, & finishes."""
  cfg_path = _setup_pipeline_workspace(
    tmp_path,
    "http://up.example:8080",
    stations=[(101, "C1", 101, "C1"), (102, "C2", 102, "C2")],
    concurrency=2,
  )
  cfg = load_config(cfg_path)
  acct = cfg.accounts[0]

  async def _no_sleep(_sec: float) -> None:
    await asyncio.sleep(0)

  # Part A: Local viewer joins -> N=2 scales 2->1 and finishes all channels.
  sim = SimulatedUpstreamProvider(
    max_connections=2, onset_lag_sec=0.0, now=500.0
  )
  tracker = TunerUsageTracker(
    tmp_path / "n2.json",
    upstream_fetcher=sim.fetcher,
    clock=lambda: sim.now,
  )
  peer = TunerUsageTracker(
    tmp_path / "n2.json",
    instance_id="peer-serve",
    clock=lambda: sim.now,
  )
  await tracker.get_usage(cfg.xtream.server_url, acct)

  doc, lus = _make_mapping_doc_and_lineups(
    [(i, f"C{i}", i) for i in (101, 102, 103, 104)]
  )
  max_in_flight = 0
  cur_in_flight = 0
  after_viewer_max = 0
  viewer_joined = False
  two_active = asyncio.Event()

  class _ConcurrencyTrackerValidator(_ScriptedValidator):
    async def _execute_two_stage_probe(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      nonlocal cur_in_flight, max_in_flight, after_viewer_max, viewer_joined
      cur_in_flight += 1
      max_in_flight = max(max_in_flight, cur_in_flight)
      if viewer_joined:
        after_viewer_max = max(after_viewer_max, cur_in_flight)
      if cur_in_flight >= 2:
        two_active.set()
      try:
        if not viewer_joined and stream.stream_id in (101, 102):
          await asyncio.wait_for(two_active.wait(), timeout=2.0)
        res = await super()._execute_two_stage_probe(
          stream, client, allow_audio_only=allow_audio_only
        )
        if not viewer_joined:
          viewer_joined = True
          peer.record_xtream_redirect(
            cfg.xtream.server_url,
            acct,
            client_key=client_key_for("10.0.0.5", "TiviMate"),
          )
        return res
      finally:
        cur_in_flight -= 1

  val = _ConcurrencyTrackerValidator(
    cfg,
    None,
    {s: _make_valid_probe(s) for s in (101, 102, 103, 104)},
    tuner_usage=tracker,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=2,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc, lus, cfg, validator=val)
  assert val.aborted_by_tuner_busy is False
  assert max_in_flight == 2
  assert sorted(val.probed_order) == [101, 102, 103, 104]
  assert after_viewer_max == 1

  # Part B: Remote viewer takes 1 slot via Stage 1->2 -> scales 2->1 & retries.
  sim_r = SimulatedUpstreamProvider(
    max_connections=2, onset_lag_sec=0.0, now=600.0
  )
  tracker_r = TunerUsageTracker(
    tmp_path / "n2r.json",
    upstream_fetcher=sim_r.fetcher,
    clock=lambda: sim_r.now,
  )
  await tracker_r.get_usage(cfg.xtream.server_url, acct)
  doc_r, lus_r = _make_mapping_doc_and_lineups(
    [(101, "C1", 101), (102, "C2", 102)]
  )
  attempts_102 = 0

  class _RetryScaleValidator(StreamValidator):
    async def _execute_two_stage_probe(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      nonlocal attempts_102
      _ = (client, allow_audio_only)
      if stream.stream_id == 102:
        attempts_102 += 1
        if attempts_102 == 1:
          sim_r.open_stream("remote-1")
          return ProbeResult(
            stream_id=102,
            url="http://up.example/live/u/p/102.ts",
            ok=False,
            http_status=200,
            ffprobe_checked=True,
            error="ffprobe failed: End of file",
          )
      return _make_valid_probe(stream.stream_id)

  val_r = _RetryScaleValidator(
    cfg,
    None,
    tuner_usage=tracker_r,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=2,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc_r, lus_r, cfg, validator=val_r)
  assert val_r.aborted_by_tuner_busy is False
  assert attempts_102 == 2
  assert doc_r.channels["101"].preferred_source == "validated"
  assert doc_r.channels["102"].preferred_source == "validated"
  assert val_r._max_active_probes == 1


@pytest.mark.asyncio
async def test_unified_serve_records_redirect_and_web_relay_and_blocks_runner(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  """Verify UnifiedServeServer updates tuner_usage.json for HTTP & CLI peers."""
  monkeypatch.setattr(validator_mod, "DEFAULT_USE_FFPROBE", False)
  monkeypatch.setattr(validator_mod, "DEFAULT_INTER_PROBE_DELAY_SEC", 0.01)
  monkeypatch.setattr(validator_mod, "DEFAULT_MIN_BYTES_TO_READ", 4096)
  upstream = FakeXtreamServer(
    username="up_user",
    password="up_pass",
    max_connections=1,
    streams=[
      FakeStreamDef(
        stream_id=501, name="CA: YTV", category_id="1", epg_channel_id="YTV.ca"
      )
    ],
  )
  await upstream.start()
  srv: UnifiedServeServer | None = None
  try:
    xt_dir = tmp_path / "output" / "xtream"
    write_minimal_xtream_export(
      xt_dir,
      streams=[
        {
          "num": 1001,
          "name": "YTV",
          "stream_id": 1001,
          "epg_channel_id": "YTV.ca",
          "category_id": "1",
          "category_ids": [1],
          "guide": {
            "channel_id": "news-hd",
            "channel_number": "1001",
            "upstream_stream_id": 501,
            "is_duplicate": False,
            "canonical_chno": 1001,
          },
        }
      ],
    )
    cfg_path = _setup_pipeline_workspace(
      tmp_path,
      upstream.base_url,
      stations=[(10552, "YTV", 1001, "YTV.ca")],
      concurrency=1,
    )
    cfg = load_config(cfg_path)
    srv = UnifiedServeServer.from_config(cfg)
    await srv.start()
    base = f"http://127.0.0.1:{srv.bound_port}"

    async with TestHttpClient(
      base_url=base, timeout=5.0, follow_redirects=False
    ) as client:
      login_r = await client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": TEST_WEB_PASSWORD},
      )
      assert login_r.status_code == 200

      # Initial /api/account sees 0/1 upstream.
      acc0 = (await client.get("/api/account")).json()["upstream_subscription"]
      assert acc0["active_connections"] == 0

      # HEAD /live/... must NOT record an xtream_redirect claim.
      head_r = await client.request("HEAD", "/live/alicex01/alicep01/1001.ts")
      assert head_r.status_code == 302
      acc_after_head = (await client.get("/api/account")).json()[
        "upstream_subscription"
      ]
      assert acc_after_head["active_connections"] == 0

      # GET /live/... records xtream_redirect BEFORE 302 -> immediately 1/1!
      get_r = await client.get(
        "/live/alicex01/alicep01/1001.ts",
        headers={"User-Agent": "TiviMate/4.7"},
      )
      assert get_r.status_code == 302
      acc_after_get = (await client.get("/api/account")).json()[
        "upstream_subscription"
      ]
      assert acc_after_get["active_connections"] == 1

      # Separate PipelineRunner sees shared state & defers (0 probes).
      await PipelineRunner(cfg).run(
        PipelineRunOptions(phases=["lineup", "catalog", "match"])
      )
      before_streams = len(upstream.stream_requests)
      res_defer = await PipelineRunner(cfg).run(
        PipelineRunOptions(phases=["validate"])
      )
      assert res_defer.validation_skipped_reason is not None
      assert (
        "Upstream tuner busy (1/1 active)"
        in res_defer.validation_skipped_reason
      )
      assert len(upstream.stream_requests) == before_streams

      # Release redirect state, then test in-flight Web Guide `web_relay`.
      assert srv._tuner_usage is not None
      assert srv.web_app is not None
      cfg.tuner_usage_path().unlink()
      srv._tuner_usage.invalidate_upstream()
      assert (await client.get("/api/account")).json()["upstream_subscription"][
        "active_connections"
      ] == 0

      # Hold open a live `/api/stream/news-hd.ts` stream while checking API
      # and peer `PipelineRunner` blocking.
      jar = aiohttp.CookieJar(unsafe=True)
      async with aiohttp.ClientSession(cookie_jar=jar) as web_sess:
        async with web_sess.post(
          f"{base}/api/auth/login",
          json={"email": "alice@example.com", "password": TEST_WEB_PASSWORD},
        ) as lresp:
          assert lresp.status == 200
        async with web_sess.get(
          f"{base}/api/stream/news-hd.ts?client=web-tab"
        ) as stream_resp:
          assert stream_resp.status == 200
          first_chunk = await stream_resp.content.readexactly(188)
          assert first_chunk[0] == 0x47
          # Mid-stream: `/api/account` sees 1/1 immediately via `web_relay`!
          async with web_sess.get(f"{base}/api/account") as acct_live_r:
            acct_live = await acct_live_r.json()
            assert acct_live["upstream_subscription"]["active_connections"] == 1
          # Mid-stream: separate `PipelineRunner` defers with 0 stream probes!
          before_web_block = len(upstream.stream_requests)
          res_web_block = await PipelineRunner(cfg).run(
            PipelineRunOptions(phases=["validate"])
          )
          assert res_web_block.validation_skipped_reason is not None
          assert "1/1 active" in res_web_block.validation_skipped_reason
          assert len(upstream.stream_requests) == before_web_block

      # Wait for stream teardown cleanup to release `web_relay` in shared state.
      for _ in range(30):
        if (
          srv._tuner_usage.get_local_usage(
            cfg.xtream.server_url, cfg.accounts[0]
          ).bellhop_active
          == 0
        ):
          break
        await asyncio.sleep(0.02)
      assert (
        srv._tuner_usage.get_local_usage(
          cfg.xtream.server_url, cfg.accounts[0]
        ).bellhop_active
        == 0
      )

      # HLS index acquires `web_relay` lease; `/api/tuner/release` clears it.
      hls_r = await client.get(
        "/api/hls/news-hd/index.m3u8?client=web-hls&t=tok1"
      )
      assert hls_r.status_code == 200
      assert (
        srv._tuner_usage.get_local_usage(
          cfg.xtream.server_url, cfg.accounts[0]
        ).bellhop_active
        == 1
      )
      rel_r = await client.post("/api/tuner/release?client=web-hls")
      assert rel_r.status_code == 200
      assert (
        srv._tuner_usage.get_local_usage(
          cfg.xtream.server_url, cfg.accounts[0]
        ).bellhop_active
        == 0
      )
  finally:
    if srv is not None:
      await srv.stop()
    await upstream.stop()


@pytest.mark.asyncio
async def test_auto_reconcile_coalesces_and_cancels_on_close(
  tmp_path: Path,
) -> None:
  """Verify auto_reconcile coalesces redirect surfs and cancels on close()."""
  state_path = tmp_path / "cache" / "tuner_usage.json"
  sim = SimulatedUpstreamProvider(
    max_connections=2, onset_lag_sec=8.0, teardown_lag_sec=12.0, now=100.0
  )
  acct = make_test_account(upstream_username="u_auto", upstream_password="p")
  url = "http://up.example:8080"

  sleep_gate: list[asyncio.Event] = []
  sleep_delays: list[float] = []

  async def _gated_sleep(sec: float) -> None:
    sleep_delays.append(sec)
    ev = asyncio.Event()
    sleep_gate.append(ev)
    await ev.wait()

  tracker = TunerUsageTracker(
    state_path,
    upstream_fetcher=sim.fetcher,
    onset_settle_sec=12.0,
    teardown_settle_sec=15.0,
    redirect_ttl_sec=20.0,
    auto_reconcile=True,
    sleep_fn=_gated_sleep,
    clock=lambda: sim.now,
  )
  try:
    await tracker.get_usage(url, acct)
    assert sim.fetch_count == 1

    # Rapid surfs from same client wake and coalesce onto latest deadline.
    ck = client_key_for("10.0.0.4", "TiviMate")
    c1 = sim.open_stream("surf-1")
    tracker.record_xtream_redirect(url, acct, client_key=ck)
    for _ in range(20):
      if len(sleep_gate) >= 1:
        break
      await asyncio.sleep(0)
    assert len(sleep_gate) == 1

    sim.advance(2.0)
    sim.stop_stream(c1)
    c2 = sim.open_stream("surf-2")
    tracker.record_xtream_redirect(url, acct, client_key=ck)
    for _ in range(20):
      if len(sleep_gate) >= 2:
        break
      await asyncio.sleep(0)
    assert len(sleep_gate) == 2

    # Advance past onset_settle_sec and release only the second reconcile sleep.
    sim.advance(13.0)
    sleep_gate[-1].set()
    for _ in range(20):
      if sim.fetch_count >= 2 and not tracker._reconcile_tasks:
        break
      await asyncio.sleep(0)

    assert sim.fetch_count == 2
    snap = tracker.get_local_usage(url, acct)
    assert (snap.redirect_pending, snap.external_active, snap.free_slots) == (
      0,
      1,
      1,
    )

    # Start another redirect task, then close() before it wakes up.
    sim.stop_stream(c2)
    sim.advance(16.0)
    await tracker.get_usage(url, acct, force_refresh=True)
    fetches_before_close = sim.fetch_count

    tracker.record_xtream_redirect(url, acct, client_key=ck)
    await asyncio.sleep(0)
    assert len(tracker._reconcile_tasks) == 1

    await tracker.close()
    assert not tracker._reconcile_tasks
    assert sim.fetch_count == fetches_before_close
  finally:
    await tracker.close()


@pytest.mark.asyncio
async def test_renew_close_redirect_cap_hmac_and_security_guards(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  """Verify HMAC salts, redirect eviction cap, renew/close, & file guards."""
  # 1. Keyed HMAC salt determinism, isolation, and empty inputs.
  salt_a = b"a" * 32
  salt_b = b"b" * 32
  assert client_key_for("", "", salt=salt_a) == client_key_for(
    "", "", salt=salt_a
  )
  k_nosalt = client_key_for("10.0.0.1", "VLC")
  k1 = client_key_for("10.0.0.1", "VLC", salt=salt_a)
  k2 = client_key_for("10.0.0.1", "VLC", salt=salt_a)
  k3 = client_key_for("10.0.0.1", "VLC", salt=salt_b)
  assert k1 and k1 == k2 and k1 != k3 and k1 != k_nosalt

  # 2. `renew_web_relay` extends active lease & rejects mismatch/missing;
  #    `close()` releases only this instance's active claims.
  state_path = tmp_path / "sec_tuner.json"
  clock = [100.0]
  t1 = TunerUsageTracker(
    state_path, instance_id="inst-1", clock=lambda: clock[0]
  )
  t2 = TunerUsageTracker(
    state_path, instance_id="inst-2", clock=lambda: clock[0]
  )
  acct = make_test_account(
    account_id="alice", upstream_username="up_a", upstream_password="pw"
  )
  acct_b = make_test_account(
    account_id="bob", upstream_username="up_b", upstream_password="pw"
  )
  url = "http://up.example:8080"

  assert t1.renew_web_relay("", acct, session_token="s1") is False
  assert t1.renew_web_relay(url, acct, session_token="s1") is False
  t1.record_web_relay(url, acct, session_token="s1", ttl_sec=10.0)
  assert t1.renew_web_relay(url, acct, session_token="wrong") is False
  assert t1.renew_web_relay(url, acct, session_token="s1", ttl_sec=40.0) is True
  clock[0] = 120.0
  assert t1.get_local_usage(url, acct).bellhop_active == 1

  # Record >= MAX_REDIRECT_CLAIMS_PER_KEY + 4 redirects -> capped cleanly.
  for idx in range(MAX_REDIRECT_CLAIMS_PER_KEY + 4):
    clock[0] = 120.0 + idx * 0.01
    t2.record_xtream_redirect(
      url, acct_b, client_key=client_key_for(f"10.0.0.{idx}", "Player")
    )
  assert (
    t2.get_local_usage(url, acct_b).redirect_pending
    == MAX_REDIRECT_CLAIMS_PER_KEY
  )

  # t2 also holds a web_relay; closing t1 leaves t2's web_relay intact.
  t2.record_web_relay(url, acct_b, session_token="s2", ttl_sec=30.0)
  await t1.close()
  assert t2.get_local_usage(url, acct).bellhop_active == 0
  assert t2.get_local_usage(url, acct_b).bellhop_active == 1
  await t2.close()

  # 3. Security guards on state & lock paths and AppConfig.tuner_usage_path().
  # Corrupt / non-mapping / oversized state files recover safely.
  corrupt_path = tmp_path / "corrupt.json"
  corrupt_path.write_text("{bad json", encoding="utf-8")
  store_corrupt = SharedTunerStore(corrupt_path)
  assert store_corrupt.read_entry("k", now=1.0).upstream is None

  corrupt_path.write_text("[1, 2, 3]", encoding="utf-8")
  assert store_corrupt.read_entry("k", now=2.0).upstream is None

  oversize_path = tmp_path / "oversize.json"
  oversize_path.write_bytes(b"{}" + b" " * (MAX_STATE_FILE_BYTES + 16))
  assert (
    SharedTunerStore(oversize_path).read_entry("k", now=1.0).upstream is None
  )

  # Symlink state file & FIFO non-regular file raise OSError.
  real_target = tmp_path / "real.json"
  real_target.write_text("{}", encoding="utf-8")
  sym_state = tmp_path / "sym_state.json"
  sym_state.symlink_to(real_target)
  with pytest.raises(OSError):
    SharedTunerStore(sym_state).read_entry("k", now=1.0)

  fifo_state = tmp_path / "fifo_state.json"
  os.mkfifo(fifo_state)
  with pytest.raises(OSError):
    SharedTunerStore(fifo_state).read_entry("k", now=1.0)

  # Lock symlink rejection.
  sym_lock_state = tmp_path / "sym_lock_target.json"
  sym_lock = sym_lock_state.with_name("sym_lock_target.json.lock")
  sym_lock.symlink_to(real_target)
  with pytest.raises(OSError):
    TunerUsageTracker(sym_lock_state).record_web_relay(
      url, acct, session_token="x"
    )

  # AppConfig.tuner_usage_path() rejects directory or symlink overrides.
  creds_path = tmp_path / "creds_guard.yaml"
  creds_path.write_text(
    json.dumps(
      {
        "accounts": {
          "alice": {
            "email": "a@example.com",
            "web_password_hash": TEST_PASSWORD_HASH,
            "upstream_username": "up_a",
            "upstream_password": "pw",
          }
        }
      }
    ),
    encoding="utf-8",
  )
  cfg_path = tmp_path / "cfg_guard.yaml"
  cfg_path.write_text(
    json.dumps({"credentials_file": str(creds_path)}), encoding="utf-8"
  )
  cfg = load_config(cfg_path)

  dir_override = tmp_path / "state_as_dir"
  dir_override.mkdir()
  monkeypatch.setenv(BELLHOP_TUNER_STATE_ENV, str(dir_override))
  with pytest.raises(ValueError):
    cfg.tuner_usage_path()

  monkeypatch.setenv(BELLHOP_TUNER_STATE_ENV, str(sym_state))
  with pytest.raises(ValueError):
    cfg.tuner_usage_path()

  monkeypatch.delenv(BELLHOP_TUNER_STATE_ENV, raising=False)


@pytest.mark.asyncio
async def test_reconcile_edge_cases_inflight_cancel_and_dual_timers(
  tmp_path: Path,
) -> None:
  """Verify cold-start, delta<0, trim, stale obs, CancelledError, & timers."""
  state_path = tmp_path / "edge_tuner.json"
  sim = SimulatedUpstreamProvider(
    max_connections=2, onset_lag_sec=5.0, teardown_lag_sec=10.0, now=100.0
  )
  acct = make_test_account(
    account_id="alice", upstream_username="up_a", upstream_password="pw"
  )
  url = "http://up.example:8080"
  tkey = tuner_key_for(url, "up_a")

  # Part 1: Store reconciliation edge cases.
  tracker = TunerUsageTracker(
    state_path, upstream_fetcher=sim.fetcher, clock=lambda: sim.now
  )
  # Cold-start: pre-existing active_connections=1 must NOT fake-credit.
  c_ext = sim.open_stream("ext-existing")
  sim.advance(6.0)
  tracker.record_web_relay(url, acct, session_token="w-cold")
  snap_cold = await tracker.get_usage(url, acct)
  assert snap_cold.bellhop_settled == 0
  assert snap_cold.bellhop_pending == 1

  # invalidate_upstream -> next fetch acts like cold-start (no fake delta).
  tracker.invalidate_upstream()
  snap_inv = await tracker.get_usage(url, acct)
  assert snap_inv.bellhop_settled == 0

  # Validator-last delta priority, trimming, new_u == 0 clamp, & stale obs.
  store = tracker._store
  sim.stop_stream(c_ext)
  sim.advance(20.0)
  tracker.release_web_relay(url, acct, session_token="w-cold")
  store.apply_upstream_result(
    tkey,
    UpstreamTunerInfo(
      active_connections=0, max_connections=2, fetched_at=sim.now
    ),
    now=sim.now,
    observed_at=sim.now,
  )
  # Record web_relay (1 slot) and validator (2 slots) before +2 jump:
  # validator loses tie vs web_relay, so web settles first & val takes 1.
  tracker.record_web_relay(url, acct, session_token="w-tie")
  sim.advance(0.1)
  tracker.acquire_validator_claim(url, acct, slots=2)
  sim.advance(0.1)
  entry_p = store.apply_upstream_result(
    tkey,
    UpstreamTunerInfo(
      active_connections=2, max_connections=2, fetched_at=sim.now
    ),
    now=sim.now,
    observed_at=sim.now,
  )
  assert entry_p.claims[tracker.web_claim_id_for(acct)].settled_slots == 1
  assert entry_p.claims[tracker.validator_claim_id_for(acct)].settled_slots == 1

  # Stale out-of-order observed_at is ignored cleanly.
  entry_stale = store.apply_upstream_result(
    tkey,
    UpstreamTunerInfo(active_connections=0, max_connections=2, fetched_at=10.0),
    now=sim.now,
    observed_at=10.0,
  )
  assert entry_stale.upstream is not None
  assert entry_stale.upstream.active_connections == 2

  # Release web_relay -> pending_teardown_slots=1 -> negative delta consumes it.
  tracker.release_web_relay(url, acct, session_token="w-tie")
  entry_neg = store.apply_upstream_result(
    tkey,
    UpstreamTunerInfo(
      active_connections=1, max_connections=2, fetched_at=sim.now
    ),
    now=sim.now,
    observed_at=sim.now,
  )
  assert entry_neg.pending_teardown_slots == 0

  # new_u == 0 clamps settled validator claim back to 0.
  entry_zero = store.apply_upstream_result(
    tkey,
    UpstreamTunerInfo(
      active_connections=0, max_connections=2, fetched_at=sim.now
    ),
    now=sim.now,
    observed_at=sim.now,
  )
  assert (
    entry_zero.claims[tracker.validator_claim_id_for(acct)].settled_slots == 0
  )
  await tracker.close()

  # Part 2: Single-flight _inflight CancelledError isolation across callers.
  fetch_started = asyncio.Event()
  allow_finish = asyncio.Event()
  fetch_calls = 0

  async def _blocking_fetcher(
    _u: str, _a: UserAccount
  ) -> UpstreamTunerInfo | None:
    nonlocal fetch_calls
    fetch_calls += 1
    fetch_started.set()
    await allow_finish.wait()
    return UpstreamTunerInfo(
      active_connections=1, max_connections=2, fetched_at=200.0
    )

  tracker_iso = TunerUsageTracker(
    tmp_path / "iso.json",
    upstream_fetcher=_blocking_fetcher,
    clock=lambda: 200.0,
  )
  try:
    t_a = asyncio.create_task(tracker_iso.get_usage(url, acct))
    t_b = asyncio.create_task(tracker_iso.get_usage(url, acct))
    await asyncio.wait_for(fetch_started.wait(), timeout=2.0)
    t_a.cancel()
    with pytest.raises(asyncio.CancelledError):
      await t_a
    allow_finish.set()
    res_b = await asyncio.wait_for(t_b, timeout=2.0)
    assert res_b.upstream is not None
    assert res_b.upstream.active_connections == 1
    assert fetch_calls == 1
  finally:
    await tracker_iso.close()

  # Part 3: Dual "onset" + "teardown" reconcile deadlines both fire in order.
  sim_dual = SimulatedUpstreamProvider(
    max_connections=2, onset_lag_sec=0.0, teardown_lag_sec=0.0, now=500.0
  )
  gates: list[asyncio.Event] = []
  delays: list[float] = []

  async def _dual_sleep(sec: float) -> None:
    delays.append(sec)
    ev = asyncio.Event()
    gates.append(ev)
    await ev.wait()

  tracker_dual = TunerUsageTracker(
    tmp_path / "dual.json",
    upstream_fetcher=sim_dual.fetcher,
    onset_settle_sec=4.0,
    teardown_settle_sec=10.0,
    teardown_poll_delays_sec=(10.0,),
    auto_reconcile=True,
    sleep_fn=_dual_sleep,
    clock=lambda: sim_dual.now,
  )
  try:
    await tracker_dual.get_usage(url, acct)
    c_wd = sim_dual.open_stream("web-dual")
    tracker_dual.record_web_relay(url, acct, session_token="wd")
    sim_dual.advance(5.0)
    await tracker_dual.get_usage(url, acct, force_refresh=True)
    assert sim_dual.fetch_count == 2

    tracker_dual.release_web_relay(url, acct, session_token="wd")
    sim_dual.stop_stream(c_wd)
    for _ in range(20):
      if len(gates) >= 1:
        break
      await asyncio.sleep(0)
    assert len(gates) == 1
    assert delays[0] >= 10.0  # Teardown deadline queued first.

    sim_dual.open_stream("redir-dual")
    tracker_dual.record_xtream_redirect(
      url, acct, client_key=client_key_for("10.0.0.9", "Kodi")
    )
    for _ in range(20):
      if len(gates) >= 2:
        break
      await asyncio.sleep(0)
    assert len(gates) == 2
    assert delays[-1] < 9.0  # Earliest due is now onset (~4s).

    sim_dual.advance(5.0)
    gates[-1].set()
    for _ in range(20):
      if sim_dual.fetch_count >= 3 and len(gates) >= 3:
        break
      await asyncio.sleep(0)
    assert sim_dual.fetch_count == 3
    assert len(gates) >= 3

    sim_dual.advance(6.0)
    gates[-1].set()
    for _ in range(20):
      if sim_dual.fetch_count >= 4 and not tracker_dual._reconcile_tasks:
        break
      await asyncio.sleep(0)
    assert sim_dual.fetch_count == 4
    assert not tracker_dual._reconcile_tasks
  finally:
    await tracker_dual.close()


@pytest.mark.asyncio
async def test_validator_rollback_retry_probes_cleanup_and_probe_redaction(
  tmp_path: Path,
) -> None:
  """Verify Stage-1 rollback/retry, clamp, 3-fail onset, & label redaction."""
  # 1. Stage-1 rollback + single scaled_down retry + monotonic-down clamp.
  cfg_path = _setup_pipeline_workspace(
    tmp_path,
    "http://up.example:8080",
    stations=[(101, "C1", 101, "C1"), (102, "C2", 102, "C2")],
    concurrency=2,
  )
  cfg = load_config(cfg_path)
  acct = cfg.accounts[0]

  async def _no_sleep(_sec: float) -> None:
    await asyncio.sleep(0)

  sim = SimulatedUpstreamProvider(
    max_connections=2, onset_lag_sec=0.0, now=100.0
  )
  tracker = TunerUsageTracker(
    tmp_path / "retry.json",
    upstream_fetcher=sim.fetcher,
    clock=lambda: sim.now,
  )
  await tracker.get_usage(cfg.xtream.server_url, acct)

  doc, lus = _make_mapping_doc_and_lineups([(101, "C1", 101), (102, "C2", 102)])
  call_counts: dict[int, int] = {101: 0, 102: 0}
  ext_conn: int | None = None

  class _ScaleDownRetryValidator(_ScriptedValidator):
    async def _execute_two_stage_probe(
      self,
      stream: XtreamStream,
      client: aiohttp.ClientSession,
      *,
      allow_audio_only: bool = False,
    ) -> ProbeResult:
      nonlocal ext_conn
      sid = stream.stream_id
      call_counts[sid] += 1
      self.probed_order.append(sid)
      # Ch 101 simulates HTTP 403 preemption on probe #1 while ext holds 1/2
      # slots (triggers scale-down 2 -> 1 + Stage-1 rollback + retry pass).
      if sid == 101 and call_counts[101] == 1:
        ext_conn = sim.open_stream("remote-viewer")
        return ProbeResult(
          stream_id=101,
          url="http://up.example/live/u/p/101.ts",
          ok=False,
          http_status=403,
          error="HTTP 403",
        )
      # Release external viewer when 102 runs: monotonic-down clamp stays at 1!
      if sid == 102 and ext_conn is not None:
        sim.stop_stream(ext_conn)
        ext_conn = None
      return _make_valid_probe(sid)

  val = _ScaleDownRetryValidator(
    cfg,
    None,
    {},
    tuner_usage=tracker,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=2,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc, lus, cfg, validator=val)
  assert val.aborted_by_tuner_busy is False
  assert call_counts[101] >= 2
  assert doc.channels["101"].preferred_source == "validated"
  assert doc.channels["102"].preferred_source == "validated"
  assert val._max_active_probes == 1

  # Initial redirect key disappearance bumps `_baseline_external`.
  val_redir = _ScriptedValidator(
    cfg,
    None,
    {},
    tuner_usage=tracker,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=2,
    initial_redirect_keys={("redir:old", 50.0)},
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  val_redir._update_seen_redirects((), max_connections=2)
  assert val_redir._baseline_external == 1

  # 2. Initial 3 consecutive Stage-1 failures trigger onset preemption check.
  sim3 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, now=200.0
  )
  tracker3 = TunerUsageTracker(
    tmp_path / "init3.json",
    upstream_fetcher=sim3.fetcher,
    clock=lambda: sim3.now,
  )
  await tracker3.get_usage(cfg.xtream.server_url, acct)
  doc3, lus3 = _make_mapping_doc_and_lineups(
    [(101, "C1", 101), (102, "C2", 102), (103, "C3", 103)]
  )

  def _on_init_fail(sid: int) -> None:
    if sid == 103:
      sim3.open_stream("direct-before-3")

  def _fail_probe(sid: int) -> ProbeResult:
    return ProbeResult(
      stream_id=sid,
      url=f"http://up.example/live/u/p/{sid}.ts",
      ok=False,
      error="Stream read timed out",
    )

  val3_s = _ScriptedValidator(
    cfg,
    None,
    {s: _fail_probe(s) for s in (101, 102, 103)},
    on_probe=_on_init_fail,
    tuner_usage=tracker3,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc3, lus3, cfg, validator=val3_s)
  assert val3_s.aborted_by_tuner_busy is True
  assert val3_s.probed_order == [101, 102, 103]
  assert {101, 102, 103} <= val3_s.rolled_back_sids

  # 3. Teardown slot reservation in `free_slots_for_validator`.
  sim_td = SimulatedUpstreamProvider(
    max_connections=2, onset_lag_sec=0.0, teardown_lag_sec=10.0, now=300.0
  )
  t_td = TunerUsageTracker(
    tmp_path / "td_res.json",
    upstream_fetcher=sim_td.fetcher,
    clock=lambda: sim_td.now,
  )
  await t_td.get_usage(cfg.xtream.server_url, acct)
  c_td = sim_td.open_stream("td-web")
  t_td.record_web_relay(cfg.xtream.server_url, acct, session_token="w-td")
  sim_td.advance(1.0)
  await t_td.get_usage(cfg.xtream.server_url, acct, force_refresh=True)
  t_td.release_web_relay(cfg.xtream.server_url, acct, session_token="w-td")
  sim_td.stop_stream(c_td)
  snap_td = t_td.get_local_usage(cfg.xtream.server_url, acct)
  assert snap_td.pending_teardown_slots == 1
  assert snap_td.free_slots_for_validator(baseline_external=0) == 1

  # 4. `_format_probe_failure` never leaks hostnames, usernames, or IPs.
  secret_err = "HTTP error connecting to http://up_secret_user:super_pw@10.20.30.40:8080/live/1.ts"
  assert (
    _format_probe_failure(
      ProbeResult(stream_id=1, url="", ok=False, error=secret_err)
    )
    == "Upstream connection failed"
  )
  assert (
    _format_probe_failure(
      ProbeResult(
        stream_id=1, url="", ok=False, black_screen=True, error=secret_err
      )
    )
    == "Black screen detected"
  )
  assert (
    _format_probe_failure(
      ProbeResult(
        stream_id=1,
        url="",
        ok=False,
        audio_language_mismatch=True,
        error=secret_err,
      )
    )
    == "Audio language mismatch"
  )
  assert (
    _format_probe_failure(
      ProbeResult(
        stream_id=1, url="", ok=False, http_status=503, error=secret_err
      )
    )
    == "HTTP 503"
  )
  for err_text, expected in (
    ("Offline placeholder 10.0.0.1", "Offline placeholder stream"),
    (
      "Blocked upstream private 192.168.1.1",
      "Blocked by upstream network policy",
    ),
    ("Stream read timed out at 10.0.0.1", "Stream read timed out"),
    ("Invalid HLS manifest from secret.host", "Invalid HLS manifest"),
    ("No decodable video stream at host", "No decodable video stream"),
    (
      "Empty stream response (0 bytes) from host",
      "Empty stream response (0 bytes)",
    ),
    ("Insufficient stream bytes read", "Insufficient stream data"),
    ("Non-media payload returned", "Non-media response returned"),
    ("No valid MPEG-TS sync byte", "Invalid MPEG-TS stream"),
    ("ffprobe exited 1 on secret.host", "Media decode check failed"),
    ("Unknown random failure secret.host", "Stream probe failed"),
  ):
    label = _format_probe_failure(
      ProbeResult(stream_id=1, url="", ok=False, error=err_text)
    )
    assert label == expected
    assert "secret.host" not in label
    assert "192.168" not in label
    assert "10.0.0.1" not in label

  # 5. Runner purges rolled_back_sids not re-validated from stream_probes.json.
  runner_state: dict[str, Any] = {"active_cons": "0"}

  async def handle_api_purge(request: web.Request) -> web.Response:
    action = request.query.get("action", "")
    if not action:
      return web.json_response(
        {
          "user_info": {
            "username": "up_user",
            "status": "Active",
            "auth": 1,
            "active_cons": runner_state["active_cons"],
            "max_connections": "1",
          },
          "server_info": {"server_protocol": "http"},
        }
      )
    if action == "get_live_categories":
      return web.json_response([{"category_id": "1", "category_name": "CA"}])
    return web.json_response(
      [
        {
          "stream_id": 501,
          "name": "CA: YTV",
          "category_id": "1",
          "epg_channel_id": "YTV.ca",
        }
      ]
    )

  async def handle_stream_preempt(request: web.Request) -> web.Response:
    _ = request
    runner_state["active_cons"] = "1"
    return web.Response(status=403, text="Preempted")

  app_p = web.Application()
  app_p.router.add_get("/player_api.php", handle_api_purge)
  app_p.router.add_get("/live/{u}/{p}/{sid}", handle_stream_preempt)
  runner_p = web.AppRunner(app_p)
  await runner_p.setup()
  site_p = web.TCPSite(runner_p, "127.0.0.1", 0)
  await site_p.start()
  try:
    p_dir = tmp_path / "purge_ws"
    p_port = int(runner_p.addresses[0][1])
    p_cfg_path = _setup_pipeline_workspace(
      p_dir,
      f"http://127.0.0.1:{p_port}",
      stations=[(10552, "YTV", 552, "YTV.ca")],
    )
    p_cfg = load_config(p_cfg_path)
    await PipelineRunner(p_cfg).run(
      PipelineRunOptions(skip_phases=["validate"])
    )
    probes_file = p_cfg.stream_probes_path()
    save_stream_probe_cache({501: _make_valid_probe(501)}, probes_file)
    assert 501 in load_stream_probe_cache(probes_file)

    res_p = await PipelineRunner(p_cfg).run(
      PipelineRunOptions(phases=["validate"], reprobe_all=True)
    )
    assert res_p.validation_skipped_reason is not None
    preserved = load_stream_probe_cache(probes_file)
    assert 501 in preserved and preserved[501].ok is True

    probes_file.unlink(missing_ok=True)
    p_cfg.tuner_usage_path().unlink(missing_ok=True)
    runner_state["active_cons"] = "0"
    res_p2 = await PipelineRunner(p_cfg).run(
      PipelineRunOptions(phases=["validate"], reprobe_all=True)
    )
    assert res_p2.validation_skipped_reason is not None
    assert 501 not in load_stream_probe_cache(probes_file)
  finally:
    await runner_p.cleanup()


@pytest.mark.asyncio
async def test_tuner_store_empty_keys_invalid_claims_and_fetcher_exception(
  tmp_path: Path,
) -> None:
  """Verify empty-key guards, invalid claims, & fetcher error handling."""
  store = SharedTunerStore(tmp_path / "empty_and_invalid.json")
  assert store.read_entry("", now=1.0).upstream is None
  assert store.release_claim("", "c1", now=1.0) is False
  assert store.release_instance("", now=1.0) == 0
  assert (
    store.apply_upstream_result(
      "", UpstreamTunerInfo(active_connections=1, max_connections=1), now=1.0
    ).upstream
    is None
  )
  assert store.record_upstream_error("", now=1.0).last_error_at == 0.0
  default_up = UpstreamTunerInfo.from_dict({})
  assert default_up.max_connections == 1
  assert default_up.allowed_output_formats == ("ts", "m3u8")

  # Invalid claim kind & non-dict upstream payload are ignored cleanly.
  store.state_path.write_text(
    json.dumps(
      {
        "schema_version": 1,
        "tuners": {
          "tk1": {
            "upstream": "invalid",
            "claims": {
              "bad": {"claim_id": "bad", "kind": "unknown_kind"},
            },
          }
        },
      }
    ),
    encoding="utf-8",
  )
  loaded = store.read_entry("tk1", now=10.0)
  assert loaded.upstream is None
  assert loaded.claims == {}

  # Upstream fetcher raising exception records upstream error without crashing.
  async def _boom_fetcher(_u: str, _a: UserAccount) -> UpstreamTunerInfo | None:
    raise RuntimeError("boom")

  acct = make_test_account(
    account_id="alice", upstream_username="up_a", upstream_password="pw"
  )
  tracker = TunerUsageTracker(
    tmp_path / "boom.json",
    upstream_fetcher=_boom_fetcher,
    clock=lambda: 100.0,
  )
  try:
    assert (await tracker.get_usage("", acct)).to_subscription_dict() is None
    assert tracker.record_web_relay("", acct, session_token="x") == ""
    assert tracker.release_web_relay("", acct, session_token="x") is False

    snap = await tracker.get_usage("http://up.example:8080", acct)
    assert snap.upstream_error is True
    assert snap.to_subscription_dict() is None
  finally:
    await tracker.close()


async def _drive_gate_step(
  gates: list[tuple[float, asyncio.Event]],
  idx: int,
  sim: SimulatedUpstreamProvider,
) -> float:
  for _ in range(40):
    if len(gates) > idx:
      break
    await asyncio.sleep(0)
  assert len(gates) > idx
  delay, ev = gates[idx]
  sim.advance(delay)
  ev.set()
  return delay


async def _wait_reconcile_step_done(
  tracker: TunerUsageTracker,
  gates: list[tuple[float, asyncio.Event]],
  prev_len: int,
) -> None:
  for _ in range(40):
    if not tracker._reconcile_tasks or len(gates) > prev_len:
      break
    await asyncio.sleep(0)


@pytest.mark.asyncio
async def test_stepped_teardown_reconcile_fast_slow_persistence_and_cancel(
  tmp_path: Path,
) -> None:
  """Verify stepped teardown (5,10,15,25,40s), unsettled catch, & cancel."""
  url = "http://up.example:8080"
  acct = make_test_account(upstream_username="u_td", upstream_password="p_td")

  def _make_gates() -> tuple[list[tuple[float, asyncio.Event]], Any]:
    gates: list[tuple[float, asyncio.Event]] = []

    async def _sleep(sec: float) -> None:
      ev = asyncio.Event()
      gates.append((sec, ev))
      await ev.wait()

    return gates, _sleep

  # 1. Fast MPEG-TS 9s teardown: +5s sees 1 (releasing), +10s clears to 0.
  sim1 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, teardown_lag_sec=9.0, now=100.0
  )
  gates1, sleep1 = _make_gates()
  tr1 = TunerUsageTracker(
    tmp_path / "fast.json",
    upstream_fetcher=sim1.fetcher,
    auto_reconcile=True,
    sleep_fn=sleep1,
    clock=lambda: sim1.now,
  )
  try:
    await tr1.get_usage(url, acct)
    c1 = sim1.open_stream("w-fast")
    tr1.record_web_relay(url, acct, session_token="f1")
    sim1.advance(13.0)
    await tr1.get_usage(url, acct, force_refresh=True)
    sim1.stop_stream(c1)
    tr1.release_web_relay(url, acct, session_token="f1")

    assert tr1.get_local_usage(url, acct).is_releasing is True
    assert tr1.get_local_usage(url, acct).to_subscription_dict() == {
      "status": "Active",
      "exp_date": "1893456000",
      "is_trial": False,
      "active_connections": 1,
      "max_connections": 1,
      "releasing": True,
    }
    fetches_at_release = sim1.fetch_count
    d0 = await _drive_gate_step(gates1, 0, sim1)
    assert d0 == pytest.approx(5.05, abs=0.1)
    await _wait_reconcile_step_done(tr1, gates1, 1)
    assert sim1.fetch_count == fetches_at_release + 1
    assert tr1.get_local_usage(url, acct).is_releasing is True

    d1 = await _drive_gate_step(gates1, 1, sim1)
    assert d1 == pytest.approx(5.0, abs=0.2)
    await _wait_reconcile_step_done(tr1, gates1, 2)
    assert sim1.fetch_count == fetches_at_release + 2
    assert not tr1._reconcile_tasks
    snap1 = tr1.get_local_usage(url, acct)
    assert snap1.is_releasing is False
    assert snap1.effective_active == 0
  finally:
    await tr1.close()

  # 2. Slow HLS 32s teardown: steps 5, 10, 15, 25, then clears at +40s.
  sim2 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, teardown_lag_sec=32.0, now=1000.0
  )
  gates2, sleep2 = _make_gates()
  tr2 = TunerUsageTracker(
    tmp_path / "hls.json",
    upstream_fetcher=sim2.fetcher,
    auto_reconcile=True,
    sleep_fn=sleep2,
    clock=lambda: sim2.now,
  )
  try:
    await tr2.get_usage(url, acct)
    c2 = sim2.open_stream("w-hls")
    tr2.record_web_relay(url, acct, session_token="h1")
    sim2.advance(13.0)
    await tr2.get_usage(url, acct, force_refresh=True)
    sim2.stop_stream(c2)
    tr2.release_web_relay(url, acct, session_token="h1")
    f2_0 = sim2.fetch_count

    for step_idx in range(4):
      await _drive_gate_step(gates2, step_idx, sim2)
      await _wait_reconcile_step_done(tr2, gates2, step_idx + 1)
      assert tr2.get_local_usage(url, acct).is_releasing is True
    await _drive_gate_step(gates2, 4, sim2)
    await _wait_reconcile_step_done(tr2, gates2, 5)
    assert sim2.fetch_count == f2_0 + 5
    assert not tr2._reconcile_tasks
    assert tr2.get_local_usage(url, acct).is_releasing is False
    assert tr2.get_local_usage(url, acct).effective_active == 0
  finally:
    await tr2.close()

  # 3. Persistent `1` past 40s stops retrying and clears releasing.
  sim3 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, teardown_lag_sec=200.0, now=2000.0
  )
  gates3, sleep3 = _make_gates()
  tr3 = TunerUsageTracker(
    tmp_path / "persist.json",
    upstream_fetcher=sim3.fetcher,
    auto_reconcile=True,
    sleep_fn=sleep3,
    clock=lambda: sim3.now,
  )
  try:
    await tr3.get_usage(url, acct)
    c3 = sim3.open_stream("w-persist")
    tr3.record_web_relay(url, acct, session_token="p1")
    sim3.advance(13.0)
    await tr3.get_usage(url, acct, force_refresh=True)
    sim3.stop_stream(c3)
    tr3.release_web_relay(url, acct, session_token="p1")
    f3_0 = sim3.fetch_count
    for step_idx in range(5):
      await _drive_gate_step(gates3, step_idx, sim3)
      await _wait_reconcile_step_done(tr3, gates3, step_idx + 1)
    assert sim3.fetch_count == f3_0 + 5
    assert not tr3._reconcile_tasks
    snap3 = tr3.get_local_usage(url, acct)
    assert snap3.is_releasing is False
    assert snap3.effective_active == 1
  finally:
    await tr3.close()

  # 4. N=2 (1 external + 1 web_relay): releasing=True at 2/2, clears on 2->1.
  sim4 = SimulatedUpstreamProvider(
    max_connections=2, onset_lag_sec=0.0, teardown_lag_sec=8.0, now=3000.0
  )
  gates4, sleep4 = _make_gates()
  tr4 = TunerUsageTracker(
    tmp_path / "n2_td.json",
    upstream_fetcher=sim4.fetcher,
    auto_reconcile=True,
    sleep_fn=sleep4,
    clock=lambda: sim4.now,
  )
  try:
    _ = sim4.open_stream("ext-stay")
    await tr4.get_usage(url, acct)
    c4_w = sim4.open_stream("web-drop")
    tr4.record_web_relay(url, acct, session_token="w4")
    sim4.advance(13.0)
    await tr4.get_usage(url, acct, force_refresh=True)
    sim4.stop_stream(c4_w)
    tr4.release_web_relay(url, acct, session_token="w4")

    s4_0 = tr4.get_local_usage(url, acct)
    assert (s4_0.effective_active, s4_0.is_releasing) == (2, True)
    await _drive_gate_step(gates4, 0, sim4)
    await _wait_reconcile_step_done(tr4, gates4, 1)
    assert tr4.get_local_usage(url, acct).is_releasing is True
    await _drive_gate_step(gates4, 1, sim4)
    await _wait_reconcile_step_done(tr4, gates4, 2)
    assert not tr4._reconcile_tasks
    s4_done = tr4.get_local_usage(url, acct)
    assert (
      s4_done.effective_active,
      s4_done.free_slots,
      s4_done.is_releasing,
    ) == (
      1,
      1,
      False,
    )
  finally:
    await tr4.close()

  # 5. Unsettled web_relay caught by post-close fetch at +2s -> is_releasing.
  sim5 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=1.0, teardown_lag_sec=9.0, now=4000.0
  )
  gates5, sleep5 = _make_gates()
  tr5 = TunerUsageTracker(
    tmp_path / "unsettled.json",
    upstream_fetcher=sim5.fetcher,
    auto_reconcile=True,
    sleep_fn=sleep5,
    clock=lambda: sim5.now,
  )
  try:
    await tr5.get_usage(url, acct)
    c5 = sim5.open_stream("w-short")
    tr5.record_web_relay(url, acct, session_token="s5")
    sim5.advance(2.0)  # Upstream is 1, local never fetched yet (unsettled)
    sim5.stop_stream(c5)
    tr5.release_web_relay(url, acct, session_token="s5")
    sim5.advance(2.0)
    snap5_post = await tr5.get_usage(url, acct, force_refresh=True)
    assert (snap5_post.effective_active, snap5_post.is_releasing) == (1, True)

    sim5.advance(3.0)
    gates5[0][1].set()
    await _wait_reconcile_step_done(tr5, gates5, 1)
    assert tr5.get_local_usage(url, acct).is_releasing is True
    await _drive_gate_step(gates5, 1, sim5)
    await _wait_reconcile_step_done(tr5, gates5, 2)
    assert not tr5._reconcile_tasks
    assert tr5.get_local_usage(url, acct).is_releasing is False
    assert tr5.get_local_usage(url, acct).effective_active == 0
  finally:
    await tr5.close()

  # 6. Re-tuning cancels pending teardown worker & clears is_releasing.
  sim6 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, teardown_lag_sec=12.0, now=5000.0
  )
  gates6, sleep6 = _make_gates()
  tr6 = TunerUsageTracker(
    tmp_path / "retune.json",
    upstream_fetcher=sim6.fetcher,
    auto_reconcile=True,
    sleep_fn=sleep6,
    clock=lambda: sim6.now,
  )
  try:
    await tr6.get_usage(url, acct)
    c6 = sim6.open_stream("w-retune-1")
    tr6.record_web_relay(url, acct, session_token="r1")
    sim6.advance(13.0)
    await tr6.get_usage(url, acct, force_refresh=True)
    sim6.stop_stream(c6)
    tr6.release_web_relay(url, acct, session_token="r1")
    for _ in range(20):
      if gates6:
        break
      await asyncio.sleep(0)
    assert len(gates6) == 1
    assert tr6.get_local_usage(url, acct).is_releasing is True
    f6_before = sim6.fetch_count

    _ = sim6.open_stream("w-retune-2")
    tr6.record_web_relay(url, acct, session_token="r2")
    assert tr6.get_local_usage(url, acct).is_releasing is False
    for _ in range(20):
      if not tr6._reconcile_tasks:
        break
      await asyncio.sleep(0)
    assert not tr6._reconcile_tasks
    assert sim6.fetch_count == f6_before
  finally:
    await tr6.close()

  # 7. Upstream error during teardown respects error_ttl_sec (no tight loop).
  sim7 = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, teardown_lag_sec=20.0, now=6000.0
  )
  gates7, sleep7 = _make_gates()
  tr7 = TunerUsageTracker(
    tmp_path / "err_td.json",
    upstream_fetcher=sim7.fetcher,
    error_ttl_sec=30.0,
    auto_reconcile=True,
    sleep_fn=sleep7,
    clock=lambda: sim7.now,
  )
  try:
    await tr7.get_usage(url, acct)
    c7 = sim7.open_stream("w-err")
    tr7.record_web_relay(url, acct, session_token="e1")
    sim7.advance(13.0)
    await tr7.get_usage(url, acct, force_refresh=True)
    sim7.stop_stream(c7)
    tr7.release_web_relay(url, acct, session_token="e1")
    f7_0 = sim7.fetch_count
    sim7.fail_next = 1
    await _drive_gate_step(gates7, 0, sim7)
    await _wait_reconcile_step_done(tr7, gates7, 1)
    assert sim7.fetch_count == f7_0 + 1
    assert not tr7._reconcile_tasks
    sim7.advance(2.0)
    s7_bo = await tr7.get_usage(url, acct, purpose="status")
    assert sim7.fetch_count == f7_0 + 1
    assert s7_bo.upstream_error is True
  finally:
    await tr7.close()


@pytest.mark.asyncio
async def test_validator_skips_preemption_for_deterministic_failures_and_retries_api(
  tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
  """Verify deterministic failures skip preemption & API retries work."""
  cfg_path = _setup_pipeline_workspace(
    tmp_path,
    "http://up.example:8080",
    stations=[
      (101, "C1", 101, "C1"),
      (102, "C2", 102, "C2"),
      (103, "C3", 103, "C3"),
      (104, "C4", 104, "C4"),
      (105, "C5", 105, "C5"),
    ],
  )
  cfg = load_config(cfg_path)
  acct = cfg.accounts[0]

  async def _no_sleep(_sec: float) -> None:
    await asyncio.sleep(0)

  # A. Offline placeholders & black-screen checks do NOT trigger preemption.
  sim_det = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, now=100.0
  )
  tracker_det = TunerUsageTracker(
    tmp_path / "det.json",
    upstream_fetcher=sim_det.fetcher,
    clock=lambda: sim_det.now,
  )
  await tracker_det.get_usage(cfg.xtream.server_url, acct)
  doc_det, lus_det = _make_mapping_doc_and_lineups(
    [
      (101, "C1", 101),
      (102, "C2", 102),
      (103, "C3", 103),
      (104, "C4", 104),
      (105, "C5", 105),
    ]
  )
  det_outcomes = {
    101: ProbeResult(
      stream_id=101,
      url="http://up.example/live/u/p/101.ts",
      ok=False,
      http_status=200,
      error="Redirected to static offline placeholder (http://198.51.100.52/video/black.ts)",
    ),
    102: ProbeResult(
      stream_id=102,
      url="http://up.example/live/u/p/102.ts",
      ok=False,
      http_status=200,
      error="Redirected to static offline placeholder (http://198.51.100.52/video/black.ts)",
    ),
    103: ProbeResult(
      stream_id=103,
      url="http://up.example/live/u/p/103.ts",
      ok=False,
      http_status=200,
      error="Redirected to static offline placeholder (http://198.51.100.52/video/black.ts)",
    ),
    104: ProbeResult(
      stream_id=104,
      url="http://up.example/live/u/p/104.ts",
      ok=False,
      http_status=200,
      ffprobe_checked=True,
      black_screen=True,
      error="Black screen stream detected (1.50s/1.50s black)",
    ),
    105: _make_valid_probe(105),
  }
  fetches_before_det = sim_det.fetch_count
  val_det = _ScriptedValidator(
    cfg,
    None,
    det_outcomes,
    tuner_usage=tracker_det,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    preemption_retry_delays_sec=(0.0, 0.0),
    sleep_fn=_no_sleep,
  )
  await validate_mapping_candidates(doc_det, lus_det, cfg, validator=val_det)
  assert val_det.aborted_by_tuner_busy is False
  assert sim_det.fetch_count == fetches_before_det
  assert val_det.probed_order == [101, 102, 103, 104, 105]
  assert doc_det.channels["105"].preferred_source == "validated"

  # B. Transient upstream_error responses during preemption recover on retry 3.
  sim_rec = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, now=200.0
  )
  tracker_rec = TunerUsageTracker(
    tmp_path / "rec.json",
    upstream_fetcher=sim_rec.fetcher,
    clock=lambda: sim_rec.now,
  )
  await tracker_rec.get_usage(cfg.xtream.server_url, acct)
  sim_rec.advance(1.0)
  doc_rec, lus_rec = _make_mapping_doc_and_lineups(
    [(101, "C1", 101), (102, "C2", 102), (103, "C3", 103)]
  )
  rec_outcomes = {
    101: _make_valid_probe(101),
    102: ProbeResult(
      stream_id=102,
      url="http://up.example/live/u/p/102.ts",
      ok=False,
      http_status=200,
      ffprobe_checked=True,
      error="ffprobe failed: Invalid data",
    ),
    103: _make_valid_probe(103),
  }

  async def _sleep_rec(sec: float) -> None:
    sim_rec.advance(max(0.01, sec))
    await asyncio.sleep(0)

  sim_rec.fail_next = 2
  fetches_before_rec = sim_rec.fetch_count
  val_rec = _ScriptedValidator(
    cfg,
    None,
    rec_outcomes,
    tuner_usage=tracker_rec,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    preemption_retry_delays_sec=(0.01, 0.02),
    sleep_fn=_sleep_rec,
  )
  await validate_mapping_candidates(doc_rec, lus_rec, cfg, validator=val_rec)
  assert val_rec.aborted_by_tuner_busy is False
  assert sim_rec.fetch_count == fetches_before_rec + 3
  assert doc_rec.channels["103"].preferred_source == "validated"

  # C. Exhausting retries logs attempt/abort warnings and stops cleanly.
  sim_ex = SimulatedUpstreamProvider(
    max_connections=1, onset_lag_sec=0.0, now=300.0
  )
  tracker_ex = TunerUsageTracker(
    tmp_path / "ex.json",
    upstream_fetcher=sim_ex.fetcher,
    clock=lambda: sim_ex.now,
  )
  await tracker_ex.get_usage(cfg.xtream.server_url, acct)
  sim_ex.advance(1.0)
  doc_ex, lus_ex = _make_mapping_doc_and_lineups(
    [(101, "C1", 101), (102, "C2", 102), (103, "C3", 103)]
  )

  async def _sleep_ex(sec: float) -> None:
    sim_ex.advance(max(0.01, sec))
    await asyncio.sleep(0)

  sim_ex.fail_next = 3
  val_ex = _ScriptedValidator(
    cfg,
    None,
    rec_outcomes,
    tuner_usage=tracker_ex,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    preemption_retry_delays_sec=(0.01, 0.02),
    sleep_fn=_sleep_ex,
  )
  with caplog.at_level("WARNING", logger="bellhop.pipeline.validator"):
    await validate_mapping_candidates(doc_ex, lus_ex, cfg, validator=val_ex)
  assert val_ex.aborted_by_tuner_busy is True
  assert "unavailable during preemption check" in str(val_ex.preempted_reason)
  assert any("retrying in" in r.message for r in caplog.records)
  assert any("Preemption check aborted" in r.message for r in caplog.records)


@pytest.mark.asyncio
async def test_validator_preemption_local_cancel_and_epoch_coalescing(
  tmp_path: Path,
) -> None:
  """Cover local preemption abort, cancel reset, & epoch coalescing."""
  from bellhop.common.tuner_usage import UpstreamTunerInfo

  cfg_path = _setup_pipeline_workspace(
    tmp_path,
    "http://upstream.example",
    stations=[(10552, "YTV", 552, "YTV.ca")],
    concurrency=2,
  )
  cfg = load_config(cfg_path)
  acct = cfg.accounts[0]

  # 1. Local viewer claim aborts & rolls back with 0 upstream API calls.
  api_calls = 0

  async def _counting_fetcher(
    _srv: str, _acct: UserAccount
  ) -> UpstreamTunerInfo:
    nonlocal api_calls
    api_calls += 1
    return UpstreamTunerInfo(active_connections=0, max_connections=1)

  tracker_local = TunerUsageTracker(
    tmp_path / "tuner_local.json", upstream_fetcher=_counting_fetcher
  )
  tracker_local.record_web_relay(
    cfg.xtream.server_url, acct, session_token="viewer-1"
  )
  val_local = StreamValidator(
    cfg,
    tuner_usage=tracker_local,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=0.0,
    preemption_retry_delays_sec=(),
  )
  val_local._probe_cache[101] = ProbeResult(
    stream_id=101, url="http://u/101.ts", ok=False, error="HTTP 458"
  )
  out_local = await val_local._check_remote_preemption(
    {101}, probe_budget=1, trigger_reason="http_458", trigger_sid=101
  )
  assert out_local == "aborted"
  assert val_local.aborted_by_tuner_busy is True
  assert 101 in val_local.rolled_back_sids
  assert 101 not in val_local._probe_cache
  assert api_calls == 0

  # 2. CancelledError resets _preemption_checking cleanly in finally block.
  in_sleep = asyncio.Event()
  gate = asyncio.Event()

  async def _blocking_sleep(_sec: float) -> None:
    in_sleep.set()
    await gate.wait()

  tracker_cancel = TunerUsageTracker(
    tmp_path / "tuner_cancel.json", upstream_fetcher=_counting_fetcher
  )
  val_cancel = StreamValidator(
    cfg,
    tuner_usage=tracker_cancel,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=1,
    preemption_settle_sec=1.0,
    preemption_retry_delays_sec=(),
    sleep_fn=_blocking_sleep,
  )
  cancel_task = asyncio.create_task(
    val_cancel._check_remote_preemption({201}, probe_budget=1)
  )
  await asyncio.wait_for(in_sleep.wait(), timeout=2.0)
  checking_mid = val_cancel._preemption_checking
  assert checking_mid is True
  cancel_task.cancel()
  with pytest.raises(asyncio.CancelledError):
    await cancel_task
  checking_after = val_cancel._preemption_checking
  assert checking_after is False
  assert val_cancel._preemption_epoch == 1

  # 3. Concurrent workers coalesce onto same epoch (aborted & scaled_down).
  next_info = [UpstreamTunerInfo(active_connections=1, max_connections=1)]
  coa_calls = 0

  async def _coa_fetcher(_srv: str, _acct: UserAccount) -> UpstreamTunerInfo:
    nonlocal coa_calls
    coa_calls += 1
    return next_info[0]

  in_coa_sleep = asyncio.Event()
  coa_gate = asyncio.Event()

  async def _coa_sleep(_sec: float) -> None:
    in_coa_sleep.set()
    await coa_gate.wait()

  tracker_coa = TunerUsageTracker(
    tmp_path / "tuner_coa.json", upstream_fetcher=_coa_fetcher
  )
  val_coa = StreamValidator(
    cfg,
    tuner_usage=tracker_coa,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=2,
    preemption_settle_sec=1.0,
    preemption_retry_delays_sec=(),
    sleep_fn=_coa_sleep,
  )
  t1 = asyncio.create_task(
    val_coa._check_remote_preemption({301}, probe_budget=2)
  )
  await asyncio.wait_for(in_coa_sleep.wait(), timeout=2.0)
  t2 = asyncio.create_task(
    val_coa._check_remote_preemption({302}, probe_budget=2)
  )
  await asyncio.sleep(0)
  coa_gate.set()
  r1, r2 = await asyncio.gather(t1, t2)
  assert (r1, r2) == ("aborted", "aborted")
  assert coa_calls == 1

  # Repeat with scaled_down outcome (N=2, 1 external -> concurrency=1).
  in_scale_sleep = asyncio.Event()
  scale_gate = asyncio.Event()

  async def _scale_sleep(_sec: float) -> None:
    in_scale_sleep.set()
    await scale_gate.wait()

  coa_calls = 0
  next_info[0] = UpstreamTunerInfo(active_connections=1, max_connections=2)
  tracker_scale = TunerUsageTracker(
    tmp_path / "tuner_scale.json", upstream_fetcher=_coa_fetcher
  )
  val_scale = StreamValidator(
    cfg,
    tuner_usage=tracker_scale,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=2,
    preemption_settle_sec=1.0,
    preemption_retry_delays_sec=(),
    sleep_fn=_scale_sleep,
  )
  s1 = asyncio.create_task(
    val_scale._check_remote_preemption({303}, probe_budget=2)
  )
  await asyncio.wait_for(in_scale_sleep.wait(), timeout=2.0)
  s2 = asyncio.create_task(
    val_scale._check_remote_preemption({304}, probe_budget=2)
  )
  await asyncio.sleep(0)
  scale_gate.set()
  sr1, sr2 = await asyncio.gather(s1, s2)
  assert (sr1, sr2) == ("scaled_down", "scaled_down")
  assert val_scale._max_active_probes == 1
  assert coa_calls == 1

  # Pending teardown slot on N=2 is subtracted from _baseline_external so the
  # next probe slot check does not double-count releasing local traffic.
  td_info = UpstreamTunerInfo(active_connections=0, max_connections=2)

  async def _td_fetcher(_s: str, _a: UserAccount) -> UpstreamTunerInfo:
    return td_info

  tracker_td = TunerUsageTracker(
    tmp_path / "tuner_td.json", upstream_fetcher=_td_fetcher
  )
  td_acct = cfg.pipeline_account
  assert td_acct is not None
  await tracker_td.get_usage(
    cfg.xtream.server_url, td_acct, purpose="status", force_refresh=True
  )
  tracker_td.record_web_relay(
    cfg.xtream.server_url, td_acct, session_token="tok-td"
  )
  td_info = UpstreamTunerInfo(active_connections=1, max_connections=2)
  await tracker_td.get_usage(
    cfg.xtream.server_url, td_acct, purpose="status", force_refresh=True
  )
  tracker_td.release_web_relay(
    cfg.xtream.server_url, td_acct, session_token="tok-td"
  )
  val_td = StreamValidator(
    cfg,
    tuner_usage=tracker_td,
    tuner_server_url=cfg.xtream.server_url,
    initial_concurrency=2,
    preemption_settle_sec=0.0,
    preemption_retry_delays_sec=(),
    sleep_fn=_scale_sleep,
  )
  val_td._seen_redirect_keys = set()
  td_out = await val_td._check_remote_preemption({401}, probe_budget=1)
  assert td_out == "false_alarm"
  assert val_td._baseline_external == 0
  await tracker_td.close()


@pytest.mark.asyncio
async def test_validator_probe_stream_errors_stage1_branches_and_subprocess_cancel(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Cover probe_stream, Stage-1 HTTP/HLS edges, & Stage-2/3 cancel/SSRF."""
  from contextlib import AbstractAsyncContextManager

  from bellhop.common.http_utils import UpstreamTargetBlockedError
  from tests.http_mock import MockHttpServer

  cfg_path = _setup_pipeline_workspace(
    tmp_path,
    "http://upstream.example",
    stations=[(10552, "YTV", 552, "YTV.ca")],
  )
  cfg = load_config(cfg_path)
  val = StreamValidator(
    cfg,
    use_ffprobe=False,
    detect_black_screen=False,
    http_timeout_sec=1.0,
    min_bytes_to_read=256,
    inter_probe_delay_sec=0.0,
  )

  # 1. probe_stream unexpected Exception redacts secret; CancelledError evicts.
  async def _boom_exec(*_a: object, **_k: object) -> ProbeResult:
    raise RuntimeError("boom http://h/u/up_pass/301.ts")

  monkeypatch.setattr(val, "_execute_two_stage_probe", _boom_exec)
  async with aiohttp.ClientSession() as sess:
    res_err = await val.probe_stream(
      XtreamStream(
        stream_id=301,
        name="YTV",
        direct_source="http://h/u/up_pass/301.ts",
      ),
      sess,
    )
    assert res_err.ok is False
    assert "up_pass" not in str(res_err.error)
    assert "***" in str(res_err.error)

    entered = asyncio.Event()
    gate = asyncio.Event()

    async def _hang_exec(*_a: object, **_k: object) -> ProbeResult:
      entered.set()
      await gate.wait()
      return ProbeResult(stream_id=302, url="http://u/302.ts", ok=True)

    monkeypatch.setattr(val, "_execute_two_stage_probe", _hang_exec)
    p_task = asyncio.create_task(
      val.probe_stream(
        XtreamStream(
          stream_id=302,
          name="YTV 2",
          direct_source="http://h/u/up_pass/302.ts",
        ),
        sess,
      )
    )
    await asyncio.wait_for(entered.wait(), timeout=2.0)
    p_task.cancel()
    with pytest.raises(asyncio.CancelledError):
      await p_task
    assert 302 not in val._probe_cache
    assert 302 not in val._inflight

  # 2. _stage1_http_check exception paths via patched open_upstream_url.
  exc_to_raise: list[BaseException] = []

  def _fail_open(
    *_a: object, **_k: object
  ) -> AbstractAsyncContextManager[aiohttp.ClientResponse]:
    raise exc_to_raise[0]

  val_s1 = StreamValidator(
    cfg,
    use_ffprobe=False,
    detect_black_screen=False,
    http_timeout_sec=1.0,
    min_bytes_to_read=256,
    inter_probe_delay_sec=0.0,
  )
  monkeypatch.setattr(validator_mod, "open_upstream_url", _fail_open)
  async with aiohttp.ClientSession() as sess:
    exc_to_raise.append(UpstreamTargetBlockedError("ssrf blocked"))
    r_ssrf = await val_s1._stage1_http_check(401, "http://10.0.0.1/1.ts", sess)
    assert r_ssrf.ok is False
    assert "Blocked upstream" in str(r_ssrf.error)

    exc_to_raise[0] = asyncio.TimeoutError()
    r_to = await val_s1._stage1_http_check(402, "http://x.example/2.ts", sess)
    assert r_to.ok is False
    assert "timed out" in str(r_to.error)

    exc_to_raise[0] = aiohttp.ClientConnectionError("err http://h/u/up_pass/3")
    r_ce = await val_s1._stage1_http_check(403, "http://x.example/3.ts", sess)
    assert r_ce.ok is False
    assert "up_pass" not in str(r_ce.error)
    assert "***" in str(r_ce.error)

  # Restore real open_upstream_url and exercise HTTP/HLS responses over mock.
  monkeypatch.undo()

  async def _mock_stream(request: web.Request) -> web.Response:
    p = request.path
    if p == "/empty.ts":
      return web.Response(status=200, content_type="video/mp2t", body=b"")
    if p == "/short.ts":
      return web.Response(
        status=200, content_type="video/mp2t", body=b"G" + b"\x00" * 15
      )
    if p == "/bad.m3u8":
      return web.Response(
        status=200,
        content_type="application/vnd.apple.mpegurl",
        text="not an m3u8",
      )
    if p == "/empty.m3u8":
      return web.Response(
        status=200,
        content_type="application/vnd.apple.mpegurl",
        text="#EXTM3U\n#EXT-X-ENDLIST\n",
      )
    if p == "/master.m3u8":
      return web.Response(
        status=200,
        content_type="application/vnd.apple.mpegurl",
        text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=800000\nvariant.m3u8\n",
      )
    if p == "/variant.m3u8":
      return web.Response(
        status=200,
        content_type="application/vnd.apple.mpegurl",
        text="#EXTM3U\n#EXT-X-STREAM-INF:BANDWIDTH=400000\nmedia.m3u8\n",
      )
    if p == "/media.m3u8":
      return web.Response(
        status=200,
        content_type="application/vnd.apple.mpegurl",
        text="#EXTM3U\n#EXTINF:2.0,\nseg0.ts\n",
      )
    return web.Response(status=404)

  async with MockHttpServer(_mock_stream) as mock:
    origins = frozenset({("127.0.0.1", mock.port)})
    async with aiohttp.ClientSession() as sess:
      r_empty = await val_s1._stage1_http_check(
        501, f"{mock.base_url}/empty.ts", sess, allowed_private_origins=origins
      )
      assert r_empty.ok is False and "0 bytes" in str(r_empty.error)

      r_short = await val_s1._stage1_http_check(
        502, f"{mock.base_url}/short.ts", sess, allowed_private_origins=origins
      )
      assert r_short.ok is False
      assert "Insufficient stream bytes" in str(r_short.error)

      r_bad_hls = await val_s1._stage1_http_check(
        503, f"{mock.base_url}/bad.m3u8", sess, allowed_private_origins=origins
      )
      assert r_bad_hls.ok is False
      assert "Invalid HLS manifest" in str(r_bad_hls.error)

      r_emp_hls = await val_s1._stage1_http_check(
        504,
        f"{mock.base_url}/empty.m3u8",
        sess,
        allowed_private_origins=origins,
      )
      assert r_emp_hls.ok is False
      assert "Empty HLS manifest" in str(r_emp_hls.error)

      # Depth-2 HLS chain stops recursion and returns ok=True, is_hls=True.
      r_depth = await val_s1._stage1_http_check(
        505,
        f"{mock.base_url}/master.m3u8",
        sess,
        allowed_private_origins=origins,
      )
      assert r_depth.ok is True
      assert r_depth.is_hls is True

  # 3. Stage-2 ffprobe & Stage-3 blackdetect SSRF block & CancelledError kill.
  val_tools = StreamValidator(
    cfg,
    use_ffprobe=False,
    detect_black_screen=False,
    ffprobe_timeout_sec=1.0,
    black_sample_sec=0.5,
  )
  val_tools.ffprobe_path = "/usr/bin/ffprobe"
  val_tools.ffmpeg_path = "/usr/bin/ffmpeg"

  proc_events: list[str] = []
  started_proc = asyncio.Event()
  hang_proc_gate = asyncio.Event()

  class _HungSubproc:
    returncode: int | None = None

    async def communicate(self) -> tuple[bytes, bytes]:
      started_proc.set()
      await hang_proc_gate.wait()
      return (b"", b"")

    def kill(self) -> None:
      proc_events.append("kill")
      self.returncode = -9

    async def wait(self) -> int:
      proc_events.append("wait")
      return -9

  async def _spawn_tool(*_a: object, **_k: object) -> _HungSubproc:
    proc_events.append("spawn")
    return _HungSubproc()

  monkeypatch.setattr(asyncio, "create_subprocess_exec", _spawn_tool)
  probe_ssrf2 = ProbeResult(
    stream_id=601, url="http://169.254.169.254/live/1.ts", ok=True
  )
  await val_tools._stage2_ffprobe_check(probe_ssrf2)
  assert probe_ssrf2.ok is False
  assert "Blocked upstream URL" in str(probe_ssrf2.error)
  assert proc_events == []

  probe_ssrf3 = ProbeResult(
    stream_id=602, url="http://169.254.169.254/live/1.ts", ok=True
  )
  await val_tools._stage3_black_screen_check(probe_ssrf3)
  assert probe_ssrf3.ok is False
  assert "Blocked upstream URL" in str(probe_ssrf3.error)
  assert proc_events == []

  local_origins = frozenset({("127.0.0.1", 8080)})
  probe_c2 = ProbeResult(
    stream_id=603, url="http://127.0.0.1:8080/live/1.ts", ok=True
  )
  t2_c = asyncio.create_task(
    val_tools._stage2_ffprobe_check(
      probe_c2, allowed_private_origins=local_origins
    )
  )
  await asyncio.wait_for(started_proc.wait(), timeout=2.0)
  t2_c.cancel()
  with pytest.raises(asyncio.CancelledError):
    await t2_c
  assert proc_events == ["spawn", "kill", "wait"]

  proc_events.clear()
  started_proc.clear()
  probe_c3 = ProbeResult(
    stream_id=604, url="http://127.0.0.1:8080/live/1.ts", ok=True
  )
  t3_c = asyncio.create_task(
    val_tools._stage3_black_screen_check(
      probe_c3, allowed_private_origins=local_origins
    )
  )
  await asyncio.wait_for(started_proc.wait(), timeout=2.0)
  t3_c.cancel()
  with pytest.raises(asyncio.CancelledError):
    await t3_c
  assert proc_events == ["spawn", "kill", "wait"]


@pytest.mark.asyncio
async def test_validator_channel_fallback_mismatch_and_runner_preempt_dry_run(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Cover language-mismatch quality fallback, mid-run preempt, & dry-run."""
  from bellhop.common.file_utils import read_json_mapping
  from bellhop.pipeline.lineup_loader import CableLineup
  from bellhop.pipeline.mapping_state import (
    CandidateRecord,
    ChannelMappingSlot,
    MappingDocument,
    validate_mapping_candidates,
  )

  # 1. validate_mapping_candidates picks highest-quality mismatched stream.
  cfg_path = _setup_pipeline_workspace(
    tmp_path / "lang_fb",
    "http://upstream.example",
    stations=[(10552, "YTV", 552, "YTV.ca")],
  )
  cfg_fb = load_config(cfg_path)
  val_fb = StreamValidator(
    cfg_fb,
    use_ffprobe=False,
    detect_black_screen=False,
    check_audio_language=True,
  )
  scripted: dict[int, ProbeResult] = {
    701: ProbeResult(
      stream_id=701, url="http://u/701.ts", ok=False, error="404"
    ),
    702: ProbeResult(
      stream_id=702,
      url="http://u/702.ts",
      ok=True,
      width=1280,
      height=720,
      fps=30.0,
      audio_languages=["en"],
    ),
    703: ProbeResult(
      stream_id=703,
      url="http://u/703.ts",
      ok=True,
      width=1920,
      height=1080,
      fps=60.0,
      audio_languages=["en"],
    ),
  }

  async def _fake_probe(
    stream: XtreamStream, _client: aiohttp.ClientSession, **_k: object
  ) -> ProbeResult:
    return scripted[stream.stream_id]

  monkeypatch.setattr(val_fb, "probe_stream", _fake_probe)
  ch_fr = LineupChannel(
    chno=101,
    channel_number="101",
    channel_id="ch-fr",
    name="French Ch",
    group="General",
    language="fr",
  )
  lineup_fb = CableLineup(
    lineup_id="TEST",
    provider="Test",
    market="Test",
    postal_prefix="H1A",
    channels=[ch_fr],
  )
  slot_fr = ChannelMappingSlot(
    chno=101,
    channel_number="101",
    channel_id="ch-fr",
    name="French Ch",
    group="General",
    language="fr",
    candidates=[
      CandidateRecord(stream_id=701, name="C1", score=100.0),
      CandidateRecord(stream_id=702, name="C2", score=95.0),
      CandidateRecord(stream_id=703, name="C3", score=90.0),
    ],
  )
  doc_fb = MappingDocument.empty(lineup_id="TEST")
  doc_fb.channels["ch-fr"] = slot_fr
  await validate_mapping_candidates(doc_fb, lineup_fb, cfg_fb, validator=val_fb)
  assert slot_fr.preferred_stream_id == 703
  winner = next(c for c in slot_fr.candidates if c.stream_id == 703)
  assert winner.probe is not None
  assert winner.probe.ok is True
  assert winner.probe.audio_language_mismatch is True

  # 2. PipelineRunner mid-run preemption & --dry-run no-last-run guard.
  monkeypatch.setattr(validator_mod, "DEFAULT_USE_FFPROBE", False)
  monkeypatch.setattr(validator_mod, "DEFAULT_INTER_PROBE_DELAY_SEC", 0.0)
  monkeypatch.setattr(validator_mod, "DEFAULT_MIN_BYTES_TO_READ", 4096)
  monkeypatch.setattr(validator_mod, "DEFAULT_TEARDOWN_SETTLE_SEC", 0.0)
  monkeypatch.setattr(validator_mod, "PREEMPTION_API_RETRY_DELAYS_SEC", ())
  kw_defaults = StreamValidator.__init__.__kwdefaults__
  assert kw_defaults is not None
  monkeypatch.setitem(kw_defaults, "preemption_settle_sec", 0.0)
  monkeypatch.setitem(kw_defaults, "preemption_retry_delays_sec", ())

  sim_state: dict[str, str] = {"active_cons": "0"}

  async def _handle_api(request: web.Request) -> web.Response:
    action = request.query.get("action", "")
    if not action:
      return web.json_response(
        {
          "user_info": {
            "username": "up_user",
            "status": "Active",
            "auth": 1,
            "active_cons": sim_state["active_cons"],
            "max_connections": "1",
          },
          "server_info": {"server_protocol": "http"},
        }
      )
    if action == "get_live_categories":
      return web.json_response([{"category_id": "1", "category_name": "CA"}])
    return web.json_response(
      [
        {
          "stream_id": 501,
          "name": "CA: YTV",
          "category_id": "1",
          "epg_channel_id": "YTV.ca",
        },
        {
          "stream_id": 502,
          "name": "CA FR: RDS",
          "category_id": "1",
          "epg_channel_id": "RDS.ca",
        },
      ]
    )

  async def _handle_stream(request: web.Request) -> web.Response:
    sid = int(request.match_info["sid"].split(".", 1)[0])
    # Dial 108 (RDS, sid=502) probes before Dial 552 (YTV, sid=501).
    if sid == 502 and sim_state["active_cons"] == "0":
      sim_state["active_cons"] = "1"
      return web.Response(status=200, body=(b"G" + b"\x00" * 187) * 32)
    return web.Response(status=458, text="tuner busy")

  app = web.Application()
  app.router.add_get("/player_api.php", _handle_api)
  app.router.add_get("/live/{u}/{p}/{sid}", _handle_stream)
  runner = web.AppRunner(app)
  await runner.setup()
  site = web.TCPSite(runner, "127.0.0.1", 0)
  await site.start()
  try:
    port = int(runner.addresses[0][1])
    cfg_run_path = _setup_pipeline_workspace(
      tmp_path / "runner_preempt",
      f"http://127.0.0.1:{port}",
      stations=[
        (10552, "YTV", 552, "YTV.ca"),
        (10108, "RDS", 108, "RDS.ca"),
      ],
      concurrency=1,
    )
    cfg_run = load_config(cfg_run_path)
    # Seed lineup/catalog/match first without validating.
    await PipelineRunner(cfg_run).run(
      PipelineRunOptions(skip_phases=["validate"])
    )

    res_pre = await PipelineRunner(cfg_run).run(
      PipelineRunOptions(phases=["validate", "export"])
    )
    assert "validate" in res_pre.executed_phases
    assert res_pre.validation_probed_streams >= 1
    assert (
      res_pre.validation_probed_ok + res_pre.validation_probed_failed
      == res_pre.validation_probed_streams
    )
    assert res_pre.validation_skipped_reason is not None
    assert "tuner busy" in res_pre.validation_skipped_reason.lower()
    last_doc = read_json_mapping(cfg_run.last_run_path())
    assert last_doc is not None
    assert last_doc["probed_streams"] == res_pre.validation_probed_streams
    assert last_doc["probed_ok"] == res_pre.validation_probed_ok
    assert last_doc["probed_failed"] == res_pre.validation_probed_failed
    assert (
      last_doc["validation_skipped_reason"] == res_pre.validation_skipped_reason
    )

    # --dry-run exception leaves state/last_run.json absent/unmodified.
    cfg_run.last_run_path().unlink()
    dry_runner = PipelineRunner(cfg_run)

    async def _dry_boom(*_a: object, **_k: object) -> object:
      raise RuntimeError("dry boom")

    monkeypatch.setattr(dry_runner, "_run_phase_catalog", _dry_boom)
    with pytest.raises(RuntimeError, match="dry boom"):
      await dry_runner.run(PipelineRunOptions(dry_run=True))
    assert not cfg_run.last_run_path().exists()
  finally:
    await runner.cleanup()


@pytest.mark.asyncio
async def test_tuner_usage_tracker_serializes_and_paces_per_upstream_host(
  tmp_path: Path,
) -> None:
  """Per-host lock prevents concurrent player_api bursts and enforces gap."""
  acct_a = make_test_account(account_id="acct_a", upstream_username="up_a")
  acct_b = make_test_account(account_id="acct_b", upstream_username="up_b")
  acct_c = make_test_account(account_id="acct_c", upstream_username="up_c")
  host_1 = "http://provider1.example:80"
  host_2 = "http://provider2.example:80"

  now = 1000.0
  in_flight_by_host: dict[str, int] = {}
  max_overlap_by_host: dict[str, int] = {}
  sleep_calls: list[float] = []
  host2_entered = asyncio.Event()

  async def _fake_sleep(sec: float) -> None:
    nonlocal now
    sleep_calls.append(sec)
    now += sec

  async def _fetcher(
    server_url: str, account: UserAccount
  ) -> UpstreamTunerInfo | None:
    nonlocal now
    cur = in_flight_by_host.get(server_url, 0) + 1
    in_flight_by_host[server_url] = cur
    max_overlap_by_host[server_url] = max(
      max_overlap_by_host.get(server_url, 0), cur
    )
    try:
      if server_url == host_2:
        host2_entered.set()
      await asyncio.sleep(0.02)
      if server_url == host_1:
        now += 0.05
      return UpstreamTunerInfo(
        status="Active",
        active_connections=0,
        max_connections=1,
        fetched_at=now,
      )
    finally:
      in_flight_by_host[server_url] -= 1

  tracker = TunerUsageTracker(
    tmp_path / "tuner_usage.json",
    upstream_fetcher=_fetcher,
    host_min_gap_sec=0.25,
    clock=lambda: now,
    sleep_fn=_fake_sleep,
  )
  try:
    snaps = await asyncio.gather(
      tracker.get_usage(host_1, acct_a, purpose="status", force_refresh=True),
      tracker.get_usage(host_1, acct_b, purpose="status", force_refresh=True),
      tracker.get_usage(host_2, acct_c, purpose="status", force_refresh=True),
    )
    assert all(s.upstream is not None and not s.upstream_error for s in snaps)
    # Same host never overlaps; second call waited for host_min_gap_sec.
    assert max_overlap_by_host[host_1] == 1
    assert max_overlap_by_host[host_2] == 1
    assert host2_entered.is_set()
    assert len(sleep_calls) == 1
    assert abs(sleep_calls[0] - 0.25) < 1e-6
  finally:
    await tracker.close()
