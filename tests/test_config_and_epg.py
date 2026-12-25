"""Tests for file-backed config/credentials normalization, manager, and EPG."""

from __future__ import annotations

import gzip
import re
import stat
from pathlib import Path

import pytest
from aiohttp import web

from bellhop.common.accounts import (
  STREAM_CREDENTIAL_ALPHABET,
  STREAM_CREDENTIAL_LENGTH,
  classify_upstream_validity,
  effective_prefix_channel_numbers,
  generate_locked_web_password_hash,
  is_last_admin,
  is_valid_password_hash,
  password_hash_version,
  validate_account_id,
  verify_web_password,
)
from bellhop.config import (
  DEFAULT_SD_BASE_URL,
  AppConfig,
  ConfigManager,
  SchedulesDirectConfig,
  XtreamConfig,
  load_config,
)
from bellhop.epg.db import EpgDatabase
from bellhop.epg.sync import BundleGuideChannel, BundleGuideSnapshot
from bellhop.epg.xmltv import build_passthrough_xmltv_url, verify_epg_endpoint
from tests.conftest import TEST_PASSWORD_HASH, make_test_account
from tests.http_mock import MockHttpServer


def test_file_backed_config_and_credential_auto_normalization(
  tmp_path: Path,
) -> None:
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    """\
# Top-level credential comment should survive
accounts:
  admin:
    # Keep per-account comments intact
    email: "Admin@Example.COM"
    web_password: "plain_web_secret_password"
    # Omit xtream_* so 8-char credentials are auto-generated
    upstream_username: "up_admin"
    upstream_password: "up_admin_secret"
  family:
    email: "family@example.com"
    web_password: "family_web_secret_password"
    # Accept legacy/custom non-8-char Xtream credentials without rewriting
    xtream_username: "LegacyFamily_Player"
    xtream_password: "LegacyPassword!123"
    upstream_username: "up_family"
    upstream_password: "up_family_secret"
    pipeline: true

schedules_direct:
  username: "sd_account"
  password: "sd_secret_password"
""",
    encoding="utf-8",
  )

  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "credentials.yaml"

paths:
  cache_dir: "{tmp_path / "custom_cache"}"
  state_dir: "{tmp_path / "custom_state"}"
  report_path: "{tmp_path / "custom_report.json"}"
  xtream_output_dir: "{tmp_path / "custom_xtream"}"

web_server:
  enabled: true
  host: "0.0.0.0"
  port: 8181
  settle_ms: 220
  session_ttl_hours: 72.0

upstream_xtream:
  server_url: "http://provider.example:8080"
  stream_format: "m3u8"
  request_timeout_sec: 45.0
  refresh_hours: 12.0

xtream_server:
  enabled: true
  host: null
  port: null
  public_host: "tv.home.arpa"
  server_protocol: "https"

pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    postal_code: "H3B1A1"
    exclude_audio: true
    excluded_channels: [1107]
  validation:
    enabled: false
    max_tuner_count: 2
    unchanged:
      min_age_hours: 12.0
      max_age_hours: 48.0
    failed:
      min_age_hours: 2.0
      max_age_hours: 12.0
  epg:
    verify: true
    refresh_hours: 4.0
""",
    encoding="utf-8",
  )

  cfg = load_config(cfg_path)
  assert cfg.xtream.server_url == "http://provider.example:8080"
  assert cfg.xtream.stream_format == "m3u8"
  assert cfg.xtream.cache_ttl_hours == 12.0
  assert cfg.xtream.cache_dir == tmp_path / "custom_cache"

  assert cfg.lineup.lineup_id == "CAN-0000001-X"
  assert cfg.lineup.exclude_audio is True
  assert cfg.lineup.excluded_channels == {1107}
  assert (
    effective_prefix_channel_numbers(cfg.accounts[0].prefix_channel_numbers)
    is True
  )
  assert cfg.lineup.schedules_direct.username == "sd_account"
  assert cfg.lineup.schedules_direct.password == "sd_secret_password"

  assert cfg.state.state_dir == tmp_path / "custom_state"
  assert (
    cfg.state.mapping_path == tmp_path / "custom_state" / "channel_mapping.json"
  )

  assert cfg.validation.enabled is False
  assert cfg.validation.max_tuner_count == 2
  assert cfg.validation.unchanged.min_age_hours == 12.0
  assert cfg.validation.unchanged.max_age_hours == 48.0
  assert cfg.validation.failed.min_age_hours == 2.0
  assert cfg.validation.failed.max_age_hours == 12.0
  assert cfg.epg.verify is True
  assert cfg.epg.refresh_hours == 4.0
  assert cfg.output.report_path == tmp_path / "custom_report.json"
  assert cfg.output.xtream_dir == tmp_path / "custom_xtream"

  assert cfg.serve.web_host == "0.0.0.0"
  assert cfg.serve.web_port == 8181
  assert cfg.serve.xtream_host == "0.0.0.0"
  assert cfg.serve.xtream_port == 8181
  assert cfg.serve.web.trust_proxy_headers is False
  assert cfg.serve.web.trusted_proxy_ips == ["127.0.0.1", "::1"]
  assert cfg.serve.xtream.public_host == "tv.home.arpa"
  assert cfg.serve.xtream.server_protocol == "https"

  assert len(cfg.accounts) == 2
  admin, family = cfg.accounts
  assert admin.account_id == "admin"
  assert admin.email == "admin@example.com"
  assert admin.web_password_hash.startswith("scrypt$")
  assert verify_web_password(
    "plain_web_secret_password", admin.web_password_hash
  )
  assert len(admin.xtream_username) == STREAM_CREDENTIAL_LENGTH
  assert len(admin.xtream_password) == STREAM_CREDENTIAL_LENGTH
  assert all(c in STREAM_CREDENTIAL_ALPHABET for c in admin.xtream_username)
  assert all(c in STREAM_CREDENTIAL_ALPHABET for c in admin.xtream_password)

  # Legacy custom Xtream credentials preserved verbatim
  assert family.xtream_username == "LegacyFamily_Player"
  assert family.xtream_password == "LegacyPassword!123"
  assert cfg.pipeline_account == family
  assert cfg.pipeline_accounts == (family,)

  # On-disk credentials.yaml replaced plaintext web_password with scrypt hash &
  # preserved comments.
  assert stat.S_IMODE(creds_path.stat().st_mode) == 0o600
  saved_creds_text = creds_path.read_text(encoding="utf-8")
  assert "# Top-level credential comment should survive" in saved_creds_text
  assert "# Keep per-account comments intact" in saved_creds_text
  assert "plain_web_secret_password" not in saved_creds_text
  assert "family_web_secret_password" not in saved_creds_text
  assert not re.search(r"^\s*web_password:", saved_creds_text, flags=re.M)

  # ConfigManager redaction hides secrets
  redacted = cfg.to_dict(redact_secrets=True)
  assert redacted["accounts"]["admin"]["web_password_hash"] == "***"
  assert redacted["accounts"]["admin"]["xtream_password"] == "***"
  assert redacted["accounts"]["admin"]["upstream_password"] == "***"

  bad_proxy_cfg = tmp_path / "bad_proxy.yaml"
  bad_proxy_cfg.write_text(
    f'credentials_file: "{creds_path}"\nweb_server:\n  trust_proxy_headers: true\n  trusted_proxy_ips: ["not-an-ip"]\n',
    encoding="utf-8",
  )
  with pytest.raises(ValueError, match="trusted_proxy_ips"):
    load_config(bad_proxy_cfg)


def test_account_collision_checks_fail_fast_without_mutating_credentials(
  tmp_path: Path,
) -> None:
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    'credentials_file: "credentials.yaml"\n', encoding="utf-8"
  )
  creds_path = tmp_path / "credentials.yaml"

  for case_name, bad_creds_yaml, err_pattern in (
    (
      "email",
      """\
accounts:
  one:
    email: "shared@example.com"
    web_password: "secret_one_password"
    xtream_username: "user0001"
    xtream_password: "pass0001"
    upstream_username: "up_one"
    upstream_password: "up_p1"
  two:
    email: "SHARED@example.com"
    web_password: "secret_two_password"
    xtream_username: "user0002"
    xtream_password: "pass0002"
    upstream_username: "up_two"
    upstream_password: "up_p2"
""",
      "email collision",
    ),
    (
      "xtream_username",
      """\
accounts:
  one:
    email: "one@example.com"
    web_password: "secret_one_password"
    xtream_username: "same_xt"
    xtream_password: "pass0001"
    upstream_username: "up_one"
    upstream_password: "up_p1"
  two:
    email: "two@example.com"
    web_password: "secret_two_password"
    xtream_username: "same_xt"
    xtream_password: "pass0002"
    upstream_username: "up_two"
    upstream_password: "up_p2"
""",
      "xtream_username",
    ),
    (
      "upstream_username",
      """\
accounts:
  one:
    email: "one@example.com"
    web_password: "secret_one_password"
    xtream_username: "user0001"
    xtream_password: "pass0001"
    upstream_username: "shared_up"
    upstream_password: "up_p1"
  two:
    email: "two@example.com"
    web_password: "secret_two_password"
    xtream_username: "user0002"
    xtream_password: "pass0002"
    upstream_username: "shared_up"
    upstream_password: "up_p2"
""",
      "upstream_username",
    ),
  ):
    creds_path.write_text(bad_creds_yaml, encoding="utf-8")
    with pytest.raises(ValueError, match=err_pattern):
      load_config(cfg_path)
    # Fail-fast validation must NOT mutate credentials.yaml before erroring
    assert creds_path.read_text(encoding="utf-8") == bad_creds_yaml, case_name

  # Default pipeline selection falls back to first account if none marked
  creds_path.write_text(
    f"""\
accounts:
  first:
    email: "first@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "firstxt1"
    xtream_password: "firstpw1"
    upstream_username: "up_first"
    upstream_password: "up_p1"
  second:
    email: "second@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "secndxt2"
    xtream_password: "secndpw2"
    upstream_username: "up_second"
    upstream_password: "up_p2"
""",
    encoding="utf-8",
  )
  default_pipe_cfg = load_config(cfg_path)
  assert default_pipe_cfg.pipeline_account is not None
  assert default_pipe_cfg.pipeline_account.account_id == "first"


def test_missing_config_or_credentials_raises_file_not_found(
  tmp_path: Path,
) -> None:
  with pytest.raises(FileNotFoundError):
    load_config(tmp_path / "missing_config.yaml")

  cfg_only = tmp_path / "config.yaml"
  cfg_only.write_text(
    'credentials_file: "missing_creds.yaml"\n', encoding="utf-8"
  )
  with pytest.raises(FileNotFoundError):
    load_config(cfg_only)


@pytest.mark.asyncio
async def test_verify_epg_endpoint_plain_gzip_local_and_errors(
  tmp_path: Path,
) -> None:
  # 1. Unconfigured credentials -> skipped=True
  empty_cfg = AppConfig(project_root=tmp_path)
  assert build_passthrough_xmltv_url(empty_cfg) == ""
  skipped_res = await verify_epg_endpoint(empty_cfg)
  assert skipped_res.skipped is True
  assert skipped_res.verified is False

  # 2. Local xmltv_file: missing vs valid gzipped XMLTV
  missing_cfg = AppConfig(project_root=tmp_path)
  missing_cfg.epg.xmltv_file = Path("missing.xml")
  missing_res = await verify_epg_endpoint(missing_cfg)
  assert missing_res.verified is False
  assert "not found" in (missing_res.error or "")

  gz_xml = tmp_path / "guide.xml.gz"
  gz_xml.write_bytes(gzip.compress(b'<?xml version="1.0"?><tv></tv>'))
  gz_cfg = AppConfig(project_root=tmp_path)
  gz_cfg.epg.xmltv_file = gz_xml
  gz_res = await verify_epg_endpoint(gz_cfg)
  assert gz_res.verified is True
  assert gz_res.format_detected == "xmltv_gzip"

  # 3. Remote streaming probe: gzipped XMLTV, non-XML HTML body, and HTTP 503
  mode = {"kind": "gzip"}

  def mock_epg(_req: web.Request) -> web.Response:
    if mode["kind"] == "gzip":
      return web.Response(
        status=200,
        headers={"Content-Type": "application/gzip"},
        body=gzip.compress(
          b'<?xml version="1.0"?><tv generator-info-name="test"></tv>'
        ),
      )
    if mode["kind"] == "html":
      return web.Response(
        status=200,
        content_type="text/html",
        text="<html>Denied</html>",
      )
    return web.Response(status=503, text="Service Unavailable")

  remote_cfg = AppConfig(
    project_root=tmp_path,
    accounts=(
      make_test_account(upstream_username="u", upstream_password="secret"),
    ),
    xtream=XtreamConfig(server_url="http://epg.example"),
  )
  assert build_passthrough_xmltv_url(remote_cfg, redact_secret=True) == (
    "http://epg.example/xmltv.php?username=u&password=***"
  )

  async with MockHttpServer(mock_epg) as mock, mock.new_session() as client:
    ok_gz = await verify_epg_endpoint(remote_cfg, client=client)
    assert ok_gz.verified is True
    assert ok_gz.format_detected == "xmltv_gzip"
    assert "***" in ok_gz.to_dict()["url"]

    mode["kind"] = "html"
    bad_body = await verify_epg_endpoint(remote_cfg, client=client)
    assert bad_body.verified is False
    assert "not valid XMLTV" in (bad_body.error or "")

    mode["kind"] = "503"
    bad_status = await verify_epg_endpoint(remote_cfg, client=client)
    assert bad_status.verified is False
    assert bad_status.status_code == 503


def test_config_manager_caching_and_self_service_account_mutations(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
) -> None:
  """Verify ConfigManager mtime cache, password updates, & cred rotation."""
  from bellhop.config.load import _load_yaml_dict

  assert DEFAULT_SD_BASE_URL.startswith("https://")
  assert not hasattr(SchedulesDirectConfig(), "base_url")

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
# Preserve account comments across password changes & rotations
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicex01"
    xtream_password: "alicep01"
    upstream_username: "up_alice"
    upstream_password: "up_p1"
  bob:
    email: "bob@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "bobxt002"
    xtream_password: "bobpw002"
    upstream_username: "up_bob"
    upstream_password: "up_p2"
""",
    encoding="utf-8",
  )

  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    """\
credentials_file: "credentials.yaml"
upstream_xtream:
  server_url: "http://panel.example:8080"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    refresh_days: 30
""",
    encoding="utf-8",
  )

  parse_calls = {"n": 0}
  orig_loader = _load_yaml_dict

  def _counting_loader(path: Path) -> dict[str, object]:
    parse_calls["n"] += 1
    return orig_loader(path)

  monkeypatch.setattr(
    "bellhop.config.manager._load_yaml_dict", _counting_loader
  )
  mgr = ConfigManager(cfg_path)

  first_cfg = mgr.get()
  second_cfg = mgr.get()
  assert first_cfg is second_cfg
  assert parse_calls["n"] == 1

  # Modifying config.yaml invalidates cache once.
  cfg_path.write_text(
    cfg_path.read_text(encoding="utf-8").replace(
      "refresh_days: 30", "refresh_days: 14"
    )
    + "# cache bump\n",
    encoding="utf-8",
  )
  reloaded_cfg = mgr.get()
  assert reloaded_cfg.lineup.refresh_days == 14.0
  assert parse_calls["n"] == 2

  # Password change checks current password & length cleanly.
  with pytest.raises(PermissionError):
    mgr.change_account_web_password(
      "alice", "wrong_current_password", "brand_new_pass_1"
    )
  with pytest.raises(ValueError):
    mgr.change_account_web_password("alice", "test_web_password", "short")
  with pytest.raises(KeyError):
    mgr.change_account_web_password(
      "unknown", "test_web_password", "brand_new_pass_1"
    )

  updated_pw_acct = mgr.change_account_web_password(
    "alice", "test_web_password", "brand_new_pass_1"
  )
  assert verify_web_password(
    "brand_new_pass_1", updated_pw_acct.web_password_hash
  )
  assert not verify_web_password(
    "test_web_password", updated_pw_acct.web_password_hash
  )

  # Regenerate rotates BOTH xtream_username and xtream_password to
  # 8-char [a-z0-9].
  rotated = mgr.regenerate_account_stream_credentials("alice")
  assert rotated.xtream_username != "alicex01"
  assert rotated.xtream_password != "alicep01"
  assert rotated.xtream_username != "bobxt002"
  assert len(rotated.xtream_username) == STREAM_CREDENTIAL_LENGTH
  assert len(rotated.xtream_password) == STREAM_CREDENTIAL_LENGTH
  assert all(c in STREAM_CREDENTIAL_ALPHABET for c in rotated.xtream_username)
  assert all(c in STREAM_CREDENTIAL_ALPHABET for c in rotated.xtream_password)

  # Reloaded disk file retains comments and updated credentials/hashes.
  creds_disk = creds_path.read_text(encoding="utf-8")
  assert "# Preserve account comments across password changes" in creds_disk
  reloaded_after = load_config(cfg_path, persist_credential_updates=False)
  assert reloaded_after.account_by_id("alice") == rotated
  assert stat.S_IMODE(creds_path.stat().st_mode) == 0o600


def test_docker_template_unknown_collapse_sd_dupes_and_channel_prefix(
  tmp_path: Path,
) -> None:
  """Verify `docker/` templates, `collapse_sd_dupes`, & prefix setting."""
  repo_root = Path(__file__).resolve().parents[1]
  docker_cfg_src = (repo_root / "docker" / "config.docker.yaml").read_text(
    encoding="utf-8"
  )
  docker_creds_src = (
    repo_root / "docker" / "credentials.docker.yaml"
  ).read_text(encoding="utf-8")

  cfg_copy = tmp_path / "config.yaml"
  creds_copy = tmp_path / "credentials.yaml"
  creds_copy.write_text(docker_creds_src, encoding="utf-8")
  cfg_copy.write_text(
    docker_cfg_src.replace(
      'credentials_file: "/config/credentials.yaml"',
      f'credentials_file: "{creds_copy}"',
    ),
    encoding="utf-8",
  )
  docker_cfg = load_config(cfg_copy)
  assert docker_cfg.xtream.stream_format == "ts"
  assert docker_cfg.strict is False
  assert docker_cfg.config_warnings == ()
  assert len(docker_cfg.accounts) == 1
  assert docker_cfg.accounts[0].email == "admin@example.com"
  assert docker_cfg.accounts[0].prefix_channel_numbers is None
  assert (
    effective_prefix_channel_numbers(
      docker_cfg.accounts[0].prefix_channel_numbers
    )
    is True
  )

  # Legacy `collapse_sd_dupes` warns in lenient mode and fails under `strict`.
  legacy_cfg_path = tmp_path / "legacy_collapse.yaml"
  legacy_cfg_path.write_text(
    f"""\
credentials_file: "{creds_copy}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    collapse_sd_dupes: false
""",
    encoding="utf-8",
  )
  warn_cfg = load_config(legacy_cfg_path, persist_credential_updates=False)
  assert any("collapse_sd_dupes" in w for w in warn_cfg.config_warnings)

  strict_cfg_path = tmp_path / "strict_collapse.yaml"
  strict_cfg_path.write_text(
    f"""\
credentials_file: "{creds_copy}"
strict: true
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    collapse_sd_dupes: true
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError, match="collapse_sd_dupes"):
    load_config(strict_cfg_path, persist_credential_updates=False)

  # Per-account `prefix_channel_numbers` parsing, validation, and ConfigManager.
  pref_creds = tmp_path / "pref_creds.yaml"
  pref_creds.write_text(
    f"""\
# Header comment preserved
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "user1111"
    xtream_password: "pass2222"
    upstream_username: "up_admin"
    upstream_password: "up_secret"
    prefix_channel_numbers: false
""",
    encoding="utf-8",
  )
  pref_cfg_path = tmp_path / "pref_cfg.yaml"
  pref_cfg_path.write_text(
    f"""\
credentials_file: "{pref_creds}"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
""",
    encoding="utf-8",
  )
  mgr = ConfigManager(pref_cfg_path)
  assert mgr.get().accounts[0].prefix_channel_numbers is False
  assert (
    effective_prefix_channel_numbers(
      mgr.get().accounts[0].prefix_channel_numbers
    )
    is False
  )

  updated_true = mgr.set_account_prefix_channel_numbers("admin", True)
  assert updated_true.prefix_channel_numbers is True
  assert load_config(pref_cfg_path).accounts[0].prefix_channel_numbers is True

  cleared = mgr.set_account_prefix_channel_numbers("admin", None)
  assert cleared.prefix_channel_numbers is None
  assert (
    effective_prefix_channel_numbers(
      load_config(pref_cfg_path).accounts[0].prefix_channel_numbers
    )
    is True
  )
  assert "# Header comment preserved" in pref_creds.read_text(encoding="utf-8")

  bad_creds = tmp_path / "bad_pref_creds.yaml"
  bad_creds.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    prefix_channel_numbers: "not_a_bool"
""",
    encoding="utf-8",
  )
  bad_cfg = tmp_path / "bad_pref_cfg.yaml"
  bad_cfg.write_text(
    f'credentials_file: "{bad_creds}"\npipeline:\n  lineup:\n    lineup_id: "CAN-0000001-X"\n',
    encoding="utf-8",
  )
  with pytest.raises(ValueError, match="prefix_channel_numbers"):
    load_config(bad_cfg, persist_credential_updates=False)


def test_xtream_server_public_host_and_port_validation(
  tmp_path: Path,
) -> None:
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u"
    upstream_password: "p"
""",
    encoding="utf-8",
  )

  good_cfg = tmp_path / "good_xtream.yaml"
  good_cfg.write_text(
    """\
credentials_file: "credentials.yaml"
xtream_server:
  public_host: "tv.example.com"
  public_port: 443
  server_protocol: "https"
""",
    encoding="utf-8",
  )
  loaded = load_config(good_cfg, persist_credential_updates=False)
  assert loaded.serve.xtream.public_host == "tv.example.com"
  assert loaded.serve.xtream.public_port == 443
  assert loaded.serve.xtream.server_protocol == "https"

  for bad_xtream_block in (
    '  public_host: "https://tv.example.com"\n  server_protocol: "https"\n',
    '  public_host: "tv.example.com:8443"\n',
    '  server_protocol: "ftp"\n',
    "  public_port: 0\n",
    "  public_port: 70000\n",
    "  public_port: true\n",
    '  public_port: "not-an-int"\n',
  ):
    bad_cfg = tmp_path / "bad_xtream.yaml"
    bad_cfg.write_text(
      f'credentials_file: "credentials.yaml"\nxtream_server:\n{bad_xtream_block}',
      encoding="utf-8",
    )
    with pytest.raises(ValueError):
      load_config(bad_cfg, persist_credential_updates=False)


def test_upstream_xtream_include_files_and_reject_inline(
  tmp_path: Path,
) -> None:
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u"
    upstream_password: "p"
""",
    encoding="utf-8",
  )

  prep_path = tmp_path / "sample_iptv_preprocess.yaml"
  prep_path.write_text(
    'name: "sample_iptv"\nversion: 2\nrules: []\n', encoding="utf-8"
  )
  ov_path = tmp_path / "sample_iptv_overrides.yaml"
  ov_path.write_text(
    'version: 1\nplaylist: "sample_iptv"\noverrides: []\n', encoding="utf-8"
  )

  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    """\
credentials_file: "credentials.yaml"
upstream_xtream:
  name: "sample_iptv"
  server_url: "http://provider.example:8080"
  preprocess_file: "sample_iptv_preprocess.yaml"
  overrides_file: "sample_iptv_overrides.yaml"
""",
    encoding="utf-8",
  )

  loaded = load_config(cfg_path, persist_credential_updates=False)
  assert loaded.xtream.name == "sample_iptv"
  assert loaded.xtream.preprocess_file == Path("sample_iptv_preprocess.yaml")
  assert loaded.xtream.overrides_file == Path("sample_iptv_overrides.yaml")
  assert loaded.resolve_path(loaded.xtream.preprocess_file) == prep_path
  assert loaded.resolve_path(loaded.xtream.overrides_file) == ov_path
  redacted_xt = loaded.to_dict(redact_secrets=True)["xtream"]
  assert redacted_xt["name"] == "sample_iptv"
  assert redacted_xt["preprocess_file"] == "sample_iptv_preprocess.yaml"
  assert redacted_xt["overrides_file"] == "sample_iptv_overrides.yaml"

  for bad_block in (
    "  preprocess:\n    version: 2\n",
    "  preprocessor:\n    rules: []\n",
    "  overrides:\n    - id: x\n",
    "  preprocess_file: [1, 2]\n",
    "  overrides_file: true\n",
  ):
    bad_cfg = tmp_path / "bad_inline.yaml"
    bad_cfg.write_text(
      f'credentials_file: "credentials.yaml"\nupstream_xtream:\n  server_url: "http://provider.example:8080"\n{bad_block}',
      encoding="utf-8",
    )
    with pytest.raises(ValueError):
      load_config(bad_cfg, persist_credential_updates=False)


def test_schedules_direct_overrides_file_and_reject_inline(
  tmp_path: Path,
) -> None:
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "u"
    upstream_password: "p"
""",
    encoding="utf-8",
  )

  sd_ov_path = tmp_path / "sd_overrides.yaml"
  sd_ov_path.write_text(
    'version: 1\nsource: "schedules_direct"\noverrides: []\n',
    encoding="utf-8",
  )

  multi_cfg = tmp_path / "multi.yaml"
  multi_cfg.write_text(
    """\
credentials_file: "credentials.yaml"
pipeline:
  default_lineup: "bell_fibe"
  schedules_direct:
    auto_add_lineup: true
    overrides_file: "sd_overrides.yaml"
  lineups:
    bell_fibe:
      lineup_id: "CAN-0000001-X"
    directv:
      lineup_id: "USA-NY10001-X"
""",
    encoding="utf-8",
  )

  loaded_multi = load_config(multi_cfg, persist_credential_updates=False)
  assert loaded_multi.lineups[
    "bell_fibe"
  ].schedules_direct.overrides_file == Path("sd_overrides.yaml")
  assert loaded_multi.lineups[
    "directv"
  ].schedules_direct.overrides_file == Path("sd_overrides.yaml")
  assert (
    loaded_multi.resolve_path(
      loaded_multi.lineups["bell_fibe"].schedules_direct.overrides_file
    )
    == sd_ov_path
  )
  redacted_multi = loaded_multi.to_dict(redact_secrets=True)
  assert (
    redacted_multi["lineups"]["bell_fibe"]["schedules_direct"]["overrides_file"]
    == "sd_overrides.yaml"
  )

  single_cfg = tmp_path / "single.yaml"
  single_cfg.write_text(
    """\
credentials_file: "credentials.yaml"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    schedules_direct:
      overrides_file: "sd_overrides.yaml"
""",
    encoding="utf-8",
  )
  loaded_single = load_config(single_cfg, persist_credential_updates=False)
  assert loaded_single.lineup.schedules_direct.overrides_file == Path(
    "sd_overrides.yaml"
  )

  bad_multi = tmp_path / "bad_multi_inline.yaml"
  bad_multi.write_text(
    """\
credentials_file: "credentials.yaml"
pipeline:
  schedules_direct:
    overrides:
      - id: x
  lineups:
    bell_fibe:
      lineup_id: "CAN-0000001-X"
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError):
    load_config(bad_multi, persist_credential_updates=False)

  bad_single = tmp_path / "bad_single_type.yaml"
  bad_single.write_text(
    """\
credentials_file: "credentials.yaml"
pipeline:
  lineup:
    schedules_direct:
      overrides_file: 123
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError):
    load_config(bad_single, persist_credential_updates=False)


def test_unknown_config_options_warn_and_strict_fails(
  tmp_path: Path,
  caplog: pytest.LogCaptureFixture,
) -> None:
  """Verify unknown config keys warn when lenient and fail under strict."""
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    upstream_username: "up_admin"
    upstream_password: "up_password"
""",
    encoding="utf-8",
  )

  lenient_cfg = tmp_path / "lenient.yaml"
  lenient_cfg.write_text(
    """\
credentials_file: "credentials.yaml"
strict: false
legacy_top_option: 42
pipeline:
  pinned_streams: {"58646": 7001}
  matching:
    upgrade_hysteresis_score: 5.0
  lineup:
    lineup_id: "CAN-0000001-X"
    pinned_streams: {1108: 410108}
    numbering_mode: "both"
    backend: "yaml"
""",
    encoding="utf-8",
  )
  with caplog.at_level("WARNING"):
    loaded = load_config(lenient_cfg, persist_credential_updates=False)

  assert any("legacy_top_option" in w for w in loaded.config_warnings)
  assert any("pipeline.pinned_streams" in w for w in loaded.config_warnings)
  assert any("pipeline.matching" in w for w in loaded.config_warnings)
  assert any(
    "pipeline.lineup.pinned_streams" in w for w in loaded.config_warnings
  )
  assert any(
    "pipeline.lineup.numbering_mode" in w for w in loaded.config_warnings
  )
  assert any("pipeline.lineup.backend" in w for w in loaded.config_warnings)
  assert any("Unknown config option" in rec.message for rec in caplog.records)

  strict_cfg = tmp_path / "strict.yaml"
  strict_cfg.write_text(
    """\
credentials_file: "credentials.yaml"
strict: true
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    numbering_mode: "hd"
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError, match="numbering_mode"):
    load_config(strict_cfg, persist_credential_updates=False)

  strict_pin_cfg = tmp_path / "strict_pin.yaml"
  strict_pin_cfg.write_text(
    """\
credentials_file: "credentials.yaml"
strict: true
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
    pinned_streams: {1108: 410108}
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError, match="pinned_streams"):
    load_config(strict_pin_cfg, persist_credential_updates=False)


def test_logo_config_account_theme_and_xmltv_logo_resolver(
  tmp_path: Path,
) -> None:
  """Verify `pipeline.logos`, `accounts.*.logo_theme`, & XMLTV icon hook."""
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  admin:
    email: "admin@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    logo_theme: "LIGHT"
    upstream_username: "up_admin"
    upstream_password: "up_password"
""",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    """\
credentials_file: "credentials.yaml"
strict: true
paths:
  cache_dir: "cache"
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  logos:
    enabled: true
    refresh_days: 14.0
    max_dimension: 256
    svg_rasterize: false
""",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path, persist_credential_updates=False)
  assert cfg.logos.refresh_days == 14.0
  assert cfg.logos.max_dimension == 256
  assert cfg.logos.svg_rasterize is False
  assert cfg.accounts[0].logo_theme == "light"
  assert cfg.logos_dir() == (tmp_path / "cache" / "logos").resolve()

  mgr = ConfigManager(cfg_path)
  assert mgr.set_account_logo_theme("admin", "dark").logo_theme == "dark"
  assert mgr.set_account_logo_theme("admin", None).logo_theme is None
  with pytest.raises(ValueError, match="logo_theme"):
    mgr.set_account_logo_theme("admin", "sepia")

  bad_strict = tmp_path / "bad_strict.yaml"
  bad_strict.write_text(
    """\
credentials_file: "credentials.yaml"
strict: true
pipeline:
  lineup:
    lineup_id: "CAN-0000001-X"
  logos:
    unknown_logo_flag: true
""",
    encoding="utf-8",
  )
  with pytest.raises(ValueError, match="unknown_logo_flag"):
    load_config(bad_strict, persist_credential_updates=False)

  db = EpgDatabase(tmp_path / "epg.sqlite3")
  try:
    ch = BundleGuideChannel(
      chno=1101,
      sd_chno=101,
      name="RDI",
      callsign="RDI",
      logo="/logos/dark111111111111.png",
      logo_light="/logos/light22222222222.png",
      language="fr",
      epg_channel_id="ICIRDI.ca",
      channel_id="10101",
    )
    snap = BundleGuideSnapshot(
      lineup_id="CAN-0000001-X",
      provider="Bell",
      market="MTL",
      postal_prefix="H3B",
      xmltv_url="",
      channels=[ch],
    )
    xml_light = b"".join(
      db.iter_xmltv_chunks(
        snap,
        logo_resolver=lambda c: getattr(c, "logo_light", "") or c.logo,
      )
    ).decode("utf-8")
    assert '<icon src="/logos/light22222222222.png"/>' in xml_light
  finally:
    db.close()


def test_validation_failed_max_age_default_is_22_hours(tmp_path: Path) -> None:
  """Omitting `pipeline.validation.failed.max_age_hours` defaults to 22.0."""
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    "accounts:\n"
    "  primary:\n"
    "    email: 'admin@example.com'\n"
    "    web_password: 'pw_example_value'\n"
    "    upstream_username: 'u1'\n"
    "    upstream_password: 'p1'\n"
    "    pipeline: true\n",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f'credentials_file: "{creds_path}"\n'
    "pipeline:\n"
    "  lineup:\n"
    "    lineup_id: 'CAN-0000001-X'\n"
    "  validation:\n"
    "    enabled: true\n",
    encoding="utf-8",
  )
  cfg = load_config(cfg_path, persist_credential_updates=False)
  assert cfg.validation.failed.min_age_hours == 1.0
  assert cfg.validation.failed.max_age_hours == 22.0


def test_account_id_locked_hash_and_upstream_validity_classification() -> None:
  """Validate account slug rules, locked hashes, and upstream health buckets."""
  assert validate_account_id("viewer-1") == "viewer-1"
  assert validate_account_id(" Alice_2 ") == "alice_2"
  for bad in ("", "   ", "bad slug", "_leading", "a" * 65, "validate-upstream"):
    with pytest.raises(ValueError):
      validate_account_id(bad)

  h1 = generate_locked_web_password_hash()
  h2 = generate_locked_web_password_hash()
  assert is_valid_password_hash(h1)
  assert is_valid_password_hash(h2)
  assert h1 != h2
  assert not verify_web_password("password123", h1)

  now = 1_800_000_000
  assert (
    classify_upstream_validity(
      status="Active",
      exp_date=str(now + 30 * 86400),
      upstream_error=False,
      now_ts=now,
    )
    == "ok"
  )
  assert (
    classify_upstream_validity(
      status="Active",
      exp_date=str(now + 7 * 86400),
      upstream_error=False,
      now_ts=now,
    )
    == "expiring_soon"
  )
  assert (
    classify_upstream_validity(
      status="Active",
      exp_date=str(now - 10),
      upstream_error=False,
      now_ts=now,
    )
    == "expired"
  )
  assert (
    classify_upstream_validity(
      status="Expired",
      exp_date=str(now + 30 * 86400),
      upstream_error=False,
      now_ts=now,
    )
    == "expired"
  )
  assert (
    classify_upstream_validity(
      status="Invalid",
      exp_date=None,
      upstream_error=False,
      now_ts=now,
    )
    == "invalid"
  )
  assert (
    classify_upstream_validity(
      status="Invalid",
      exp_date=None,
      upstream_error=True,
      now_ts=now,
    )
    == "invalid"
  )
  assert (
    classify_upstream_validity(
      status="Banned",
      exp_date=None,
      upstream_error=False,
      now_ts=now,
    )
    == "invalid"
  )
  assert (
    classify_upstream_validity(
      status="Active",
      exp_date=None,
      upstream_error=True,
      now_ts=now,
    )
    == "unreachable"
  )
  assert (
    classify_upstream_validity(
      status="Unknown",
      exp_date=None,
      upstream_error=False,
      now_ts=now,
    )
    == "unknown"
  )


def test_config_manager_account_crud_and_guards(tmp_path: Path) -> None:
  """Verify ConfigManager account create/update/rotate/delete and guards."""
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    "accounts:\n"
    "  admin:\n"
    "    email: 'admin@example.com'\n"
    f"    web_password_hash: '{TEST_PASSWORD_HASH}'\n"
    "    xtream_username: 'admuser1'\n"
    "    xtream_password: 'admpass1'\n"
    "    upstream_username: 'up_admin'\n"
    "    upstream_password: 'up_admin_pw'\n"
    "    pipeline: true\n"
    "  viewer:\n"
    "    email: 'viewer@example.com'\n"
    f"    web_password_hash: '{TEST_PASSWORD_HASH}'\n"
    "    xtream_username: 'vwruser1'\n"
    "    xtream_password: 'vwrpass1'\n"
    "    upstream_username: 'up_viewer'\n"
    "    upstream_password: 'up_viewer_pw'\n"
    "    pipeline: false\n",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f'credentials_file: "{creds_path}"\n'
    "pipeline:\n"
    "  default_lineup: bell\n"
    "  lineups:\n"
    "    bell:\n"
    "      lineup_id: 'CAN-0000001-X'\n"
    "    vid:\n"
    "      lineup_id: 'CAN-0000002-X'\n",
    encoding="utf-8",
  )
  mgr = ConfigManager(cfg_path)

  # Create valid account with auto-generated 8-char Xtream creds & locked hash.
  created = mgr.create_account(
    account_id="Guest_1",
    email="Guest@Example.COM",
    upstream_username="up_guest",
    upstream_password="up_guest_pw",
    lineup_id="vid",
    logo_theme="light",
    prefix_channel_numbers=False,
  )
  assert created.account_id == "guest_1"
  assert created.email == "guest@example.com"
  assert created.lineup_id == "vid"
  assert created.logo_theme == "light"
  assert created.prefix_channel_numbers is False
  assert created.pipeline is False
  assert len(created.xtream_username) == STREAM_CREDENTIAL_LENGTH
  assert len(created.xtream_password) == STREAM_CREDENTIAL_LENGTH
  assert set(created.xtream_username) <= set(STREAM_CREDENTIAL_ALPHABET)
  assert set(created.xtream_password) <= set(STREAM_CREDENTIAL_ALPHABET)
  assert is_valid_password_hash(created.web_password_hash)

  # Reject reserved id, duplicate email/upstream, and unknown lineup.
  with pytest.raises(ValueError, match="reserved"):
    mgr.create_account(
      account_id="validate-upstream",
      email="other@example.com",
      upstream_username="up_other",
      upstream_password="pw",
    )
  with pytest.raises(ValueError, match="collision"):
    mgr.create_account(
      account_id="dup_email",
      email="guest@example.com",
      upstream_username="up_other",
      upstream_password="pw",
    )
  with pytest.raises(ValueError, match="collision"):
    mgr.create_account(
      account_id="dup_up",
      email="other@example.com",
      upstream_username="up_guest",
      upstream_password="pw",
    )
  with pytest.raises(ValueError, match="Unknown lineup"):
    mgr.create_account(
      account_id="bad_lu",
      email="other@example.com",
      upstream_username="up_other",
      upstream_password="pw",
      lineup_id="nope",
    )

  # Blank / None password retains existing secret with upstream_changed=False.
  updated, changed = mgr.update_account(
    "guest_1",
    upstream_password="",
    lineup_id=None,
    logo_theme=None,
    prefix_channel_numbers=None,
  )
  assert changed is False
  assert updated.upstream_password == "up_guest_pw"
  assert updated.lineup_id is None
  assert updated.logo_theme is None
  assert updated.prefix_channel_numbers is None

  # Updating upstream_username or password sets upstream_changed=True.
  updated2, changed2 = mgr.update_account(
    "guest_1", upstream_username="up_guest_2"
  )
  assert changed2 is True
  assert updated2.upstream_username == "up_guest_2"
  assert updated2.upstream_password == "up_guest_pw"

  # Last-admin demotion guard; promote viewer first to allow demoting admin.
  with pytest.raises(ValueError, match="last admin"):
    mgr.update_account("admin", pipeline=False)
  with pytest.raises(ValueError, match="collision"):
    mgr.update_account("guest_1", email="admin@example.com")
  mgr.update_account("viewer", pipeline=True)
  mgr.update_account("admin", pipeline=False)
  mgr.update_account("admin", pipeline=True)
  mgr.update_account("viewer", pipeline=False)

  # Rotate invite lock password changes hash version.
  prev_ver = password_hash_version(updated2.web_password_hash)
  rotated = mgr.rotate_invite_lock_password("guest_1")
  assert is_valid_password_hash(rotated.web_password_hash)
  assert password_hash_version(rotated.web_password_hash) != prev_ver

  # Delete guards: self, last admin, then valid deletion & last account.
  with pytest.raises(ValueError, match="own active account"):
    mgr.delete_account("admin", acting_account_id="admin")
  with pytest.raises(ValueError, match="last admin"):
    mgr.delete_account("admin", acting_account_id="viewer")

  deleted = mgr.delete_account("guest_1", acting_account_id="admin")
  assert deleted.account_id == "guest_1"
  reloaded = load_config(cfg_path, persist_credential_updates=False)
  assert reloaded.account_by_id("guest_1") is None

  mgr.delete_account("viewer", acting_account_id="admin")
  with pytest.raises(ValueError, match="last remaining account"):
    mgr.delete_account("admin")


def test_config_manager_implicit_admin_cas_and_field_edge_cases(
  tmp_path: Path,
) -> None:
  """Cover implicit-admin preservation, CAS mismatch, and update edge cases."""
  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    "accounts:\n"
    "  first:\n"
    "    email: 'first@example.com'\n"
    f"    web_password_hash: '{TEST_PASSWORD_HASH}'\n"
    "    xtream_username: 'fstuser1'\n"
    "    xtream_password: 'fstpass1'\n"
    "    upstream_username: 'up_first'\n"
    "    upstream_password: 'up_first_pw'\n"
    "    pipeline: false\n"
    "  second:\n"
    "    email: 'second@example.com'\n"
    f"    web_password_hash: '{TEST_PASSWORD_HASH}'\n"
    "    xtream_username: 'secuser1'\n"
    "    xtream_password: 'secpass1'\n"
    "    upstream_username: 'up_second'\n"
    "    upstream_password: 'up_second_pw'\n"
    "    pipeline: false\n",
    encoding="utf-8",
  )
  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f'credentials_file: "{creds_path}"\n'
    "pipeline:\n"
    "  default_lineup: bell\n"
    "  lineups:\n"
    "    bell:\n"
    "      lineup_id: 'CAN-0000001-X'\n"
    "    vid:\n"
    "      lineup_id: 'CAN-0000002-X'\n",
    encoding="utf-8",
  )
  mgr = ConfigManager(cfg_path)
  initial_cfg = mgr.get()
  assert is_last_admin(initial_cfg.accounts[0], initial_cfg.accounts) is True
  assert is_last_admin(initial_cfg.accounts[1], initial_cfg.accounts) is False

  # Implicit first-account admin can edit unrelated fields w/ pipeline unset.
  upd_first, changed = mgr.update_account(
    "first",
    logo_theme="light",
    lineup_id="vid",
    prefix_channel_numbers=True,
  )
  assert changed is False
  assert upd_first.logo_theme == "light"
  assert upd_first.lineup_id == "vid"
  assert upd_first.prefix_channel_numbers is True

  # Explicit password-only upstream change returns upstream_changed=True.
  upd_pw, pw_changed = mgr.update_account(
    "second", upstream_password="up_second_pw_new"
  )
  assert pw_changed is True
  assert upd_pw.upstream_password == "up_second_pw_new"

  # Invalid field types raise ValueError cleanly.
  for bad_kwargs in (
    {"email": 123},
    {"upstream_username": 123},
    {"upstream_password": 123},
    {"pipeline": "yes"},
    {"lineup_id": 123},
    {"logo_theme": 123},
  ):
    with pytest.raises(ValueError):
      mgr.update_account("second", **bad_kwargs)

  # Creating an explicit pipeline=True account materializes it on first.
  created = mgr.create_account(
    account_id="third",
    email="third@example.com",
    upstream_username="up_third",
    upstream_password="up_third_pw",
    pipeline=True,
  )
  assert created.pipeline is True
  reloaded = mgr.get()
  first_after = reloaded.account_by_id("first")
  assert first_after is not None and first_after.pipeline is True

  # CAS mismatch on rotate_invite_lock_password raises RuntimeError.
  with pytest.raises(RuntimeError, match="concurrently"):
    mgr.rotate_invite_lock_password("third", expected_old_hash="stale$hash")

  # Promoting while no explicit admin exists also materializes accounts[0].
  creds_path.write_text(
    creds_path.read_text(encoding="utf-8").replace(
      "pipeline: true", "pipeline: false"
    ),
    encoding="utf-8",
  )
  mgr.get(force_reload=True)
  mgr.update_account("second", pipeline=True)
  reloaded2 = mgr.get()
  first_after2 = reloaded2.account_by_id("first")
  assert first_after2 is not None and first_after2.pipeline is True
