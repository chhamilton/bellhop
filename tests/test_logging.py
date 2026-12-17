"""Tests for 3-stream logging, logrotate SIGHUP reopen, and fail2ban rules."""

from __future__ import annotations

import argparse
import asyncio
import configparser
import logging
import os
import re
import signal
import stat
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest

from bellhop.cli import _resolve_effective_logging, build_parser
from bellhop.common.http_utils import (
  _parse_ip_addr,
  _redact_query_string,
  _redact_request_path,
  _sanitize_user_agent,
  redact_url_secrets,
)
from bellhop.common.logging_utils import (
  ACCESS_LOGGER_NAME,
  AUDIT_LOGGER_NAME,
  DEFAULT_LOG_TAIL_BYTES,
  LOG_STREAM_NAMES,
  MIN_LOG_TAIL_BYTES,
  LoggingConfig,
  LogSnapshot,
  MemoryLogRingHandler,
  ReopenableFileHandler,
  canonicalize_log_ip,
  emit_audit_event,
  get_active_log_ring,
  inspect_log_stream,
  inspect_log_streams,
  read_log_file_tail,
  read_log_snapshot,
  setup_logging,
)
from bellhop.config import AppConfig, load_config
from bellhop.serve import UnifiedServeServer
from bellhop.web.server import RESET_REQUEST_IP_MAX
from tests.conftest import (
  TEST_PASSWORD_HASH,
  TEST_WEB_PASSWORD,
  make_test_account,
  write_minimal_xtream_export,
)
from tests.http_mock import TestHttpClient

REPO_ROOT = Path(__file__).resolve().parent.parent


def _write_serve_config(
  tmp_path: Path,
  *,
  level: str = "info",
  access_verbosity: str = "normal",
  audit_verbosity: str = "failures",
  error_dest: str = "file",
  access_dest: str = "file",
  audit_dest: str = "file",
) -> tuple[Path, Path]:
  """Create minimal config.yaml, credentials.yaml, and Xtream export bundle."""
  xt_dir = tmp_path / "output" / "xtream"
  log_dir = tmp_path / "logs"
  write_minimal_xtream_export(xt_dir)

  creds_path = tmp_path / "credentials.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicext1"
    xtream_password: "alicep11"
    upstream_username: "up_alice"
    upstream_password: "up_alice_pass"
    pipeline: true
email:
  username: "bellhop@example.com"
  password: "app-password-secret"
""",
    encoding="utf-8",
  )

  cfg_path = tmp_path / "config.yaml"
  cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  cache_dir: "{tmp_path / "cache"}"
  state_dir: "{tmp_path / "state"}"
  log_dir: "{log_dir}"
  xtream_output_dir: "{xt_dir}"
web_server:
  enabled: true
  host: "127.0.0.1"
  port: 0
xtream_server:
  enabled: true
upstream_xtream:
  server_url: ""
  stream_format: "ts"
email:
  enabled: true
  smtp_host: "smtp.gmail.com"
  smtp_port: 587
  tls_mode: "starttls"
  from_address: "bellhop@example.com"
logging:
  level: "{level}"
  access_verbosity: "{access_verbosity}"
  audit_verbosity: "{audit_verbosity}"
  error: "{error_dest}"
  access: "{access_dest}"
  audit: "{audit_dest}"
""",
    encoding="utf-8",
  )
  return cfg_path, log_dir


@asynccontextmanager
async def _running_serve_with_logs(
  tmp_path: Path,
  *,
  level: str = "info",
  access_verbosity: str = "normal",
  audit_verbosity: str = "failures",
  error_dest: str = "file",
  access_dest: str = "file",
  audit_dest: str = "file",
) -> AsyncIterator[tuple[str, UnifiedServeServer, Path]]:
  cfg_path, log_dir = _write_serve_config(
    tmp_path,
    level=level,
    access_verbosity=access_verbosity,
    audit_verbosity=audit_verbosity,
    error_dest=error_dest,
    access_dest=access_dest,
    audit_dest=audit_dest,
  )
  cfg = load_config(cfg_path)
  with setup_logging(
    cfg.logging,
    log_dir=cfg.log_dir,
    project_root=cfg.project_root,
  ) as log_mgr:
    server = UnifiedServeServer.from_config(cfg)
    await server.start()
    log_mgr.install_sighup_handler(asyncio.get_running_loop())
    try:
      yield f"http://127.0.0.1:{server.bound_port}", server, log_dir
    finally:
      await server.stop()


def test_logging_config_validation_resolution_and_yaml_edge_cases(
  tmp_path: Path,
) -> None:
  """Validate `LoggingConfig`, lexical resolution, and YAML 1.1 handling."""
  log_dir = tmp_path / "logs"
  proj = tmp_path

  valid = LoggingConfig(
    level="WARNING",
    access_verbosity="Verbose",
    audit_verbosity="ALL",
    error="stderr",
    access="stdout",
    audit="none",
  )
  valid.validate()
  assert valid.level == "warning"
  assert (
    valid.resolve_destination("error", log_dir=log_dir, project_root=proj)
    == "stderr"
  )
  assert (
    valid.resolve_destination("access", log_dir=log_dir, project_root=proj)
    == "stdout"
  )
  for disabled in ("", "none", "NULL", "off", "false"):
    assert (
      LoggingConfig(audit=disabled).resolve_destination(
        "audit", log_dir=log_dir, project_root=proj
      )
      == "none"
    )

  file_cfg = LoggingConfig(
    error="file",
    access="sub/access.log",
    audit="audit_custom.log",
  )
  assert file_cfg.resolve_destination(
    "error", log_dir=log_dir, project_root=proj
  ) == (log_dir / "error.log")
  assert file_cfg.resolve_destination(
    "access", log_dir=log_dir, project_root=proj
  ) == (Path(os.path.abspath(proj / "sub" / "access.log")))
  assert file_cfg.resolve_destination(
    "audit", log_dir=log_dir, project_root=proj
  ) == (Path(os.path.abspath(log_dir / "audit_custom.log")))
  abs_target = Path(os.path.abspath(tmp_path / "abs" / "out.log"))
  assert (
    LoggingConfig(error=str(abs_target)).resolve_destination(
      "error", log_dir=log_dir, project_root=proj
    )
    == abs_target
  )

  # Lexical resolution must NOT dereference symlinks before _open checks them.
  log_dir.mkdir(parents=True)
  sym_custom = log_dir / "audit_custom.log"
  sym_custom.symlink_to(tmp_path / "outside.log")
  assert (
    LoggingConfig(audit="audit_custom.log").resolve_destination(
      "audit", log_dir=log_dir, project_root=proj
    )
    == sym_custom
  )

  for bad_cfg in (
    LoggingConfig(level="trace"),
    LoggingConfig(access_verbosity="full"),
    LoggingConfig(audit_verbosity="everything"),
    LoggingConfig(error="bad\npath.log"),
    LoggingConfig(access="bad\rpath.log"),
    LoggingConfig(audit="bad\x00path.log"),
  ):
    with pytest.raises(ValueError):
      bad_cfg.validate()

  # YAML 1.1 unquoted `off`/`false`/`null`, relative log_dir, & roundtrip.
  creds_path = tmp_path / "creds.yaml"
  creds_path.write_text(
    f"""\
accounts:
  alice:
    email: "alice@example.com"
    web_password_hash: "{TEST_PASSWORD_HASH}"
    xtream_username: "alicext1"
    xtream_password: "alicep11"
    upstream_username: "up_alice"
    upstream_password: "up_alice_pass"
""",
    encoding="utf-8",
  )
  bool_cfg_path = tmp_path / "config_bools.yaml"
  bool_cfg_path.write_text(
    f"""\
credentials_file: "{creds_path}"
paths:
  log_dir: "rel_logs"
logging:
  level: warning
  access_verbosity: verbose
  audit_verbosity: all
  error: null
  access: off
  audit: false
""",
    encoding="utf-8",
  )
  loaded_bools = load_config(bool_cfg_path)
  assert loaded_bools.log_dir == Path("rel_logs")
  assert (
    loaded_bools.logging.resolve_destination(
      "error", log_dir=loaded_bools.log_dir, project_root=tmp_path
    )
    == "none"
  )
  assert (
    loaded_bools.logging.resolve_destination(
      "access", log_dir=loaded_bools.log_dir, project_root=tmp_path
    )
    == "none"
  )
  assert (
    loaded_bools.logging.resolve_destination(
      "audit", log_dir=loaded_bools.log_dir, project_root=tmp_path
    )
    == "none"
  )
  assert loaded_bools.to_dict(redact_secrets=True)["logging"] == {
    "log_dir": "rel_logs",
    "level": "warning",
    "access_verbosity": "verbose",
    "audit_verbosity": "all",
    "error": "none",
    "access": "none",
    "audit": "none",
  }

  for bad_yaml in (
    f'credentials_file: "{creds_path}"\nlogging:\n  access: true\n',
    f'credentials_file: "{creds_path}"\nlogging: "bad"\n',
  ):
    bad_file = tmp_path / "bad_cfg.yaml"
    bad_file.write_text(bad_yaml, encoding="utf-8")
    with pytest.raises(ValueError):
      load_config(bad_file)


def test_file_security_lifecycle_and_third_party_debug(
  tmp_path: Path,
  monkeypatch: pytest.MonkeyPatch,
  capsys: pytest.CaptureFixture[str],
) -> None:
  """Verify file perms, symlink/FIFO/hardlink guards, dedup, and `-vv` logs."""
  log_dir = tmp_path / "priv_logs"
  old_umask = os.umask(0)
  try:
    with setup_logging(
      LoggingConfig(
        level="info",
        access_verbosity="normal",
        audit_verbosity="failures",
        error="file",
        access="file",
        audit="file",
      ),
      log_dir=log_dir,
      project_root=tmp_path,
    ) as mgr:
      assert stat.S_IMODE(log_dir.stat().st_mode) == 0o700
      for fname in ("error.log", "access.log", "audit.log"):
        fpath = log_dir / fname
        assert fpath.is_file()
        assert stat.S_IMODE(fpath.stat().st_mode) == 0o600

      emit_audit_event(
        outcome="fail",
        event="auth_failed",
        surface="web_login",
        ip="203.0.113.10",
      )
      audit_path = log_dir / "audit.log"
      rotated_path = log_dir / "audit.log.1"
      assert "event=auth_failed" in audit_path.read_text(encoding="utf-8")

      # Move log as logrotate does before any explicit SIGHUP.
      audit_path.rename(rotated_path)
      emit_audit_event(
        outcome="fail",
        event="auth_failed",
        surface="xtream",
        ip="203.0.113.11",
      )
      assert audit_path.is_file()
      assert stat.S_IMODE(audit_path.stat().st_mode) == 0o600
      assert "ip=203.0.113.11" in audit_path.read_text(encoding="utf-8")
      assert "ip=203.0.113.11" not in rotated_path.read_text(encoding="utf-8")
      assert mgr.reopen_files() == 3

      # Explicit close inside `with` exercises idempotent cleanup.
      mgr.close()
      mgr.close()
  finally:
    os.umask(old_umask)

  # State is restored cleanly after close().
  root_lg = logging.getLogger()
  assert logging.getLogger("bellhop").propagate is True
  assert logging.getLogger(ACCESS_LOGGER_NAME).propagate is True
  assert logging.getLogger(ACCESS_LOGGER_NAME).disabled is False
  assert logging.getLogger(AUDIT_LOGGER_NAME).propagate is True
  assert logging.getLogger(AUDIT_LOGGER_NAME).disabled is False
  assert mgr.reopen_files() == 0

  # Symlink file, symlink custom name, symlink parent dir, hardlink, and FIFO
  # must all be refused cleanly.
  sym_dir = tmp_path / "sym_logs"
  sym_dir.mkdir()
  (sym_dir / "audit.log").symlink_to(tmp_path / "outside.log")
  with pytest.raises(OSError, match="symlink"):
    setup_logging(
      LoggingConfig(error="file", access="none", audit="file"),
      log_dir=sym_dir,
      project_root=tmp_path,
    )
  assert logging.getLogger("bellhop").propagate is True
  assert not (tmp_path / "outside.log").exists()

  sym_dir_custom = tmp_path / "sym_custom"
  sym_dir_custom.mkdir()
  (sym_dir_custom / "audit_custom.log").symlink_to(tmp_path / "outside2.log")
  with pytest.raises(OSError, match="symlink"):
    setup_logging(
      LoggingConfig(error="none", access="none", audit="audit_custom.log"),
      log_dir=sym_dir_custom,
      project_root=tmp_path,
    )
  assert not (tmp_path / "outside2.log").exists()

  real_out = tmp_path / "real_outside"
  real_out.mkdir()
  sym_parent = tmp_path / "sym_parent"
  sym_parent.symlink_to(real_out)
  with pytest.raises(OSError, match="symlink"):
    setup_logging(
      LoggingConfig(error="none", access="none", audit="sub/audit.log"),
      log_dir=tmp_path,
      project_root=sym_parent,
    )

  hl_dir = tmp_path / "hardlink_logs"
  hl_dir.mkdir()
  hl_src = tmp_path / "hl_target.txt"
  hl_src.write_text("seed", encoding="utf-8")
  os.link(hl_src, hl_dir / "audit.log")
  with pytest.raises(OSError, match="hardlinked"):
    setup_logging(
      LoggingConfig(error="none", access="none", audit="file"),
      log_dir=hl_dir,
      project_root=tmp_path,
    )

  fifo_dir = tmp_path / "fifo_logs"
  fifo_dir.mkdir()
  fifo_path = fifo_dir / "audit.log"
  os.mkfifo(fifo_path)
  with pytest.raises(OSError):
    setup_logging(
      LoggingConfig(error="none", access="none", audit="file"),
      log_dir=fifo_dir,
      project_root=tmp_path,
    )
  rfd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
  try:
    with pytest.raises(OSError, match="non-regular"):
      setup_logging(
        LoggingConfig(error="none", access="none", audit="file"),
        log_dir=fifo_dir,
        project_root=tmp_path,
      )
  finally:
    os.close(rfd)

  # os.fdopen failure must close opened fd cleanly (no FD leak).
  fd_dir = tmp_path / "fd_fail"
  fd_dir.mkdir()
  captured_fds: list[int] = []
  real_fdopen = os.fdopen

  def _failing_fdopen(fd: int, *_args: Any, **_kwargs: Any) -> Any:
    captured_fds.append(fd)
    raise OSError("boom")

  monkeypatch.setattr(os, "fdopen", _failing_fdopen)
  try:
    with pytest.raises(OSError, match="boom"):
      ReopenableFileHandler(fd_dir / "x.log", encoding="utf-8")
  finally:
    monkeypatch.setattr(os, "fdopen", real_fdopen)
  assert len(captured_fds) == 1
  with pytest.raises(OSError):
    os.fstat(captured_fds[0])

  # Delayed ReopenableFileHandler (`self.stream is None`) opens on reopen.
  delayed = ReopenableFileHandler(fd_dir / "delayed.log", delay=True)
  try:
    assert getattr(delayed, "stream", None) is None
    delayed.reopen()
    assert getattr(delayed, "stream", None) is not None
  finally:
    delayed.close()

  # Shared destination across access & audit shares handler; reopen_files()==1,
  # and one broken handler during reopen_files() does not block healthy ones.
  shared_dir = tmp_path / "shared_logs"
  mgr1 = setup_logging(
    LoggingConfig(error="file", access="shared.log", audit="shared.log"),
    log_dir=shared_dir,
    project_root=tmp_path,
  )
  assert mgr1.reopen_files() == 2
  # Calling setup_logging again without close() automatically closes mgr1.
  with setup_logging(
    LoggingConfig(error="file", access="shared.log", audit="shared.log"),
    log_dir=shared_dir,
    project_root=tmp_path,
  ) as mgr2:
    assert mgr1.reopen_files() == 0
    assert mgr2.reopen_files() == 2
    bad_target = shared_dir / "shared.log"
    bad_target.unlink()
    bad_target.symlink_to(tmp_path / "blocked.log")
    assert mgr2.reopen_files() == 1
    assert "Failed to reopen log file" in (shared_dir / "error.log").read_text(
      encoding="utf-8"
    )

  # `stdout` destination + `third_party_debug=True` (-vv) logs 3rd-party DEBUG,
  # strips ANSI/Unicode line seps, and restores prior root logger level.
  prev_root_level = root_lg.level
  capsys.readouterr()
  with setup_logging(
    LoggingConfig(level="debug", error="stdout", access="stdout", audit="none"),
    log_dir=tmp_path,
    project_root=tmp_path,
    third_party_debug=True,
  ):
    logging.getLogger("aiohttp.test_probe").debug(
      "third_party_ok \x1b[31mred\x1b[0m\u2028after_sep\nnext_line"
    )
  assert root_lg.level == prev_root_level
  captured = capsys.readouterr().out
  assert "aiohttp.test_probe: third_party_ok" in captured
  assert "\x1b" not in captured
  assert "\u2028" not in captured
  assert "\nnext_line" in captured


@pytest.mark.asyncio
async def test_live_sighup_logrotate_and_notimpl_loop(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """`SIGHUP` on running `UnifiedServeServer` reopens rotated log files."""
  sighup = getattr(signal, "SIGHUP", None)
  if sighup is None:
    pytest.skip("SIGHUP is not supported on this platform")

  # Verify install_sighup_handler idempotency and NotImplementedError guard.
  dummy_loop = asyncio.new_event_loop()
  try:
    monkeypatch.setattr(
      dummy_loop,
      "add_signal_handler",
      lambda *_a, **_kw: (_ for _ in ()).throw(NotImplementedError()),
    )
    with setup_logging(
      LoggingConfig(error="none", access="none", audit="none"),
      log_dir=tmp_path,
      project_root=tmp_path,
    ) as mgr_ni:
      mgr_ni.install_sighup_handler(dummy_loop)
      assert mgr_ni._sighup_sig is None
  finally:
    dummy_loop.close()

  async with _running_serve_with_logs(
    tmp_path,
    level="info",
    access_verbosity="normal",
    audit_verbosity="failures",
  ) as (base_url, _server, log_dir):
    async with TestHttpClient(
      base_url=base_url, follow_redirects=False
    ) as client:
      assert (await client.get("/login")).status_code == 200
      bad_r = await client.post(
        "/api/auth/login",
        json={"email": "alice@example.com", "password": "wrong_password"},
      )
      assert bad_r.status_code == 401

    access_log = log_dir / "access.log"
    audit_log = log_dir / "audit.log"
    error_log = log_dir / "error.log"
    assert "/login" in access_log.read_text(encoding="utf-8")
    assert "event=auth_failed" in audit_log.read_text(encoding="utf-8")

    # Move logs as logrotate does, then deliver real SIGHUP without restarting.
    access_rot = log_dir / "access.log.1"
    audit_rot = log_dir / "audit.log.1"
    access_log.rename(access_rot)
    audit_log.rename(audit_rot)
    assert not access_log.exists()
    assert not audit_log.exists()

    os.kill(os.getpid(), sighup)
    await asyncio.sleep(0.05)

    assert access_log.is_file()
    assert audit_log.is_file()
    assert stat.S_IMODE(access_log.stat().st_mode) == 0o600
    assert stat.S_IMODE(audit_log.stat().st_mode) == 0o600
    assert "Received SIGHUP; reopened 3 log file(s)." in error_log.read_text(
      encoding="utf-8"
    )

    async with TestHttpClient(
      base_url=base_url, follow_redirects=False
    ) as client:
      assert (await client.get("/login")).status_code == 200
    new_access_lines = access_log.read_text(encoding="utf-8").splitlines()
    old_access_lines = access_rot.read_text(encoding="utf-8").splitlines()
    assert len(new_access_lines) == 1
    assert '127.0.0.1 "GET /login HTTP/' in new_access_lines[0]
    assert len(old_access_lines) == 2


@pytest.mark.asyncio
async def test_access_logger_fileresponse_304_and_secret_redaction(
  tmp_path: Path,
) -> None:
  """Verify `_BellhopAccessLogger`, `FileResponse` 200/304, & redaction."""
  # 1. `normal`: skips /health 200, captures FileResponse size & 304, + 404.
  dir_norm = tmp_path / "norm"
  async with _running_serve_with_logs(
    dir_norm,
    access_verbosity="normal",
    error_dest="none",
    audit_dest="none",
  ) as (base_url, _server, log_dir):
    async with TestHttpClient(
      base_url=base_url, follow_redirects=False
    ) as client:
      assert (await client.get("/health")).status_code == 200
      css_r = await client.get(
        "/static/styles.css",
        headers={"User-Agent": 'Bad"Agent\tInjected'},
      )
      assert css_r.status_code == 200
      etag = css_r.headers["ETag"]
      assert (
        await client.get("/static/styles.css", headers={"If-None-Match": etag})
      ).status_code == 304
      assert (await client.get("/does-not-exist")).status_code == 404
    lines = (log_dir / "access.log").read_text(encoding="utf-8").splitlines()
    joined = "\n".join(lines)
    assert "/health" not in joined
    css_200_m = re.search(
      r'127\.0\.0\.1 "GET /static/styles\.css HTTP/1\.1" 200 (\d+) ', joined
    )
    assert css_200_m is not None and int(css_200_m.group(1)) > 1000
    assert '127.0.0.1 "GET /static/styles.css HTTP/1.1" 304 0 ' in joined
    assert '127.0.0.1 "GET /does-not-exist HTTP/' in joined
    assert '"Bad\'AgentInjected"' in joined
    assert len(lines) == 3

  # 2. `errors`: suppresses 200 responses, keeps 401/404 and malformed paths.
  dir_err = tmp_path / "err"
  async with _running_serve_with_logs(
    dir_err,
    access_verbosity="errors",
    error_dest="none",
    audit_dest="none",
  ) as (base_url, _server, log_dir):
    async with TestHttpClient(
      base_url=base_url, follow_redirects=False
    ) as client:
      assert (await client.get("/login")).status_code == 200
      assert (await client.get("/does-not-exist")).status_code == 404
      assert (await client.get("/api/stream/410101.ts")).status_code == 401
      # Truncated / double-slash / case / %2F stream error paths never leak pw.
      for raw_bad in (
        "/live//alicext1/alice_leak_1/410101.ts",
        "/LIVE/alicext1/alice_leak_2/",
        "/live/u%2Fsub/alice_leak_3/410101.ts",
        "/alicext1/alice_leak_4/ch-101.ts",
      ):
        bad_resp = await client.get(raw_bad)
        assert bad_resp.status_code in {401, 404}
        assert "alice_leak_" not in bad_resp.text
    async with TestHttpClient(follow_redirects=False) as raw_client:
      dbl_resp = await raw_client.get(
        f"{base_url}//live/alicext1/alice_leak_0/410101.ts"
      )
      assert dbl_resp.status_code in {401, 404}
      assert "alice_leak_" not in dbl_resp.text
    text = (log_dir / "access.log").read_text(encoding="utf-8")
    assert "/login" not in text
    assert "/does-not-exist HTTP/" in text
    assert "/api/stream/410101.ts HTTP/" in text
    assert "alice_leak_" not in text
    assert "/live/alicext1/***/410101.ts" in text
    assert "/LIVE/alicext1/***/" in text
    assert "/live/u%2Fsub/***/410101.ts" in text
    assert "/alicext1/***/ch-101.ts" in text

  # 3. `verbose`: logs /health, query string & path credential redaction.
  dir_verb = tmp_path / "verb"
  async with _running_serve_with_logs(
    dir_verb,
    access_verbosity="verbose",
    error_dest="none",
    audit_dest="none",
  ) as (base_url, _server, log_dir):
    async with TestHttpClient(
      base_url=base_url, follow_redirects=False
    ) as client:
      assert (await client.get("/health")).status_code == 200
      assert (
        await client.get(
          "/player_api.php",
          params={
            "username": "alicext1",
            "password": "alice_query_secret",
            "token": "tok_secret_value",
            "u": "hidden_user_tok",
            "action": "get_live_streams",
          },
        )
      ).status_code == 200
      assert (
        await client.get(
          "/login",
          params={
            "next": "/reset-password?token=nested_reset_secret",
            "bypass": "1",
          },
        )
      ).status_code == 200
      assert (
        await client.get("/live/alicext1/alicep11/410101.ts")
      ).status_code == 302
      assert (
        await client.get("/alicext1/alicep11/410101.ts")
      ).status_code == 302
      assert (await client.get("/api/stream/410101.ts")).status_code == 401
    text = (log_dir / "access.log").read_text(encoding="utf-8")
    assert "alice_query_secret" not in text
    assert "tok_secret_value" not in text
    assert "hidden_user_tok" not in text
    assert "nested_reset_secret" not in text
    assert "alicep11" not in text
    assert "/health HTTP/" in text
    assert (
      "/player_api.php?username=alicext1&password=***&token=***&u=***&"
      "action=get_live_streams"
    ) in text
    assert "next=/reset-password%3Ftoken%3D***&bypass=1" in text
    assert "/live/alicext1/***/410101.ts HTTP/" in text
    assert " /alicext1/***/410101.ts HTTP/" in text
    assert "/api/stream/410101.ts HTTP/" in text

  # Direct helper checks for UA, semicolon/encoded query params, & URL secrets.
  assert _sanitize_user_agent("") == "-"
  assert _sanitize_user_agent("\x00\x1b\u2028") == "-"
  assert _sanitize_user_agent('Bad"Agent\r\nInjected') == "Bad'AgentInjected"
  assert len(_sanitize_user_agent("x" * 200)) == 160
  assert (
    _redact_query_string("a=1;%70assword=sec1;next=https://x/live/u/pw/1.ts")
    == "a=1;%70assword=***;next=https://x/live/u/***/1.ts"
  )
  assert (
    _redact_request_path("/api/hls/410101/asset") == "/api/hls/410101/asset"
  )
  assert (
    redact_url_secrets(
      "http://edge/hls/u/p%40ss%2F1/index.m3u8?bypass=1&pwd=s",
      secret="p@ss/1",
    )
    == "http://edge/hls/u/***/index.m3u8?bypass=1&pwd=***"
  )
  assert str(_parse_ip_addr("fe80::1%eth0")) == "fe80::1"
  assert _parse_ip_addr("127.0.0.1%eth0") is None
  assert _parse_ip_addr("2001:db8::1%evil ip=1.2.3.4") is None


@pytest.mark.asyncio
async def test_audit_stream_web_and_xtream_surfaces(tmp_path: Path) -> None:
  """Verify `failures` vs `all` audit events on Web & Xtream endpoints."""
  # 1. `failures`: emits auth failures & sensitive account mutations only.
  dir_fail = tmp_path / "fail_only"
  async with _running_serve_with_logs(
    dir_fail,
    audit_verbosity="failures",
    error_dest="none",
    access_dest="none",
  ) as (base_url, _server, log_dir):
    async with TestHttpClient(
      base_url=base_url, follow_redirects=False
    ) as client:
      assert (
        await client.post(
          "/api/auth/login",
          json={"email": "alice@example.com", "password": "wrong_pw"},
        )
      ).status_code == 401
      assert (
        await client.post(
          "/api/auth/login",
          json={"email": "alice@example.com", "password": TEST_WEB_PASSWORD},
        )
      ).status_code == 200
      assert (
        await client.post(
          "/api/account/password",
          json={
            "current_password": "wrong_current",
            "new_password": "new_alice_pw_2",
          },
        )
      ).status_code == 403
      assert (
        await client.post(
          "/api/account/password",
          json={
            "current_password": TEST_WEB_PASSWORD,
            "new_password": "new_alice_pw_2",
          },
        )
      ).status_code == 200
      assert (
        await client.post("/api/account/stream-credentials/regenerate", json={})
      ).status_code == 200
      assert (
        await client.post(
          "/api/auth/reset-password",
          json={"token": "bad.reset.token", "new_password": "new_alice_pw_3"},
        )
      ).status_code == 400
      assert (await client.post("/api/auth/logout")).status_code == 200

      # Xtream /player_api.php returns HTTP 200 auth=0 yet still logs failure.
      xt_bad = await client.get(
        "/player_api.php",
        params={"username": "alicext1", "password": "wrong_xt_password"},
      )
      assert xt_bad.status_code == 200
      assert xt_bad.json()["user_info"]["auth"] == 0
      assert (
        await client.get("/live/alicext1/wrong_xt_password/410101.ts")
      ).status_code == 401

      for _ in range(RESET_REQUEST_IP_MAX + 1):
        throttled_r = await client.post(
          "/api/auth/forgot-password",
          json={"email": "nobody@example.com"},
        )
      assert throttled_r.status_code == 429

    audit_text = (log_dir / "audit.log").read_text(encoding="utf-8")
    assert (
      "BELLHOP_AUDIT outcome=fail event=auth_failed surface=web_login "
      "ip=127.0.0.1"
    ) in audit_text
    assert (
      "BELLHOP_AUDIT outcome=fail event=password_mismatch "
      "surface=web_password account=alice ip=127.0.0.1"
    ) in audit_text
    assert (
      "BELLHOP_AUDIT outcome=ok event=password_changed "
      "surface=web_password account=alice ip=127.0.0.1"
    ) in audit_text
    assert (
      "BELLHOP_AUDIT outcome=ok event=stream_creds_rotated "
      "surface=web_account account=alice ip=127.0.0.1"
    ) in audit_text
    assert (
      "BELLHOP_AUDIT outcome=fail event=reset_invalid_token "
      "surface=web_reset ip=127.0.0.1"
    ) in audit_text
    assert (
      "BELLHOP_AUDIT outcome=fail event=reset_throttled "
      "surface=web_forgot_password ip=127.0.0.1"
    ) in audit_text
    assert (
      audit_text.count(
        "BELLHOP_AUDIT outcome=fail event=auth_failed surface=xtream "
        "ip=127.0.0.1"
      )
      == 2
    )
    assert "event=auth_ok" not in audit_text
    assert "event=logout" not in audit_text
    assert "event=reset_requested" not in audit_text

  # 2. `all`: adds `auth_ok`, `logout`, `reset_requested`, `password_reset`.
  dir_all = tmp_path / "all_events"
  async with _running_serve_with_logs(
    dir_all,
    audit_verbosity="all",
    error_dest="none",
    access_dest="none",
  ) as (base_url, server, log_dir):
    assert server.web_app is not None
    assert server.web_app.auth is not None
    acct = server.web_app.auth.account_by_email("alice@example.com")
    assert acct is not None
    reset_tok, _tok_info = server.web_app.auth.create_password_reset_token(
      acct, ttl_sec=300
    )

    async with TestHttpClient(
      base_url=base_url, follow_redirects=False
    ) as client:
      assert (
        await client.post(
          "/api/auth/login",
          json={"email": "alice@example.com", "password": TEST_WEB_PASSWORD},
        )
      ).status_code == 200
      assert (
        await client.post(
          "/api/auth/forgot-password",
          json={"email": "nobody@example.com"},
        )
      ).status_code == 200
      assert (await client.post("/api/auth/logout")).status_code == 200
      assert (
        await client.post(
          "/api/auth/reset-password",
          json={"token": reset_tok, "new_password": "new_alice_pw_reset"},
        )
      ).status_code == 200
      assert (
        await client.get(
          "/player_api.php",
          params={"username": "alicext1", "password": "alicep11"},
        )
      ).status_code == 200
      assert (
        await client.get(
          "/player_api.php",
          params={
            "username": "alicext1",
            "password": "alicep11",
            "action": "get_live_categories",
          },
        )
      ).status_code == 200

    audit_text = (log_dir / "audit.log").read_text(encoding="utf-8")
    assert (
      "BELLHOP_AUDIT outcome=ok event=auth_ok surface=web_login "
      "account=alice ip=127.0.0.1"
    ) in audit_text
    assert (
      "BELLHOP_AUDIT outcome=ok event=reset_requested "
      "surface=web_forgot_password ip=127.0.0.1"
    ) in audit_text
    assert (
      "BELLHOP_AUDIT outcome=ok event=logout surface=web_logout "
      "account=alice ip=127.0.0.1"
    ) in audit_text
    assert (
      "BELLHOP_AUDIT outcome=ok event=password_reset surface=web_reset "
      "account=alice ip=127.0.0.1"
    ) in audit_text
    assert (
      audit_text.count(
        "BELLHOP_AUDIT outcome=ok event=auth_ok surface=xtream "
        "account=alice ip=127.0.0.1"
      )
      == 1
    )


def test_contrib_fail2ban_and_logrotate_contracts(tmp_path: Path) -> None:
  """Verify `contrib/fail2ban` regexes and `contrib/logrotate/bellhop`."""
  filter_path = REPO_ROOT / "contrib" / "fail2ban" / "filter.d" / "bellhop.conf"
  jail_path = REPO_ROOT / "contrib" / "fail2ban" / "jail.d" / "bellhop.local"
  logrotate_path = REPO_ROOT / "contrib" / "logrotate" / "bellhop"

  assert filter_path.is_file()
  assert jail_path.is_file()
  assert logrotate_path.is_file()

  filter_cfg = configparser.ConfigParser(interpolation=None)
  filter_cfg.read(filter_path, encoding="utf-8")
  datepattern = filter_cfg["Init"]["datepattern"].replace("%%", "%")
  failregex = filter_cfg["Definition"]["failregex"]
  assert not filter_cfg["Definition"]["ignoreregex"].strip()

  date_py = (
    datepattern.replace("%Y", r"\d{4}")
    .replace("%m", r"\d{2}")
    .replace("%d", r"\d{2}")
    .replace("%H", r"\d{2}")
    .replace("%M", r"\d{2}")
    .replace("%S", r"\d{2}")
  )
  date_re = re.compile(date_py)
  fail_re = re.compile(failregex.replace("<HOST>", r"(?P<host>[0-9A-Fa-f:.]+)"))

  jail_cfg = configparser.ConfigParser(interpolation=None)
  jail_cfg.read(jail_path, encoding="utf-8")
  assert jail_cfg["bellhop"]["enabled"] == "true"
  assert jail_cfg["bellhop"]["backend"] == "auto"
  assert jail_cfg["bellhop"]["usedns"] == "no"
  assert jail_cfg["bellhop"]["filter"] == "bellhop"
  assert jail_cfg["bellhop"]["logpath"].endswith("audit.log")

  with setup_logging(
    LoggingConfig(
      audit="file", audit_verbosity="all", error="none", access="none"
    ),
    log_dir=tmp_path,
    project_root=tmp_path,
  ):
    for event_name in (
      "auth_failed",
      "auth_throttled",
      "reset_invalid_token",
      "reset_throttled",
      "password_mismatch",
    ):
      emit_audit_event(
        outcome="fail",
        event=event_name,
        surface="web_login",
        ip="203.0.113.42",
      )
      emit_audit_event(
        outcome="fail",
        event=event_name,
        surface="xtream",
        ip="2001:db8::abcd",
        account_id="alice",
      )

    # Link-local %zone IDs strip cleanly so failregex extracts `<HOST>`.
    emit_audit_event(
      outcome="fail",
      event="auth_failed",
      surface="xtream",
      ip="fe80::1234%eth0",
    )

    # Log-injection (CRLF & Unicode U+2028) extracts only real peer IP.
    emit_audit_event(
      outcome="fail",
      event="auth_failed",
      surface="web_login",
      ip="203.0.113.77",
      account_id=(
        "evil ip=198.51.100.9\r\n\u2028"
        "2026-12-01T00:00:00Z BELLHOP_AUDIT outcome=fail "
        "event=auth_failed surface=web_login ip=198.51.100.9"
      ),
    )

    for ok_event in (
      "auth_ok",
      "logout",
      "reset_requested",
      "password_changed",
      "password_reset",
      "stream_creds_rotated",
    ):
      emit_audit_event(
        outcome="ok",
        event=ok_event,
        surface="web_account",
        ip="203.0.113.99",
        account_id="alice",
      )

  lines = (tmp_path / "audit.log").read_text(encoding="utf-8").splitlines()
  matched_hosts: list[str] = []
  for line in lines:
    dm = date_re.match(line)
    assert dm is not None, f"Timestamp did not match datepattern: {line!r}"
    rest = line[dm.end() :]
    fm = fail_re.match(rest)
    if "outcome=fail" in rest:
      assert fm is not None, (
        f"Failure audit line rejected by failregex: {line!r}"
      )
      matched_hosts.append(fm.group("host"))
    else:
      assert fm is None, f"Success audit line matched failregex: {line!r}"

  assert matched_hosts.count("203.0.113.42") == 5
  assert matched_hosts.count("2001:db8::abcd") == 5
  assert "fe80::1234" in matched_hosts
  assert "203.0.113.77" in matched_hosts
  assert "198.51.100.9" not in matched_hosts

  # Fallback sanitization & IPv4-mapped IPv6 unwrapping helpers.
  assert canonicalize_log_ip("::ffff:192.0.2.5") == "192.0.2.5"
  assert canonicalize_log_ip("not-an-ip") == "unknown"

  lr_text = logrotate_path.read_text(encoding="utf-8")
  active_lr = "\n".join(
    ln for ln in lr_text.splitlines() if not ln.lstrip().startswith("#")
  )
  assert re.search(r"^\s*su\s+1000\s+1000\b", active_lr, re.MULTILINE)
  assert "create 0600 1000 1000" in active_lr
  assert "notifempty" in active_lr
  assert "sharedscripts" in active_lr
  assert "HUP" in active_lr
  assert "copytruncate" not in active_lr


def test_cli_verbosity_resolution_and_none_audit(tmp_path: Path) -> None:
  """Verify `-q`/`-v`/`-vv`/`--log-level` precedence and legacy Namespaces."""
  cfg = AppConfig(
    project_root=tmp_path,
    accounts=(
      make_test_account(account_id="alice", email="alice@example.com"),
    ),
    logging=LoggingConfig(
      level="info",
      access_verbosity="normal",
      audit_verbosity="failures",
    ),
  )
  parser = build_parser()

  eff_def, tp_def = _resolve_effective_logging(
    cfg, parser.parse_args(["serve"])
  )
  assert (eff_def.level, eff_def.access_verbosity, eff_def.audit_verbosity) == (
    "info",
    "normal",
    "failures",
  )
  assert tp_def is False

  eff_q, tp_q = _resolve_effective_logging(
    cfg, parser.parse_args(["serve", "-q"])
  )
  assert (eff_q.level, eff_q.access_verbosity, eff_q.audit_verbosity) == (
    "error",
    "normal",
    "failures",
  )
  assert tp_q is False

  eff_q_lvl, tp_q_lvl = _resolve_effective_logging(
    cfg, parser.parse_args(["serve", "-q", "--log-level", "warning"])
  )
  assert (
    eff_q_lvl.level,
    eff_q_lvl.access_verbosity,
    eff_q_lvl.audit_verbosity,
  ) == ("warning", "normal", "failures")
  assert tp_q_lvl is False

  eff_v, tp_v = _resolve_effective_logging(
    cfg, parser.parse_args(["serve", "-v"])
  )
  assert (eff_v.level, eff_v.access_verbosity, eff_v.audit_verbosity) == (
    "debug",
    "verbose",
    "all",
  )
  assert tp_v is False

  eff_vv, tp_vv = _resolve_effective_logging(
    cfg, parser.parse_args(["serve", "-vv"])
  )
  assert (eff_vv.level, eff_vv.access_verbosity, eff_vv.audit_verbosity) == (
    "debug",
    "verbose",
    "all",
  )
  assert tp_vv is True

  eff_lvl, tp_lvl = _resolve_effective_logging(
    cfg, parser.parse_args(["serve", "--log-level", "warning"])
  )
  assert (eff_lvl.level, eff_lvl.access_verbosity, eff_lvl.audit_verbosity) == (
    "warning",
    "normal",
    "failures",
  )
  assert tp_lvl is False

  eff_combo, tp_combo = _resolve_effective_logging(
    cfg, parser.parse_args(["run", "--log-level", "info", "-v"])
  )
  assert (
    eff_combo.level,
    eff_combo.access_verbosity,
    eff_combo.audit_verbosity,
  ) == ("info", "verbose", "all")
  assert tp_combo is False

  # Legacy manually built Namespace objects omit `-v` count or `--log-level`.
  eff_legacy, tp_legacy = _resolve_effective_logging(
    cfg, argparse.Namespace(config=None, quiet=False, verbose=False)
  )
  assert eff_legacy == cfg.logging
  assert tp_legacy is False

  # Disabled audit logger returns cleanly as a no-op with token fallbacks.
  with setup_logging(
    LoggingConfig(error="none", access="none", audit="none"),
    log_dir=tmp_path,
    project_root=tmp_path,
  ):
    assert logging.getLogger(AUDIT_LOGGER_NAME).disabled is True
    emit_audit_event(
      outcome="fail",
      event="!!!",
      surface="???",
      ip="127.0.0.1",
    )


def test_read_log_file_tail_and_memory_ring_snapshot(
  tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
  """Verify bounded tail reading, symlink guards, and memory ring."""
  missing_path = tmp_path / "missing_error.log"
  missing_snap = read_log_file_tail(missing_path)
  assert isinstance(missing_snap, LogSnapshot)
  assert missing_snap.available is True
  assert missing_snap.source == "file"
  assert missing_snap.label == "missing_error.log"
  assert missing_snap.content == ""
  assert missing_snap.truncated is False
  assert "not been created" in missing_snap.message

  empty_path = tmp_path / "empty_error.log"
  empty_path.write_text("", encoding="utf-8")
  empty_snap = read_log_file_tail(empty_path)
  assert empty_snap.available is True
  assert empty_snap.total_bytes == 0
  assert empty_snap.line_count == 0
  assert "empty" in empty_snap.message.lower()

  # Files > MIN_LOG_TAIL_BYTES trim the clipped first line cleanly.
  lines = [
    f"2026-12-17T00:00:{i % 60:02d}Z INFO bellhop: row {i:04d} " + ("x" * 60)
    for i in range(150)
  ]
  big_path = tmp_path / "error.log"
  big_path.write_text("\n".join(lines) + "\n", encoding="utf-8")
  tail_snap = read_log_file_tail(big_path, max_bytes=MIN_LOG_TAIL_BYTES)
  assert tail_snap.available is True
  assert tail_snap.source == "file"
  assert tail_snap.label == "error.log"
  assert tail_snap.truncated is True
  assert tail_snap.total_bytes == big_path.stat().st_size
  assert 0 < tail_snap.returned_bytes <= MIN_LOG_TAIL_BYTES
  assert tail_snap.content.splitlines()[0].startswith("2026-12-17T")
  assert "row 0149" in tail_snap.content
  assert "row 0000" not in tail_snap.content
  assert tail_snap.modified_at is not None

  # Reject symlinks and non-regular files (FIFOs).
  sym_path = tmp_path / "sym_error.log"
  sym_path.symlink_to(big_path)
  with pytest.raises(OSError, match="symlink"):
    read_log_file_tail(sym_path)

  fifo_path = tmp_path / "fifo_error.log"
  os.mkfifo(fifo_path)
  rfd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
  try:
    with pytest.raises(OSError, match="non-regular"):
      read_log_file_tail(fifo_path)
  finally:
    os.close(rfd)

  # Disabled destination without file or stderr returns unavailable snapshot.
  none_snap = read_log_snapshot("error", "none")
  assert none_snap.available is False
  assert none_snap.source == "none"
  assert "disabled" in none_snap.message.lower()

  # stderr/stdout with no active manager/ring explains persistent file option.
  no_ring_snap = read_log_snapshot("error", "stderr")
  assert no_ring_snap.available is False
  assert "logging.error" in no_ring_snap.message

  # Active stderr logging attaches MemoryLogRingHandler automatically.
  with setup_logging(
    LoggingConfig(level="info", error="stderr", access="none", audit="none"),
    log_dir=tmp_path,
    project_root=tmp_path,
  ):
    ring, label = get_active_log_ring("error")
    assert ring is not None
    assert label == "stderr"
    logging.getLogger("bellhop.test_ring").warning("ring buffer test warning")
    mem_snap = read_log_snapshot(
      "error", "stderr", max_bytes=DEFAULT_LOG_TAIL_BYTES
    )
    assert mem_snap.available is True
    assert mem_snap.source == "memory"
    assert mem_snap.label == "stderr (in-memory)"
    assert "ring buffer test warning" in mem_snap.content
    assert 'logging.error: "file"' in mem_snap.message

  assert get_active_log_ring("error") == (None, "")

  # Empty ring snapshot & oversized single-line ring/tail edge cases.
  empty_ring = MemoryLogRingHandler(max_bytes=MIN_LOG_TAIL_BYTES)
  assert empty_ring.snapshot() == ("", False, 0, None)

  class _BrokenFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
      raise RuntimeError("format boom")

  handled_errors: list[logging.LogRecord] = []

  broken_ring = MemoryLogRingHandler(max_bytes=MIN_LOG_TAIL_BYTES)
  monkeypatch.setattr(broken_ring, "handleError", handled_errors.append)
  broken_ring.setFormatter(_BrokenFormatter())
  rec_bad = logging.LogRecord(
    "bellhop.test", logging.ERROR, "", 0, "x", (), None
  )
  broken_ring.emit(rec_bad)
  assert len(handled_errors) == 1

  huge_ring = MemoryLogRingHandler(max_bytes=MIN_LOG_TAIL_BYTES * 2)
  huge_ring.setFormatter(logging.Formatter("%(message)s"))
  huge_ring.emit(
    logging.LogRecord(
      "bellhop.test",
      logging.ERROR,
      "",
      0,
      "H" * (MIN_LOG_TAIL_BYTES * 2 + 120),
      (),
      None,
    )
  )
  h_txt, h_trunc, h_tot, _ = huge_ring.snapshot(max_bytes=MIN_LOG_TAIL_BYTES)
  assert h_trunc is True
  assert h_tot > MIN_LOG_TAIL_BYTES * 2
  assert len(h_txt.encode("utf-8")) <= MIN_LOG_TAIL_BYTES
  assert "H" * 100 in h_txt

  # Single-long-line log file ending in LF or containing no LF preserves tail.
  single_lf = tmp_path / "single_long_lf.log"
  single_lf.write_text(
    ("Z" * (MIN_LOG_TAIL_BYTES + 200)) + "\n", encoding="utf-8"
  )
  lf_snap = read_log_file_tail(single_lf, max_bytes=MIN_LOG_TAIL_BYTES)
  assert lf_snap.truncated is True
  assert lf_snap.line_count == 1
  assert len(lf_snap.content.strip()) == MIN_LOG_TAIL_BYTES - 1

  single_no_nl = tmp_path / "single_no_nl.log"
  single_no_nl.write_text("Q" * (MIN_LOG_TAIL_BYTES + 200), encoding="utf-8")
  no_nl_snap = read_log_file_tail(single_no_nl, max_bytes=MIN_LOG_TAIL_BYTES)
  assert no_nl_snap.truncated is True
  assert no_nl_snap.line_count == 1
  assert len(no_nl_snap.content) == MIN_LOG_TAIL_BYTES

  # Ring buffer evicts oldest records when exceeding capacity.
  small_ring = MemoryLogRingHandler(max_bytes=MIN_LOG_TAIL_BYTES)
  small_ring.setFormatter(logging.Formatter("%(message)s"))
  for idx in range(90):
    small_ring.emit(
      logging.LogRecord(
        "bellhop.test",
        logging.ERROR,
        "",
        0,
        f"evt-{idx:03d} " + ("a" * 80),
        (),
        None,
      )
    )
  text, truncated, total_b, last_ts = small_ring.snapshot(
    max_bytes=MIN_LOG_TAIL_BYTES
  )
  assert truncated is True
  assert total_b > MIN_LOG_TAIL_BYTES
  assert len(text.encode("utf-8")) <= MIN_LOG_TAIL_BYTES
  assert "evt-089" in text
  assert "evt-000" not in text
  assert last_ts is not None


def test_multi_stream_log_ring_and_snapshot_inspection(tmp_path: Path) -> None:
  """Verify ring capture, stream availability inspection, and snapshots."""
  assert LOG_STREAM_NAMES == ("error", "audit", "access")
  cfg = LoggingConfig(
    level="info",
    error="stderr",
    audit="stdout",
    access="none",
    audit_verbosity="failures",
  )
  with setup_logging(
    cfg, log_dir=tmp_path / "logs", project_root=tmp_path
  ) as mgr:
    assert mgr is not None
    err_ring, err_label = get_active_log_ring("error")
    aud_ring, aud_label = get_active_log_ring("audit")
    acc_ring, _acc_label = get_active_log_ring("access")
    assert err_ring is not None and err_label == "stderr"
    assert aud_ring is not None and aud_label == "stdout"
    assert acc_ring is None

    logging.getLogger("bellhop.test").warning("stderr_warn_marker")
    emit_audit_event(
      outcome="ok",
      event="admin_sync_triggered",
      surface="web_admin",
      ip="127.0.0.1",
      account_id="ops",
    )
    logging.getLogger(ACCESS_LOGGER_NAME).info("should_not_emit_when_none")

    avail_aud = inspect_log_stream("audit", "stdout")
    assert avail_aud.available is True
    assert avail_aud.source == "memory"

    snap_err = read_log_snapshot("error", "stderr")
    assert snap_err.available is True
    assert "stderr_warn_marker" in snap_err.content

    snap_aud = read_log_snapshot("audit", "stdout")
    assert snap_aud.available is True
    assert "event=admin_sync_triggered" in snap_aud.content

    snap_acc = read_log_snapshot("access", "none")
    assert snap_acc.available is False
    assert snap_acc.source == "none"

    stream_rows = inspect_log_streams(
      {"error": "stderr", "audit": "stdout", "access": "none"}
    )
    assert [r["stream"] for r in stream_rows] == ["error", "audit", "access"]
    assert stream_rows[0]["available"] is True
    assert stream_rows[2]["available"] is False

  # Outside active setup, stderr/stdout without a process ring is unavailable.
  unattached = inspect_log_stream("audit", "stdout")
  assert unattached.available is False
  assert unattached.source == "none"

  # Persistent log file inspection & read_log_snapshot work per-stream.
  audit_file = tmp_path / "logs" / "audit.log"
  audit_file.parent.mkdir(parents=True, exist_ok=True)
  audit_file.write_text("line1\nline2\n", encoding="utf-8")
  avail_file = inspect_log_stream("audit", audit_file)
  assert avail_file.available is True
  assert avail_file.source == "file"
  assert avail_file.label == "audit.log"
  snap_file = read_log_snapshot("audit", audit_file)
  assert snap_file.line_count == 2
  assert "line1" in snap_file.content
