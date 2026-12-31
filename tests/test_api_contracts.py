"""End-to-end Python <-> TypeScript HTTP API schema contract tests."""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest

from bellhop.common.api_contracts import (
  API_CONTRACT_TYPES,
  AccountInfoResponseDict,
  AdminAccountCreateResponseDict,
  AdminAccountDeleteResponseDict,
  AdminAccountDict,
  AdminAccountMutationResponseDict,
  AdminAccountResendInviteResponseDict,
  AdminAccountResetEmailResponseDict,
  AdminAccountRevealResponseDict,
  AdminAccountsListResponseDict,
  AdminChannelRescanResponseDict,
  AdminLogResponseDict,
  AdminStatusResponseDict,
  AdminSyncTriggerResponseDict,
  AdminValidateUpstreamResponseDict,
  AuthStatusResponseDict,
  ChannelEpgResponseDict,
  ForgotPasswordResponseDict,
  HealthApiResponseDict,
  LineupApiResponseDict,
  MissingChannelDict,
  PasswordChangeResponseDict,
  PlayerUrlsDict,
  ResetPasswordResponseDict,
  UpstreamSubscriptionDict,
  build_api_json_schemas,
  validate_typed_dict_payload,
)
from bellhop.common.ipc import PipelineLock
from bellhop.config import load_config
from bellhop.serve import UnifiedServeServer
from bellhop.web.store import ProgramItem
from tests.conftest import TEST_PASSWORD_HASH, TEST_WEB_PASSWORD
from tests.http_mock import TestHttpClient
from tests.test_password_reset import (
  DummyEmailSender,
  _extract_reset_url_and_token,
)


def test_json_schema_generation_and_validator_negative_cases() -> None:
  """Verify Draft 2020-12 JSON Schema generation and negative runtime checks."""
  bundle = build_api_json_schemas()
  assert bundle["$schema"] == "https://json-schema.org/draft/2020-12/schema"
  defs = bundle["$defs"]
  assert set(defs.keys()) == {ts_name for _, ts_name in API_CONTRACT_TYPES}
  assert "callsign" in defs["PublicChannel"]["properties"]
  assert defs["PublicChannel"]["properties"]["callsign"] == {
    "anyOf": [{"type": "string"}, {"type": "null"}]
  }

  # Valid payload passes
  validate_typed_dict_payload(
    {
      "auth_required": True,
      "authenticated": False,
      "account_id": None,
      "email": None,
      "expires_at": None,
    },
    AuthStatusResponseDict,
  )
  validate_typed_dict_payload(
    {
      "xtream_server_url": "http://127.0.0.1:8080",
      "m3u_url": "http://127.0.0.1:8080/get.php?u=a&p=b",
      "m3u_hls_url": "http://127.0.0.1:8080/get.php?u=a&p=b&output=hls",
      "xmltv_url": "http://127.0.0.1:8080/xmltv.php?u=a&p=b",
    },
    PlayerUrlsDict,
  )

  validate_typed_dict_payload(
    {
      "status": "Active",
      "exp_date": "1798066800",
      "is_trial": False,
      "active_connections": 0,
      "max_connections": 1,
    },
    UpstreamSubscriptionDict,
  )
  validate_typed_dict_payload(
    {
      "status": "Active",
      "exp_date": "1798066800",
      "is_trial": False,
      "active_connections": 1,
      "max_connections": 1,
      "releasing": True,
    },
    UpstreamSubscriptionDict,
  )
  with pytest.raises(AssertionError, match="releasing"):
    validate_typed_dict_payload(
      {
        "status": "Active",
        "exp_date": None,
        "is_trial": False,
        "active_connections": 1,
        "max_connections": 1,
        "releasing": 1,
      },
      UpstreamSubscriptionDict,
    )
  with pytest.raises(AssertionError, match="max_connections"):
    validate_typed_dict_payload(
      {
        "status": "Active",
        "exp_date": None,
        "is_trial": False,
        "active_connections": 0,
        "max_connections": True,
      },
      UpstreamSubscriptionDict,
    )

  # Bool rejected where int/float expected
  with pytest.raises(AssertionError, match="expires_at"):
    validate_typed_dict_payload(
      {
        "auth_required": True,
        "authenticated": True,
        "account_id": "admin",
        "email": "admin@example.com",
        "expires_at": True,
      },
      AuthStatusResponseDict,
    )

  # Unexpected extra key rejected
  with pytest.raises(AssertionError, match="unexpected keys"):
    validate_typed_dict_payload(
      {
        "auth_required": False,
        "authenticated": True,
        "account_id": None,
        "email": None,
        "expires_at": None,
        "surprise": 1,
      },
      AuthStatusResponseDict,
    )

  stream_meta = [
    {
      "stream": "error",
      "available": True,
      "source": "file",
      "label": "error.log",
      "message": "",
    },
    {
      "stream": "audit",
      "available": False,
      "source": "none",
      "label": "disabled",
      "message": "Disabled",
    },
  ]
  validate_typed_dict_payload(
    {
      "stream": "error",
      "streams": stream_meta,
      "available": True,
      "source": "file",
      "label": "error.log",
      "content": "2026-12-17T00:00:00Z INFO bellhop: started\n",
      "truncated": False,
      "total_bytes": 42,
      "returned_bytes": 42,
      "line_count": 1,
      "modified_at": 1700000000.0,
      "message": "",
    },
    AdminLogResponseDict,
  )
  with pytest.raises(AssertionError, match="total_bytes"):
    validate_typed_dict_payload(
      {
        "stream": "error",
        "streams": stream_meta,
        "available": False,
        "source": "none",
        "label": "disabled",
        "content": "",
        "truncated": False,
        "total_bytes": "42",
        "returned_bytes": 0,
        "line_count": 0,
        "modified_at": None,
        "message": "Disabled",
      },
      AdminLogResponseDict,
    )

  validate_typed_dict_payload(
    {
      "server_timestamp": 1700000000,
      "version": "0.3.1",
      "pipeline_lock": {
        "locked": False,
        "pid": None,
        "started_at": None,
        "phases": [],
      },
      "schedule": {
        "enabled": True,
        "time": "04:00",
        "timezone": "UTC",
        "next_run_at": 1700050000.0,
        "due_reasons": [],
        "sync_in_progress": False,
      },
      "last_run": {
        "has_run": True,
        "status": "ok",
        "trigger": "scheduled",
        "started_at": "2026-12-17T04:00:00Z",
        "finished_at": "2026-12-17T04:01:00Z",
        "duration_sec": 60.0,
        "executed_phases": ["lineup", "export"],
        "skipped_phases": ["validate"],
        "new_channels": 2,
        "changed_channels": 1,
        "unchanged_channels": 100,
        "removed_channels": 0,
        "probed_streams": 5,
        "probed_ok": 4,
        "probed_failed": 1,
        "validation_due": 0,
        "validation_skipped_reason": None,
        "error": None,
      },
      "coverage": {
        "total_slots": 100,
        "active_slots": 98,
        "failed_slots": 1,
        "unmatched_slots": 1,
        "slot_coverage_percent": 98.0,
        "total_stations": 95,
        "active_stations": 93,
        "failed_stations": 1,
        "unmatched_stations": 1,
        "station_coverage_percent": 97.9,
        "active_feeds": 90,
        "failed_feeds": 1,
        "raw_catalog_streams": 500,
        "matched_streams": 105,
        "healthy_streams": 100,
        "failed_streams": 3,
        "unprobed_streams": 2,
      },
      "lineups": [
        {
          "key": "default",
          "label": "Default",
          "lineup_id": "CAN-0000001-X",
          "total_channels": 100,
          "active_channels": 98,
          "failed_validation": 1,
          "unmatched": 1,
          "coverage_percent": 98.0,
          "total_stations": 95,
          "active_stations": 93,
          "failed_stations": 1,
          "unmatched_stations": 1,
          "active_feeds": 90,
          "failed_feeds": 1,
          "matched_streams": 105,
          "healthy_streams": 100,
          "failed_streams": 3,
          "unprobed_streams": 2,
          "generated_at": "2026-12-17T04:01:00Z",
        }
      ],
      "probing": {
        "validation_enabled": True,
        "total_candidate_streams": 105,
        "validated_ok": 100,
        "validated_failed": 3,
        "unprobed": 2,
        "due_now": 2,
      },
      "tuners": [
        {
          "account_id": "ops",
          "email": "ops@example.com",
          "is_pipeline": True,
          "status": "Active",
          "active_connections": 0,
          "max_connections": 1,
          "free_slots": 1,
          "bellhop_web_active": 0,
          "validator_active": 0,
          "xtream_redirect_pending": 0,
          "external_active": 0,
          "releasing": False,
          "web_channel": None,
          "web_mode": None,
          "upstream_fetched_at": 1700000000.0,
          "upstream_error": False,
        }
      ],
      "upstream_health": {
        "enabled": True,
        "alerts_enabled": True,
        "email_configured": True,
        "interval_minutes": 60.0,
        "checking": False,
        "last_checked_at": 1700000000.0,
        "services": [
          {
            "id": "xtream:provider.example",
            "kind": "xtream",
            "name": "Provider",
            "target": "provider.example",
            "status": "ok",
            "summary": "1/1 account(s) active",
            "detail": "player_api.php healthy",
            "checked_at": 1700000000.0,
          }
        ],
        "active_alerts": [],
      },
      "logs": stream_meta,
      "sync_supported": True,
    },
    AdminStatusResponseDict,
  )
  validate_typed_dict_payload(
    {"ok": True, "started": True, "message": "Pipeline sync started."},
    AdminSyncTriggerResponseDict,
  )


@pytest.mark.asyncio
async def test_live_http_endpoints_conform_to_generated_ts_contracts(
  tmp_path: Path,
) -> None:
  """Verify real WebGuideApp responses satisfy TypedDict contracts."""
  now_ts = int(time.time())
  xt_dir = tmp_path / "output" / "xtream"
  xt_dir.mkdir(parents=True)
  (xt_dir / "bellhop_xtream_playlist.json").write_text(
    json.dumps(
      {
        "lineup_info": {
          "lineup_id": "CAN-BELLFIBE-MTL-X",
          "provider": "Bell Fibe TV",
          "market": "Montréal, QC",
          "postal_prefix": "H3B",
        },
        "server_info": {"timezone": "UTC"},
        "live_categories": [
          {"category_id": "2", "category_name": "Sports", "parent_id": 0}
        ],
        "live_streams": [
          {
            "num": 1108,
            "name": "RDS",
            "stream_id": 410108,
            "stream_icon": "https://img.example/rds.png",
            "epg_channel_id": "RDS.ca",
            "category_id": "2",
            "category_name": "Sports",
            "direct_source": "http://upstream.example/live/u/p/410108.ts",
            "guide": {
              "sd_chno": 108,
              "callsign": None,
              "language": "fr",
              "quality_tier": "fhd",
            },
          }
        ],
        "missing_channels": [
          {
            "chno": 334,
            "channel_number": "334",
            "name": "Adult Swim",
            "callsign": "ADSM",
            "status": "failed_validation",
            "reason": "Stream validation failed: HTTP 503",
          }
        ],
      }
    ),
    encoding="utf-8",
  )

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  contract_admin:
    email: "contract@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "xtuser01"
    xtream_password: "xtpass01"
    upstream_username: "up_user"
    upstream_password: "up_pass"
""",
    encoding="utf-8",
  )

  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  xtream_output_dir: "{xt_dir}"
web_server:
  enabled: true
  host: "127.0.0.1"
  port: 0
upstream_xtream:
  server_url: "http://upstream.example"
  stream_format: "ts"
xtream_server:
  enabled: true
""",
    encoding="utf-8",
  )

  cfg = load_config(cfg_path)
  srv = UnifiedServeServer.from_config(cfg)
  assert srv.web_app is not None
  assert srv.web_app.epg_refresher is not None
  snap = srv.web_app.store.get_snapshot()
  srv.web_app.epg_refresher.db.replace_guide_schedules(
    snap=snap,
    programs_by_id={
      "RDS.ca": [
        ProgramItem(
          id="p1",
          channel_id="RDS.ca",
          title="Hockey Canadien",
          sub_title="LNH",
          description="En direct.",
          category="Sports",
          start_timestamp=now_ts - 600,
          stop_timestamp=now_ts + 1800,
          episode_num="S01E02",
          air_date="2026-12-01",
          rating="G",
          is_new=True,
          is_live_airing=True,
        )
      ]
    },
    fetched_at=float(now_ts),
  )
  await srv.start()
  try:
    async with TestHttpClient(
      base_url=f"http://127.0.0.1:{srv.bound_port}", timeout=5.0
    ) as client:
      auth_r = await client.get("/api/auth/status")
      assert auth_r.status_code == 200
      validate_typed_dict_payload(auth_r.json(), AuthStatusResponseDict)

      login_r = await client.post(
        "/api/auth/login",
        json={"email": "contract@example.com", "password": TEST_WEB_PASSWORD},
      )
      assert login_r.status_code == 200

      health_r = await client.get("/api/health")
      assert health_r.status_code == 200
      validate_typed_dict_payload(health_r.json(), HealthApiResponseDict)

      lineup_r = await client.get("/api/lineup")
      assert lineup_r.status_code == 200
      validate_typed_dict_payload(lineup_r.json(), LineupApiResponseDict)
      assert len(lineup_r.json()["missing_channels"]) == 1
      assert lineup_r.json()["missing_channels"][0]["chno"] == 334
      assert "logo_light" in lineup_r.json()["channels"][0]
      lineup_prog = lineup_r.json()["channels"][0]["schedule"][0]
      assert lineup_prog["episode_num"] == "S01E02"
      assert lineup_prog["air_date"] == "2026-12-01"
      assert lineup_prog["rating"] == "G"
      assert lineup_prog["is_new"] is True
      assert lineup_prog["is_live_airing"] is True

      # Missing channels never leak into Xtream get_live_streams.
      xt_streams_r = await client.get(
        "/player_api.php",
        params={
          "username": "xtuser01",
          "password": "xtpass01",
          "action": "get_live_streams",
        },
      )
      assert xt_streams_r.status_code == 200
      assert [s["num"] for s in xt_streams_r.json()] == [1108]

      epg_r = await client.get("/api/epg/1108")
      assert epg_r.status_code == 200
      validate_typed_dict_payload(epg_r.json(), ChannelEpgResponseDict)
      epg_prog = epg_r.json()["programs"][0]
      assert epg_prog["episode_num"] == "S01E02"
      assert epg_prog["air_date"] == "2026-12-01"
      assert epg_prog["rating"] == "G"
      assert epg_prog["is_new"] is True
      assert epg_prog["is_live_airing"] is True

      acct_r = await client.get("/api/account")
      assert acct_r.status_code == 200
      validate_typed_dict_payload(acct_r.json(), AccountInfoResponseDict)
      assert acct_r.json()["is_admin"] is True

      err_log_r = await client.get("/api/admin/logs/error")
      assert err_log_r.status_code == 200
      validate_typed_dict_payload(err_log_r.json(), AdminLogResponseDict)

      aud_log_r = await client.get("/api/admin/logs/audit")
      assert aud_log_r.status_code == 200
      validate_typed_dict_payload(aud_log_r.json(), AdminLogResponseDict)

      admin_st_r = await client.get("/api/admin/status")
      assert admin_st_r.status_code == 200
      validate_typed_dict_payload(admin_st_r.json(), AdminStatusResponseDict)

      with PipelineLock(
        cfg.pipeline_lock_path(), metadata={"phases": ["export"]}
      ):
        admin_sync_r = await client.post("/api/admin/sync", json={})
      assert admin_sync_r.status_code == 409
      validate_typed_dict_payload(
        admin_sync_r.json(), AdminSyncTriggerResponseDict
      )

      logo_theme_r = await client.post(
        "/api/account/logo-theme", json={"logo_theme": "light"}
      )
      assert logo_theme_r.status_code == 200
      validate_typed_dict_payload(logo_theme_r.json(), AccountInfoResponseDict)
      assert logo_theme_r.json()["xtream_logo_theme"] == "light"

      regen_r = await client.post("/api/account/stream-credentials/regenerate")
      assert regen_r.status_code == 200
      validate_typed_dict_payload(regen_r.json(), AccountInfoResponseDict)

      pw_r = await client.post(
        "/api/account/password",
        json={
          "current_password": TEST_WEB_PASSWORD,
          "new_password": "new_contract_password",
        },
      )
      assert pw_r.status_code == 200
      validate_typed_dict_payload(pw_r.json(), PasswordChangeResponseDict)
  finally:
    await srv.stop()

  dummy_sender = DummyEmailSender()
  srv_reset = UnifiedServeServer.from_config(cfg, email_sender=dummy_sender)
  assert srv_reset.web_app is not None
  await srv_reset.start()
  try:
    async with TestHttpClient(
      base_url=f"http://127.0.0.1:{srv_reset.bound_port}", timeout=5.0
    ) as client:
      forgot_r = await client.post(
        "/api/auth/forgot-password", json={"email": "contract@example.com"}
      )
      assert forgot_r.status_code == 200
      validate_typed_dict_payload(forgot_r.json(), ForgotPasswordResponseDict)
      await srv_reset.web_app.wait_background_tasks()
      assert len(dummy_sender.sent) == 1
      _url, tok = _extract_reset_url_and_token(dummy_sender.sent[0])

      reset_r = await client.post(
        "/api/auth/reset-password",
        json={"token": tok, "new_password": "reset_contract_password"},
      )
      assert reset_r.status_code == 200
      validate_typed_dict_payload(reset_r.json(), ResetPasswordResponseDict)
  finally:
    await srv_reset.stop()


def test_missing_channel_optional_id_and_rescan_response_contracts() -> None:
  """Validate optional `channel_id` on MissingChannel and rescan payload."""
  validate_typed_dict_payload(
    {
      "chno": 501,
      "channel_number": "501",
      "name": "Example Channel",
      "callsign": "EXCH",
      "status": "failed_validation",
      "reason": "Offline placeholder stream",
    },
    MissingChannelDict,
  )
  validate_typed_dict_payload(
    {
      "channel_id": "500001",
      "chno": 501,
      "channel_number": "501",
      "name": "Example Channel",
      "callsign": "EXCH",
      "status": "failed_validation",
      "reason": "Offline placeholder stream",
    },
    MissingChannelDict,
  )
  validate_typed_dict_payload(
    {
      "ok": True,
      "channel_id": "500001",
      "started": True,
      "status": "active",
      "probed_streams": 2,
      "probed_ok": 1,
      "probed_failed": 1,
      "previous_stream_id": 100,
      "selected_stream_id": 101,
      "changed": True,
      "message": "Rescanned Example Channel",
    },
    AdminChannelRescanResponseDict,
  )
  validate_typed_dict_payload(
    {
      "ok": True,
      "started": True,
      "message": "Rescanning 2 failed channels (3 streams) in background.",
    },
    AdminSyncTriggerResponseDict,
  )
  with pytest.raises(AssertionError, match="probed_streams"):
    validate_typed_dict_payload(
      {
        "ok": True,
        "channel_id": "500001",
        "started": True,
        "status": "active",
        "probed_streams": "2",
        "probed_ok": 1,
        "probed_failed": 1,
        "previous_stream_id": None,
        "selected_stream_id": 101,
        "changed": True,
        "message": "bad type",
      },
      AdminChannelRescanResponseDict,
    )


def test_admin_account_manager_contracts_positive_and_negative() -> None:
  """Validate Admin Account Manager TypedDicts and reject secret leakage."""
  sample_account = {
    "account_id": "ops",
    "email": "ops@example.com",
    "is_admin": True,
    "is_self": True,
    "can_delete": False,
    "delete_blocked_reason": "Cannot delete your own active account.",
    "can_demote": False,
    "xtream_username": "xtuser01",
    "upstream_username": "up_ops",
    "xtream_lineup": "bell",
    "effective_xtream_lineup": "bell",
    "xtream_logo_theme": None,
    "effective_xtream_logo_theme": "dark",
    "xtream_prefix_channel_numbers": True,
    "effective_xtream_prefix_channel_numbers": True,
    "upstream_status": "Active",
    "upstream_validity": "ok",
    "upstream_exp_date": "1800000000",
    "upstream_is_trial": False,
    "upstream_fetched_at": 1700000000.0,
    "upstream_error": False,
    "active_connections": 0,
    "max_connections": 1,
    "free_slots": 1,
    "bellhop_web_active": 0,
    "validator_active": 0,
    "xtream_redirect_pending": 0,
    "external_active": 0,
    "releasing": False,
    "web_channel": None,
    "web_mode": None,
    "last_login_at": 1700000000,
    "invite_pending": False,
    "invite_sent_at": None,
    "invite_expires_at": None,
    "invite_expired": False,
    "last_xtream_channel": None,
    "last_xtream_at": None,
  }
  sample_invite = {
    "invite_url": "http://127.0.0.1:8080/accept-invite?token=abc",
    "invite_sent_at": 1700000000,
    "invite_expires_at": 1700172800,
    "email_status": "sent",
    "email_error": None,
  }
  validate_typed_dict_payload(sample_account, AdminAccountDict)
  validate_typed_dict_payload(
    {
      "server_timestamp": 1700000000,
      "writable": True,
      "email_configured": True,
      "invite_ttl_sec": 172800,
      "upstream_server_url": "http://provider.example",
      "available_lineups": [],
      "accounts": [sample_account],
    },
    AdminAccountsListResponseDict,
  )
  validate_typed_dict_payload(
    {
      "ok": True,
      "valid": True,
      "duplicate": False,
      "duplicate_account_id": None,
      "status": "Active",
      "validity": "ok",
      "exp_date": "1800000000",
      "is_trial": False,
      "active_connections": 0,
      "max_connections": 2,
      "message": "Valid active account (2 max conn).",
    },
    AdminValidateUpstreamResponseDict,
  )
  validate_typed_dict_payload(
    {"ok": True, "account": sample_account, "invite": sample_invite},
    AdminAccountCreateResponseDict,
  )
  validate_typed_dict_payload(
    {"ok": True, "account": sample_account, "invite": sample_invite},
    AdminAccountResendInviteResponseDict,
  )
  validate_typed_dict_payload(
    {"ok": True, "account": sample_account}, AdminAccountMutationResponseDict
  )
  validate_typed_dict_payload(
    {
      "ok": True,
      "account_id": "ops",
      "field": "xtream_password",
      "value": "secret12",
    },
    AdminAccountRevealResponseDict,
  )
  validate_typed_dict_payload(
    {"ok": True, "account_id": "guest"}, AdminAccountDeleteResponseDict
  )
  validate_typed_dict_payload(
    {
      "ok": False,
      "account_id": "guest",
      "email": "guest@example.com",
      "email_status": "not_configured",
      "message": "SMTP not configured.",
    },
    AdminAccountResetEmailResponseDict,
  )

  # Secret fields must never appear on AdminAccountDict.
  for leaked in ("upstream_password", "xtream_password", "web_password_hash"):
    with pytest.raises(AssertionError):
      validate_typed_dict_payload(
        {**sample_account, leaked: "leaked"}, AdminAccountDict
      )
  with pytest.raises(AssertionError, match="can_delete"):
    validate_typed_dict_payload(
      {**sample_account, "can_delete": "no"}, AdminAccountDict
    )
