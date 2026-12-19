"""End-to-end tests for Bellhop Alpine Docker packaging and runtime.

Covers:
  1. Static contract validation of `Dockerfile`, `docker/entrypoint.sh`,
     `docker/config.docker.yaml`, `docker-compose.example.yml`, and
     `.env.example`.
  2. Live subprocess end-to-end execution of `docker/entrypoint.sh` driving both
     `bellhop run --skip validate` and `bellhop serve` against
     `FakeXtreamServer`
     with surfaced login credentials, `TZ`, isolated mount dirs, and `SIGTERM`.
  3. Live `docker build` + `docker run` container end-to-end test (executed
     automatically whenever a Docker/Podman daemon is available; skipped cleanly
     in environments without a container runtime).
"""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import socket
import stat
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
import yaml

from bellhop.common.accounts import STREAM_CREDENTIAL_LENGTH
from bellhop.common.http_utils import UPSTREAM_ERRORS
from bellhop.common.ipc import SERVE_SOCKET_FILENAME, PipelineLock
from bellhop.config import load_config
from tests.conftest import make_mock_sd_lineup_payload, write_mock_sd_snapshot
from tests.fake_xtream_server import (
  FakeProgram,
  FakeStreamDef,
  FakeXtreamServer,
)
from tests.http_mock import TestHttpClient

REPO_ROOT = Path(__file__).resolve().parents[1]


def _pick_free_port() -> int:
  with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
    sock.bind(("127.0.0.1", 0))
    return int(sock.getsockname()[1])


def _detect_container_cli() -> str | None:
  for cli in ("docker", "podman"):
    binary = shutil.which(cli)
    if not binary:
      continue
    probe = subprocess.run(
      [binary, "info"],
      capture_output=True,
      text=True,
      check=False,
      timeout=10,
    )
    if probe.returncode == 0:
      return binary
  return None


def test_dockerfile_compose_and_env_contract(tmp_path: Path) -> None:
  dockerfile = (REPO_ROOT / "Dockerfile").read_text(encoding="utf-8")
  assert "FROM node:22-alpine AS frontend-builder" in dockerfile
  assert "FROM python:3.13-alpine AS iptv-org-builder" in dockerfile
  assert "FROM python:3.13-alpine AS runtime" in dockerfile
  assert "COPY package.json package-lock.json tsconfig.json ./" in dockerfile
  assert "COPY third_party/iptv_org ./third_party/iptv_org" in dockerfile
  assert (
    "COPY --from=iptv-org-builder /build/out/ ./src/bellhop/data/iptv_org/"
    in dockerfile
  )
  assert "npm ci --no-audit --no-fund" in dockerfile
  assert "ARG INSTALL_FFMPEG=1" in dockerfile
  assert "ARG BELLHOP_VERSION=unknown" in dockerfile
  assert "ARG BELLHOP_REVISION=unknown" in dockerfile
  assert "ARG BELLHOP_BUILD_DATE=unknown" in dockerfile
  assert 'ARG BELLHOP_SOURCE=""' in dockerfile
  assert "org.opencontainers.image.version" in dockerfile
  assert "org.opencontainers.image.revision" in dockerfile
  assert "org.opencontainers.image.created" in dockerfile
  assert "org.opencontainers.image.source" in dockerfile
  assert (
    "COPY VERSION pyproject.toml requirements.lock README.md LICENSE NOTICE ./"
    in dockerfile
  )
  assert "BELLHOP_BUILD_REVISION" in dockerfile
  assert "pip install --no-cache-dir -r requirements.lock" in dockerfile
  assert "pip install --no-cache-dir --no-deps ." in dockerfile
  for pkg in ("tzdata", "su-exec", "rsvg-convert", "ffmpeg", "ca-certificates"):
    assert pkg in dockerfile
  for mount in (
    "/config",
    "/data/state",
    "/data/cache",
    "/data/output",
    "/data/logs",
  ):
    assert mount in dockerfile
  assert "ENV TZ=UTC" in dockerfile
  assert "PUID=1000" in dockerfile
  assert "PGID=1000" in dockerfile
  assert "/health" in dockerfile
  assert "/api/auth/status" not in dockerfile
  assert "c.serve.web_port if c.serve.web.enabled else c.serve.xtream_port" in (
    dockerfile
  )
  assert 'CMD ["bellhop", "serve"]' in dockerfile
  assert "bellhop-web" not in dockerfile

  dockerignore = (REPO_ROOT / ".dockerignore").read_text(encoding="utf-8")
  assert "scripts/" in dockerignore
  assert "src/bellhop/data/iptv_org/*.json.gz" in dockerignore
  assert ".docker-build.local" in dockerignore

  version_text = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
  build_script = REPO_ROOT / "scripts" / "docker-build.sh"
  assert build_script.is_file()
  assert os.access(build_script, os.X_OK), (
    "scripts/docker-build.sh must be executable"
  )
  bash_bin = shutil.which("bash") or "bash"
  syntax_res = subprocess.run(
    [bash_bin, "-n", str(build_script)],
    capture_output=True,
    text=True,
    check=False,
  )
  assert syntax_res.returncode == 0, syntax_res.stderr

  help_res = subprocess.run(
    [str(build_script), "--help"],
    capture_output=True,
    text=True,
    check=False,
  )
  assert help_res.returncode == 0, help_res.stderr

  dry_res = subprocess.run(
    [
      str(build_script),
      "--dry-run",
      "--image",
      "exampleuser/bellhop",
      "--allow-dirty",
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert dry_res.returncode == 0, dry_res.stderr
  assert f"exampleuser/bellhop:{version_text}" in dry_res.stdout
  assert "exampleuser/bellhop:latest" in dry_res.stdout
  if (REPO_ROOT / ".git").exists():
    assert "exampleuser/bellhop:sha-" in dry_res.stdout

  unscoped_push = subprocess.run(
    [
      str(build_script),
      "--push",
      "--dry-run",
      "--image",
      "bellhop",
      "--allow-dirty",
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert unscoped_push.returncode != 0

  multiarch_no_push = subprocess.run(
    [
      str(build_script),
      "--dry-run",
      "--image",
      "exampleuser/bellhop",
      "--platform",
      "linux/amd64,linux/arm64",
      "--allow-dirty",
    ],
    capture_output=True,
    text=True,
    check=False,
  )
  assert multiarch_no_push.returncode != 0

  # Validate GitHub Actions CI workflow contracts.
  ci_workflow: dict[str, Any] = yaml.safe_load(
    (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
  )
  jobs = ci_workflow["jobs"]
  for job in jobs.values():
    for step in job["steps"]:
      uses = str(step.get("uses", ""))
      with_cfg = step.get("with", {})
      if uses.startswith("actions/setup-python@") and (
        with_cfg.get("cache") == "pip"
      ):
        dep_path = str(with_cfg.get("cache-dependency-path", ""))
        assert "requirements.lock" in dep_path

  lint_runs = "\n".join(
    str(step.get("run", "")) for step in jobs["lint-typecheck-test"]["steps"]
  )
  assert "chmod -R go-w" in lint_runs
  assert 'pytest -m "not docker"' in lint_runs

  docker_job_steps = jobs["docker-e2e"]["steps"]
  docker_runs = "\n".join(str(step.get("run", "")) for step in docker_job_steps)
  assert "pytest -m docker --no-cov" in docker_runs
  assert any(
    step.get("env", {}).get("BELLHOP_REQUIRE_DOCKER") == "1"
    for step in docker_job_steps
  )

  # Validate POSIX shell syntax and executable bit of docker/entrypoint.sh &
  # bellhop-shim.sh.
  for script_name in ("entrypoint.sh", "bellhop-shim.sh"):
    script_path = REPO_ROOT / "docker" / script_name
    assert script_path.is_file()
    assert os.access(script_path, os.X_OK), (
      f"docker/{script_name} must be executable"
    )
    sh_check = subprocess.run(
      ["sh", "-n", str(script_path)],
      capture_output=True,
      text=True,
      check=False,
    )
    assert sh_check.returncode == 0, (
      f"{script_name} syntax error: {sh_check.stderr}"
    )

  entrypoint_text = (REPO_ROOT / "docker" / "entrypoint.sh").read_text(
    encoding="utf-8"
  )
  assert "chown -R" not in entrypoint_text
  assert "chmod 700 /data" not in entrypoint_text
  assert "find " in entrypoint_text
  assert "refusing to run as root" in entrypoint_text

  # Validate docker-compose.example.yml structure & runtime env (no secrets).
  compose: dict[str, Any] = yaml.safe_load(
    (REPO_ROOT / "docker-compose.example.yml").read_text(encoding="utf-8")
  )
  svc = compose["services"]["bellhop"]
  assert ".env" in svc["env_file"]
  env_map = svc["environment"]
  for key in (
    "TZ",
    "PUID",
    "PGID",
    "BELLHOP_CONFIG_DIR",
    "BELLHOP_STATE_DIR",
    "BELLHOP_CACHE_DIR",
    "BELLHOP_OUTPUT_DIR",
    "BELLHOP_LOG_DIR",
    "BELLHOP_CONFIG",
  ):
    assert key in env_map, f"Missing {key} in docker-compose.example.yml"
  for legacy_key in (
    "BELLHOP_WEB_USERNAME",
    "BELLHOP_WEB_PASSWORD",
    "BELLHOP_SERVE_USERNAME",
    "BELLHOP_SERVE_PASSWORD",
    "XTREAM_SERVER_URL",
    "XTREAM_USERNAME",
    "XTREAM_PASSWORD",
  ):
    assert legacy_key not in env_map, (
      f"Legacy secret env var {legacy_key} must not exist in docker-compose.example.yml"
    )

  volumes = svc["volumes"]
  for target in (
    ":/config",
    ":/data/state",
    ":/data/cache",
    ":/data/output",
    ":/data/logs",
  ):
    assert any(target in str(v) for v in volumes), (
      f"Missing {target} mount in docker-compose.example.yml"
    )

  # Validate .env.example exposes ONLY runtime settings (zero secrets).
  env_example = (REPO_ROOT / ".env.example").read_text(encoding="utf-8")
  for key in ("TZ=", "PUID=", "PGID=", "BELLHOP_PORT="):
    assert key in env_example, f"Missing {key} in .env.example"
  for legacy_key in (
    "BELLHOP_WEB_USERNAME",
    "BELLHOP_WEB_PASSWORD",
    "BELLHOP_SERVE_USERNAME",
    "BELLHOP_SERVE_PASSWORD",
    "XTREAM_SERVER_URL",
    "XTREAM_USERNAME",
    "XTREAM_PASSWORD",
  ):
    assert legacy_key not in env_example, (
      f"Legacy secret env var {legacy_key} must not exist in .env.example"
    )

  # Validate docker/config.docker.yaml + credentials.docker.yaml seed cleanly.
  seeded_creds = tmp_path / "credentials.yaml"
  seeded_creds.write_text(
    (REPO_ROOT / "docker" / "credentials.docker.yaml").read_text(
      encoding="utf-8"
    ),
    encoding="utf-8",
  )
  seeded_cfg = tmp_path / "config.yaml"
  seeded_cfg.write_text(
    (REPO_ROOT / "docker" / "config.docker.yaml")
    .read_text(encoding="utf-8")
    .replace('"/config/credentials.yaml"', f'"{seeded_creds}"'),
    encoding="utf-8",
  )
  cfg = load_config(seeded_cfg)
  assert cfg.validation.enabled is True
  assert len(cfg.accounts) == 1
  acct = cfg.accounts[0]
  assert acct.account_id == "admin"
  assert acct.email == "admin@example.com"
  assert acct.web_password_hash.startswith("scrypt$")
  assert "change_me_web" not in seeded_creds.read_text(encoding="utf-8")
  assert len(acct.xtream_username) == STREAM_CREDENTIAL_LENGTH
  assert len(acct.xtream_password) == STREAM_CREDENTIAL_LENGTH
  assert cfg.xtream.server_url == "http://provider.example:8080"
  assert str(cfg.state.state_dir) == "/data/state"
  assert str(cfg.xtream.cache_dir) == "/data/cache"
  assert str(cfg.output.xtream_dir) == "/data/output/xtream"
  assert str(cfg.log_dir) == "/data/logs"


def test_requirements_lock_and_vendored_player_provenance() -> None:
  """Verify pinned `requirements.lock` and vendor SHA-256 digests."""
  import hashlib
  import importlib.metadata as md
  import re

  lock_path = REPO_ROOT / "requirements.lock"
  assert lock_path.is_file()
  locked: dict[str, str] = {}
  for raw_line in lock_path.read_text(encoding="utf-8").splitlines():
    line = raw_line.strip()
    if not line or line.startswith("#"):
      continue
    spec_part = line.split(";", 1)[0].strip()
    assert "==" in spec_part, f"Unpinned entry in requirements.lock: {line}"
    pkg_name, pkg_ver = spec_part.split("==", 1)
    norm_name = re.sub(r"[-_.]+", "-", pkg_name.strip()).lower()
    locked[norm_name] = pkg_ver.strip()
    # If marker applies to the running interpreter, verify .venv matches
    # lockfile.
    if ";" not in line or (sys.version_info < (3, 11)):
      installed_ver = md.version(pkg_name.strip())
      assert installed_ver == pkg_ver.strip(), (
        f"requirements.lock pins {pkg_name}=={pkg_ver}, "
        f"but .venv has {installed_ver}"
      )

  for required_pkg in (
    "aiohttp",
    "pillow",
    "pyyaml",
    "rich",
    "ruamel-yaml",
  ):
    assert required_pkg in locked, (
      f"Missing top-level runtime dependency {required_pkg} in requirements.lock"
    )
  assert "python-dotenv" not in locked

  vendor_dir = REPO_ROOT / "src" / "bellhop" / "web" / "static" / "vendor"
  versions_md = (vendor_dir / "VERSIONS.md").read_text(encoding="utf-8")
  assert "Apache-2.0" in versions_md

  rows = re.findall(
    r"^\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*`([^`]+)`\s*\|\s*([^|]+?)\s*\|"
    r"\s*([^|]+?)\s*\|\s*`(\d+)`\s*\|\s*`([0-9a-f]{64})`\s*\|$",
    versions_md,
    re.MULTILINE,
  )
  by_file = {
    fname: (ver, int(size_s), sha)
    for fname, _lib, ver, _lic, _url, size_s, sha in rows
  }
  assert set(by_file) == {"mpegts.js", "hls.min.js"}

  for fname, (ver, expected_bytes, expected_sha) in by_file.items():
    raw_bytes = (vendor_dir / fname).read_bytes()
    actual_sha = hashlib.sha256(raw_bytes).hexdigest()
    assert len(raw_bytes) == expected_bytes, (
      f"{fname} byte size mismatch: expected {expected_bytes}, got {len(raw_bytes)}"
    )
    assert actual_sha == expected_sha, (
      f"{fname} SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
    )
    assert ver in raw_bytes.decode("utf-8", errors="replace")


@pytest.mark.slow
@pytest.mark.asyncio
async def test_container_entrypoint_end_to_end_pipeline_and_serve(
  tmp_path: Path,
) -> None:
  """Execute `docker/entrypoint.sh` E2E with isolated mount volumes."""
  now_ts = int(time.time())
  fake_xtream = FakeXtreamServer(
    username="up_user",
    password="up_secret",
    categories=[
      {"category_id": "10", "category_name": "CANADA FR"},
      {"category_id": "20", "category_name": "CANADA SPORTS"},
    ],
    streams=[
      FakeStreamDef(
        stream_id=710101,
        name="CA-FR: ICI RADIO-CANADA MONTREAL HD",
        category_id="10",
        epg_channel_id="ICITeleMontreal.ca",
      )
    ],
    static_files={
      "/mock_logos/cbft.svg": (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80">'
        b'<path d="M10 32 H70 V48 H10 Z M32 10 H48 V70 H32 Z" '
        b'fill="#111111"/></svg>',
        "image/svg+xml",
      )
    },
    programs=[
      FakeProgram(
        channel_id="ICITeleMontreal.ca",
        title="Le Téléjournal Montréal",
        description="Bulletin de nouvelles.",
        start_ts=now_ts - 600,
        stop_ts=now_ts + 1800,
      )
    ],
  )
  await fake_xtream.start()

  serve_proc: subprocess.Popen[str] | None = None
  try:
    cfg_dir = tmp_path / "config"
    state_dir = tmp_path / "data" / "state"
    cache_dir = tmp_path / "data" / "cache"
    output_dir = tmp_path / "data" / "output"
    log_dir = tmp_path / "logs"
    port = _pick_free_port()

    # Build a minimal container-layout default config template for entrypoint
    # seeding and pre-seed the Schedules Direct lineup snapshot.
    write_mock_sd_snapshot(
      state_dir,
      make_mock_sd_lineup_payload(
        lineup_id="CAN-0000001-X",
        provider="Sample Fiber TV",
        market="Montréal, QC",
        postal_prefix="H3B",
        stations=[
          {
            "stationID": "10101",
            "name": "ICI Radio-Canada Télé (Montréal)",
            "callsign": "CBFTDT",
            "affiliate": "SRC",
            "broadcastLanguage": ["fr"],
            "descriptionLanguage": ["fr"],
            "broadcaster": {
              "city": "Montréal",
              "state": "QC",
              "country": "CAN",
            },
          }
        ],
        channel_map=[
          {"stationID": "10101", "channel": "101"},
          {"stationID": "10101", "channel": "1101"},
        ],
      ),
    )

    default_tpl = tmp_path / "config.docker.test.yaml"
    tpl_text = (REPO_ROOT / "docker" / "config.docker.yaml").read_text(
      encoding="utf-8"
    )
    tpl_text = (
      tpl_text.replace(
        '"/config/credentials.yaml"', f'"{cfg_dir / "credentials.yaml"}"'
      )
      .replace('"/data/cache"', f'"{cache_dir}"')
      .replace(
        '"/data/state/channel_mapping.json"',
        f'"{state_dir / "channel_mapping.json"}"',
      )
      .replace('"/data/state"', f'"{state_dir}"')
      .replace(
        '"/data/output/lineup_report.json"',
        f'"{output_dir / "lineup_report.json"}"',
      )
      .replace('"/data/output/xtream"', f'"{output_dir / "xtream"}"')
      .replace('"/data/logs"', f'"{log_dir}"')
      .replace(
        '"http://provider.example:8080"',
        f'"{fake_xtream.base_url}"',
      )
      .replace(
        '  host: "0.0.0.0"\n  port: 8080',
        f'  host: "127.0.0.1"\n  port: {port}',
      )
      .replace(
        "  validation:\n"
        "    # Live stream probing coordinates with active viewers via "
        "`TunerUsageTracker`.\n"
        "    enabled: true",
        "  validation:\n    enabled: false",
      )
      .replace(
        "  logos:\n    enabled: true",
        "  logos:\n    enabled: false",
      )
    )
    default_tpl.write_text(tpl_text, encoding="utf-8")

    default_creds_tpl = tmp_path / "credentials.docker.test.yaml"
    default_creds_tpl.write_text(
      """\
accounts:
  e2e_admin:
    email: "e2e_admin@example.com"
    web_password: "e2e_web_password"
    xtream_username: "e2e_xt_user"
    xtream_password: "e2e_xt_password"
    upstream_username: "up_user"
    upstream_password: "up_secret"
    pipeline: true
""",
      encoding="utf-8",
    )

    venv_bin = str(Path(sys.executable).parent)
    env = os.environ.copy()
    env.update(
      {
        "PATH": f"{venv_bin}:{env.get('PATH', '')}",
        "TZ": "America/New_York",
        "BELLHOP_CONFIG_DIR": str(cfg_dir),
        "BELLHOP_STATE_DIR": str(state_dir),
        "BELLHOP_CACHE_DIR": str(cache_dir),
        "BELLHOP_OUTPUT_DIR": str(output_dir),
        "BELLHOP_LOG_DIR": str(log_dir),
        "BELLHOP_CONFIG": str(cfg_dir / "config.yaml"),
        "BELLHOP_DEFAULT_CONFIG": str(default_tpl),
        "BELLHOP_DEFAULT_CREDENTIALS": str(default_creds_tpl),
      }
    )

    entrypoint = str(REPO_ROOT / "docker" / "entrypoint.sh")

    # 1. First invocation seeds /config/{config,credentials}.yaml and runs
    #    pipeline via entrypoint without `--skip validate` (opt-in default).
    run_proc = await asyncio.to_thread(
      subprocess.run,
      [entrypoint, "bellhop", "run", "--quiet"],
      cwd=REPO_ROOT,
      env=env,
      capture_output=True,
      text=True,
      check=False,
      timeout=30,
    )
    assert run_proc.returncode == 0, (
      f"entrypoint bellhop run failed:\n{run_proc.stdout}\n{run_proc.stderr}"
    )
    assert (cfg_dir / "config.yaml").is_file()
    assert (cfg_dir / "credentials.yaml").is_file()
    assert log_dir.is_dir()
    assert "e2e_web_password" not in (cfg_dir / "credentials.yaml").read_text(
      encoding="utf-8"
    )
    assert (state_dir / "channel_mapping.json").is_file()
    assert (output_dir / "lineup_report.json").is_file()
    assert (output_dir / "xtream" / "bellhop_xtream_playlist.json").is_file()
    assert not (output_dir / "bellhop.m3u8").exists()

    # 2. Launch `entrypoint.sh` with default CMD (`bellhop serve`) and verify
    #    HTTP E2E.
    serve_proc = subprocess.Popen(
      [entrypoint, "bellhop", "serve", "--quiet"],
      cwd=REPO_ROOT,
      env=env,
      stdout=subprocess.PIPE,
      stderr=subprocess.PIPE,
      text=True,
    )

    base_url = f"http://127.0.0.1:{port}"
    async with TestHttpClient(
      base_url=base_url, follow_redirects=False, timeout=5.0
    ) as client:
      # Poll `/api/auth/status` until the HTTP server is ready.
      ready = False
      for _ in range(50):
        try:
          r = await client.get("/api/auth/status")
          if r.status_code == 200:
            data = r.json()
            assert data["auth_required"] is True
            assert data["authenticated"] is False
            ready = True
            break
        except UPSTREAM_ERRORS:
          await asyncio.sleep(0.1)
      assert ready, "bellhop serve did not become healthy in time"

      # Unauthenticated `/` redirects to `/login`, while logo/favicon/prefs are
      # public.
      root_r = await client.get("/")
      assert root_r.status_code == 302
      assert root_r.headers["location"] == "/login"
      assert (await client.get("/static/bellhop-logo.svg")).status_code == 200
      assert (await client.get("/favicon.ico")).status_code == 200
      assert (await client.get("/static/prefs.js")).status_code == 200

      # Authenticate with seeded credentials.yaml account.
      login_r = await client.post(
        "/api/auth/login",
        json={
          "email": "e2e_admin@example.com",
          "password": "e2e_web_password",
        },
      )
      assert login_r.status_code == 200
      assert login_r.json()["authenticated"] is True
      assert login_r.json()["email"] == "e2e_admin@example.com"

      acct_r = await client.get("/api/account")
      assert acct_r.status_code == 200
      assert acct_r.json()["xtream_username"] == "e2e_xt_user"
      assert (await client.get("/api/config")).status_code == 404

      lineup_r = await client.get("/api/lineup")
      assert lineup_r.status_code == 200
      channels = lineup_r.json()["channels"]
      assert len(channels) == 2
      assert {ch["chno"] for ch in channels} == {101, 1101}
      assert {ch["channel_id"] for ch in channels} == {"10101"}
      distinct_r = await client.get("/api/lineup?category=distinct")
      assert distinct_r.status_code == 200
      assert [ch["chno"] for ch in distinct_r.json()["channels"]] == [1101]

      # Stream live MPEG-TS through single-tuner relay.
      async with client.stream("GET", "/api/stream/1101.ts?client=e2e") as st:
        assert st.status_code == 200
        first_chunk = b""
        async for chunk in st.aiter_bytes():
          first_chunk += chunk
          if len(first_chunk) >= 188:
            break
        assert first_chunk[0] == 0x47

      # Passthrough Xtream API honors credentials.yaml & dynamic M3U8.
      xt_r = await client.get(
        "/player_api.php",
        params={"username": "e2e_xt_user", "password": "e2e_xt_password"},
      )
      assert xt_r.status_code == 200
      assert xt_r.json()["user_info"]["auth"] == 1

      m3u_r = await client.get(
        "/get.php",
        params={
          "username": "e2e_xt_user",
          "password": "e2e_xt_password",
          "type": "m3u_plus",
        },
      )
      assert m3u_r.status_code == 200
      assert "/live/e2e_xt_user/e2e_xt_password/1101.ts" in m3u_r.text

      epg_r = await client.get(
        "/xmltv.php",
        params={"username": "e2e_xt_user", "password": "e2e_xt_password"},
      )
      assert epg_r.status_code == 200
      assert "Le Téléjournal Montréal" in epg_r.text
      assert "up_secret" not in epg_r.text

      sock_path = cache_dir / SERVE_SOCKET_FILENAME
      assert sock_path.exists()
      assert stat.S_IMODE(sock_path.stat().st_mode) == 0o600
      h1 = (await client.get("/api/health")).json()
      assert h1["channel_count"] == 2

      # 2b. Verify writer lock contention rejects a competing mutating run
      #     (exit 3) while `bellhop serve` continues serving reads cleanly.
      with PipelineLock(state_dir / "pipeline.lock", metadata={"test": True}):
        busy_proc = await asyncio.to_thread(
          subprocess.run,
          [entrypoint, "bellhop", "run", "--quiet"],
          cwd=REPO_ROOT,
          env=env,
          capture_output=True,
          text=True,
          check=False,
          timeout=15,
        )
        assert busy_proc.returncode == 3
        assert (await client.get("/api/lineup")).status_code == 200

      # 2c. Mutate upstream catalog, SD lineup, & EPG, then run another
      #     `entrypoint.sh bellhop run` and verify live IPC auto-reload.
      fake_xtream.streams.append(
        FakeStreamDef(
          stream_id=710401,
          name="CA-EN: TSN 1 FHD",
          category_id="20",
          epg_channel_id="TSN1.ca",
        )
      )
      fake_xtream.programs = [
        FakeProgram(
          channel_id="ICITeleMontreal.ca",
          title="Le Téléjournal v2",
          description="Edition soir.",
          start_ts=now_ts - 600,
          stop_ts=now_ts + 1800,
        ),
        FakeProgram(
          channel_id="TSN1.ca",
          title="SportsCentre Live",
          description="Live scores.",
          start_ts=now_ts - 600,
          stop_ts=now_ts + 1800,
        ),
      ]
      write_mock_sd_snapshot(
        state_dir,
        make_mock_sd_lineup_payload(
          lineup_id="CAN-0000001-X",
          provider="Sample Fiber TV",
          market="Montréal, QC",
          postal_prefix="H3B",
          stations=[
            {
              "stationID": "10101",
              "name": "ICI Radio-Canada Télé (Montréal)",
              "callsign": "CBFTDT",
              "affiliate": "SRC",
              "broadcastLanguage": ["fr"],
              "descriptionLanguage": ["fr"],
              "broadcaster": {
                "city": "Montréal",
                "state": "QC",
                "country": "CAN",
              },
            },
            {
              "stationID": "10401",
              "name": "TSN1 HD",
              "callsign": "TSN1HD",
              "affiliate": "TSN",
              "broadcastLanguage": ["en"],
              "descriptionLanguage": ["en"],
              "isHD": True,
            },
          ],
          channel_map=[
            {"stationID": "10101", "channel": "1101"},
            {"stationID": "10401", "channel": "1401"},
          ],
        ),
      )

      refresh_proc = await asyncio.to_thread(
        subprocess.run,
        [
          entrypoint,
          "bellhop",
          "run",
          "--force-refresh",
          "catalog,epg",
          "--quiet",
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=30,
      )
      assert refresh_proc.returncode == 0, (
        f"IPC reload run failed:\n{refresh_proc.stdout}\n{refresh_proc.stderr}"
      )

      h2 = (await client.get("/api/health")).json()
      assert h2["channel_count"] == 2
      assert h2["lineup_updated_at"] > h1["lineup_updated_at"]

      l2 = (await client.get("/api/lineup")).json()
      by_chno = {ch["chno"]: ch for ch in l2["channels"]}
      assert by_chno[1101]["now_playing"]["title"] == "Le Téléjournal v2"
      assert by_chno[1401]["now_playing"]["title"] == "SportsCentre Live"

      xt_streams2 = await client.get(
        "/player_api.php",
        params={
          "username": "e2e_xt_user",
          "password": "e2e_xt_password",
          "action": "get_live_streams",
        },
      )
      assert xt_streams2.status_code == 200
      assert {int(s["stream_id"]) for s in xt_streams2.json()} == {
        1101,
        1401,
      }

      m3u2 = await client.get(
        "/get.php",
        params={
          "username": "e2e_xt_user",
          "password": "e2e_xt_password",
          "type": "m3u_plus",
        },
      )
      assert m3u2.status_code == 200
      assert "/live/e2e_xt_user/e2e_xt_password/1401.ts" in m3u2.text

      epg2 = await client.get(
        "/xmltv.php",
        params={"username": "e2e_xt_user", "password": "e2e_xt_password"},
      )
      assert epg2.status_code == 200
      assert "Le Téléjournal v2" in epg2.text
      assert "SportsCentre Live" in epg2.text

    # 3. Send SIGTERM (just like `docker stop`) and verify clean exit 0.
    serve_proc.send_signal(signal.SIGTERM)
    exit_code = await asyncio.to_thread(serve_proc.wait, 10)
    assert exit_code == 0, f"Expected clean SIGTERM exit 0, got {exit_code}"
  finally:
    if serve_proc is not None:
      if serve_proc.poll() is None:
        serve_proc.terminate()
        serve_proc.wait(timeout=5)
      if serve_proc.stdout is not None:
        serve_proc.stdout.close()
      if serve_proc.stderr is not None:
        serve_proc.stderr.close()
    await fake_xtream.stop()


@pytest.mark.docker
@pytest.mark.slow
@pytest.mark.asyncio
async def test_docker_image_build_and_container_e2e(tmp_path: Path) -> None:
  """Build real Alpine Docker image and test against FakeXtreamServer."""
  container_cli = _detect_container_cli()
  if container_cli is None:
    if os.environ.get("BELLHOP_REQUIRE_DOCKER") == "1":
      pytest.fail(
        "BELLHOP_REQUIRE_DOCKER=1 set, but no working docker/podman daemon was found."
      )
    pytest.skip("docker/podman daemon not available in this environment")

  image_tag = "bellhop:e2e-test"
  container_name = f"bellhop-e2e-{int(time.time())}"
  build = await asyncio.to_thread(
    subprocess.run,
    [container_cli, "build", "-t", image_tag, "."],
    cwd=REPO_ROOT,
    capture_output=True,
    text=True,
    check=False,
    timeout=300,
  )
  assert build.returncode == 0, f"Container build failed:\n{build.stderr}"

  # Start a live FakeXtreamServer on the host reachable from inside the
  # container.
  now_ts = int(time.time())
  fake_xtream = FakeXtreamServer(
    host="0.0.0.0",
    public_host="host.docker.internal",
    username="up_user",
    password="up_secret",
    max_connections=1,
    enforce_max_connections=True,
    categories=[
      {"category_id": "10", "category_name": "CANADA FR"},
      {"category_id": "20", "category_name": "CANADA SPORTS"},
    ],
    streams=[
      FakeStreamDef(
        stream_id=710101,
        name="CA-FR: ICI RADIO-CANADA MONTREAL HD",
        category_id="10",
        epg_channel_id="ICITeleMontreal.ca",
      ),
    ],
    static_files={
      "/mock_logos/cbft.svg": (
        b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80">'
        b'<path d="M10 32 H70 V48 H10 Z M32 10 H48 V70 H32 Z" '
        b'fill="#111111"/></svg>',
        "image/svg+xml",
      )
    },
    programs=[
      FakeProgram(
        channel_id="ICITeleMontreal.ca",
        title="Le Téléjournal Montréal",
        description="Bulletin de nouvelles national.",
        start_ts=now_ts - 600,
        stop_ts=now_ts + 1800,
      ),
    ],
  )
  await fake_xtream.start()

  cfg_dir = tmp_path / "config"
  state_dir = tmp_path / "state"
  cache_dir = tmp_path / "cache"
  output_dir = tmp_path / "output"
  log_dir = tmp_path / "logs"
  for d in (cfg_dir, state_dir, cache_dir, output_dir, log_dir):
    d.mkdir(parents=True, exist_ok=True)

  host_port = _pick_free_port()
  uid = os.getuid()
  gid = os.getgid()

  try:
    start = await asyncio.to_thread(
      subprocess.run,
      [
        container_cli,
        "run",
        "-d",
        "--name",
        container_name,
        "--add-host=host.docker.internal:host-gateway",
        "-p",
        f"127.0.0.1:{host_port}:8080",
        "-e",
        "TZ=America/New_York",
        "-e",
        f"PUID={uid}",
        "-e",
        f"PGID={gid}",
        "-v",
        f"{cfg_dir}:/config",
        "-v",
        f"{state_dir}:/data/state",
        "-v",
        f"{cache_dir}:/data/cache",
        "-v",
        f"{output_dir}:/data/output",
        "-v",
        f"{log_dir}:/data/logs",
        image_tag,
      ],
      capture_output=True,
      text=True,
      check=False,
      timeout=30,
    )
    assert start.returncode == 0, f"Container start failed:\n{start.stderr}"

    # Verify auto-seeded config & credentials, PUID/PGID ownership, and TZ
    async with TestHttpClient(
      base_url=f"http://127.0.0.1:{host_port}",
      follow_redirects=False,
      timeout=10.0,
    ) as init_client:
      # 1. Wait for `/api/auth/status` & `/health` HTTP readiness.
      ready = False
      for _ in range(60):
        try:
          r = await init_client.get("/api/auth/status")
          if r.status_code == 200 and r.json()["auth_required"] is True:
            assert (await init_client.get("/health")).status_code == 200
            ready = True
            break
        except UPSTREAM_ERRORS:
          await asyncio.sleep(0.25)
      if not ready:
        logs = subprocess.run(
          [container_cli, "logs", container_name],
          capture_output=True,
          text=True,
          check=False,
        )
        pytest.fail(
          f"Bellhop container did not respond on /api/auth/status.\n"
          f"STDOUT:\n{logs.stdout}\nSTDERR:\n{logs.stderr}"
        )

      # 2. Verify auto-seeded config.yaml + credentials.yaml, ownership, and TZ.
      seeded = cfg_dir / "config.yaml"
      seeded_creds = cfg_dir / "credentials.yaml"
      assert seeded.is_file()
      assert seeded_creds.is_file()
      for fpath in (seeded, seeded_creds):
        st = fpath.stat()
        assert st.st_uid == uid
        assert st.st_gid == gid
      assert "change_me_web" not in seeded_creds.read_text(encoding="utf-8")

      # Initial seeded account logs in via email & checks /api/account
      # (/api/config -> 404).
      init_login = await init_client.post(
        "/api/auth/login",
        json={"email": "admin@example.com", "password": "change_me_web"},
      )
      assert init_login.status_code == 200
      assert (await init_client.get("/api/account")).status_code == 200
      assert (await init_client.get("/api/config")).status_code == 404

      # Configure live provider & test credentials in mounted config files.
      # Disable live ffprobe validation because FakeXtreamServer emits
      # synthetic MPEG-TS packets rather than decodable H.264/AAC frames.
      seeded.write_text(
        seeded.read_text(encoding="utf-8")
        .replace('"http://provider.example:8080"', f'"{fake_xtream.base_url}"')
        .replace("timeout_sec: 10.0", "timeout_sec: 1.5")
        .replace(
          "  validation:\n"
          "    # Live stream probing coordinates with active viewers via "
          "`TunerUsageTracker`.\n"
          "    enabled: true",
          "  validation:\n    enabled: false",
        ),
        encoding="utf-8",
      )
      seeded.chmod(0o600)
      seeded_creds.write_text(
        """\
accounts:
  container_admin:
    email: "container_admin@example.com"
    web_password: "container_pw"
    xtream_username: "container_xt"
    xtream_password: "container_xt_pw"
    upstream_username: "up_user"
    upstream_password: "up_secret"
    pipeline: true
""",
        encoding="utf-8",
      )
      seeded_creds.chmod(0o600)
      write_mock_sd_snapshot(
        state_dir,
        make_mock_sd_lineup_payload(
          lineup_id="CAN-0000001-X",
          provider="Sample Fiber TV",
          market="Montréal, QC",
          postal_prefix="H3B",
          stations=[
            {
              "stationID": "10101",
              "name": "ICI Radio-Canada Télé (Montréal)",
              "callsign": "CBFTDT",
              "affiliate": "SRC",
              "broadcastLanguage": ["fr"],
              "descriptionLanguage": ["fr"],
              "broadcaster": {
                "city": "Montréal",
                "state": "QC",
                "country": "CAN",
              },
              "stationLogo": [
                {
                  "URL": f"{fake_xtream.base_url}/mock_logos/cbft.svg",
                  "width": 80,
                  "height": 80,
                }
              ],
            },
          ],
          channel_map=[
            {"stationID": "10101", "channel": "101"},
            {"stationID": "10101", "channel": "1101"},
          ],
        ),
      )

    async with TestHttpClient(
      base_url=f"http://127.0.0.1:{host_port}",
      follow_redirects=False,
      timeout=10.0,
    ) as client:
      tz_check = await asyncio.to_thread(
        subprocess.run,
        [container_cli, "exec", container_name, "date", "+%Z"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
      )
      assert tz_check.returncode == 0
      assert tz_check.stdout.strip() in {"EST", "EDT"}

      rsvg_check = await asyncio.to_thread(
        subprocess.run,
        [container_cli, "exec", container_name, "rsvg-convert", "--version"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
      )
      assert rsvg_check.returncode == 0, rsvg_check.stderr

      # 3. Run the 5-phase pipeline via plain `docker exec` (NO `-u` flag!):
      # `docker exec` starts as uid 0, and `/usr/local/bin/bellhop` must
      # auto-drop
      #    privileges to PUID:PGID so volume files are never created as root.
      raw_exec_id = await asyncio.to_thread(
        subprocess.run,
        [container_cli, "exec", container_name, "id", "-u"],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
      )
      assert raw_exec_id.stdout.strip() == "0"

      perm_check = await asyncio.to_thread(
        subprocess.run,
        [
          container_cli,
          "exec",
          container_name,
          "stat",
          "-c",
          "%a",
          "/config",
          "/data/state",
          "/data/cache",
          "/data/output",
          "/data/logs",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
      )
      assert perm_check.returncode == 0
      assert perm_check.stdout.strip().splitlines() == [
        "700",
        "700",
        "700",
        "700",
        "700",
      ]

      run_pipe = await asyncio.to_thread(
        subprocess.run,
        [
          container_cli,
          "exec",
          container_name,
          "bellhop",
          "run",
          "--force-refresh",
          "epg",
          "--quiet",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
      )
      assert run_pipe.returncode == 0, (
        f"In-container `bellhop run` failed:\n{run_pipe.stdout}\n{run_pipe.stderr}"
      )

      # Verify mounted state, IPC socket, & output artifacts exist on host with
      # PUID:PGID ownership (and no legacy static bellhop.m3u8).
      mapping_file = state_dir / "channel_mapping.json"
      report_file = output_dir / "lineup_report.json"
      xt_bundle = output_dir / "xtream" / "bellhop_xtream_playlist.json"
      sock_file = cache_dir / SERVE_SOCKET_FILENAME
      for artifact in (mapping_file, report_file, xt_bundle, sock_file):
        assert artifact.exists(), f"Missing expected artifact {artifact}"
        assert artifact.stat().st_uid == uid
        assert artifact.stat().st_gid == gid
      assert stat.S_IMODE(sock_file.stat().st_mode) == 0o600
      assert (cache_dir / "logos" / "index.json").is_file()
      v1_logo_pngs = list((cache_dir / "logos" / "assets").glob("*.png"))
      assert len(v1_logo_pngs) >= 1
      for lpng in v1_logo_pngs:
        assert lpng.stat().st_uid == uid
        assert lpng.stat().st_gid == gid
      assert not (output_dir / "bellhop.m3u8").exists()
      assert "container_pw" not in seeded_creds.read_text(encoding="utf-8")

      # 4. Verify unauthenticated redirect, public brand/favicon/prefs assets,
      #    and email login.
      root_r = await client.get("/")
      assert root_r.status_code == 302
      assert root_r.headers["location"] == "/login"
      assert (await client.get("/login")).status_code == 200
      assert (await client.get("/static/bellhop-logo.svg")).status_code == 200
      assert (await client.get("/favicon.ico")).status_code == 200
      assert (await client.get("/favicon.svg")).status_code == 200
      assert (await client.get("/static/prefs.js")).status_code == 200
      assert (await client.get("/static/app.js")).status_code == 401

      login_r = await client.post(
        "/api/auth/login",
        json={
          "email": "container_admin@example.com",
          "password": "container_pw",
        },
      )
      assert login_r.status_code == 200
      assert login_r.json()["authenticated"] is True
      assert login_r.json()["account_id"] == "container_admin"

      index_r = await client.get("/")
      assert index_r.status_code == 200
      assert "/static/bellhop-logo.svg" in index_r.text
      assert "/static/prefs.js" in index_r.text
      assert (await client.get("/static/guide_logic.js")).status_code == 200

      # 5. Verify IPC-reloaded lineup + pre-committed SQLite EPG WITHOUT
      #    calling `/api/epg/refresh`.
      h1 = (await client.get("/api/health")).json()
      assert h1["channel_count"] == 2
      assert h1["epg_program_count"] == 1
      assert h1["epg_status"]["refreshing"] is False

      lineup_r = await client.get("/api/lineup")
      assert lineup_r.status_code == 200
      channels_by_chno = {ch["chno"]: ch for ch in lineup_r.json()["channels"]}
      assert 1101 in channels_by_chno
      assert (
        channels_by_chno[1101]["now_playing"]["title"]
        == "Le Téléjournal Montréal"
      )
      assert (cache_dir / "epg.sqlite3").is_file()
      v1_logo_url = channels_by_chno[1101]["logo"]

      # Verify /api/account hides upstream secrets & /api/config returns 404.
      assert (await client.get("/api/config")).status_code == 404
      acct_r = await client.get("/api/account")
      assert acct_r.status_code == 200
      acct_payload = acct_r.json()
      assert acct_payload["email"] == "container_admin@example.com"
      assert acct_payload["xtream_username"] == "container_xt"
      assert "container_pw" not in acct_r.text
      assert "up_secret" not in acct_r.text

      # 6. Verify live MPEG-TS streaming through container before live reload.
      async with client.stream("GET", "/api/stream/1101.ts?client=c1") as st_r:
        assert st_r.status_code == 200
        ts_buf = b""
        async for chunk in st_r.aiter_bytes():
          ts_buf += chunk
          if len(ts_buf) >= 188:
            break
        assert ts_buf[0] == 0x47

      # 6b. Verify cross-process writer lock rejects concurrent `docker exec
      #     bellhop run` (exit 3) while serving HTTP continues uninterrupted.
      with PipelineLock(state_dir / "pipeline.lock", metadata={"test": True}):
        busy_run = await asyncio.to_thread(
          subprocess.run,
          [container_cli, "exec", container_name, "bellhop", "run", "--quiet"],
          capture_output=True,
          text=True,
          check=False,
          timeout=15,
        )
        assert busy_run.returncode == 3
        assert (await client.get("/api/lineup")).status_code == 200

      # 6c. Mutate FakeXtreamServer (new channel, updated EPG, new logo SVG) +
      #     SD snapshot, then run `docker exec bellhop run` and verify live
      #     container auto-reloads via `/data/cache/serve.sock` & prunes PNGs.
      fake_xtream.streams.append(
        FakeStreamDef(
          stream_id=710401,
          name="CA-EN: TSN 1 FHD",
          category_id="20",
          epg_channel_id="TSN1.ca",
        )
      )
      fake_xtream.static_files = {
        "/mock_logos/cbft_v2.svg": (
          b'<svg xmlns="http://www.w3.org/2000/svg" width="80" height="80">'
          b'<circle cx="40" cy="40" r="30" fill="#0055aa"/></svg>',
          "image/svg+xml",
        )
      }
      fake_xtream.programs = [
        FakeProgram(
          channel_id="ICITeleMontreal.ca",
          title="Le Téléjournal v2",
          description="Bulletin mis à jour.",
          start_ts=now_ts - 600,
          stop_ts=now_ts + 1800,
        ),
        FakeProgram(
          channel_id="TSN1.ca",
          title="SportsCentre Live",
          description="Top sports highlights.",
          start_ts=now_ts - 600,
          stop_ts=now_ts + 1800,
        ),
      ]
      write_mock_sd_snapshot(
        state_dir,
        make_mock_sd_lineup_payload(
          lineup_id="CAN-0000001-X",
          provider="Sample Fiber TV",
          market="Montréal, QC",
          postal_prefix="H3B",
          stations=[
            {
              "stationID": "10101",
              "name": "ICI Radio-Canada Télé (Montréal)",
              "callsign": "CBFTDT",
              "affiliate": "SRC",
              "broadcastLanguage": ["fr"],
              "descriptionLanguage": ["fr"],
              "broadcaster": {
                "city": "Montréal",
                "state": "QC",
                "country": "CAN",
              },
              "stationLogo": [
                {
                  "URL": f"{fake_xtream.base_url}/mock_logos/cbft_v2.svg",
                  "width": 80,
                  "height": 80,
                }
              ],
            },
            {
              "stationID": "10401",
              "name": "TSN1 HD",
              "callsign": "TSN1HD",
              "affiliate": "TSN",
              "broadcastLanguage": ["en"],
              "descriptionLanguage": ["en"],
              "isHD": True,
            },
          ],
          channel_map=[
            {"stationID": "10101", "channel": "101"},
            {"stationID": "10101", "channel": "1101"},
            {"stationID": "10401", "channel": "1401"},
          ],
        ),
      )

      run_pipe2 = await asyncio.to_thread(
        subprocess.run,
        [
          container_cli,
          "exec",
          container_name,
          "bellhop",
          "run",
          "--force-refresh",
          "catalog,logos,epg",
          "--quiet",
        ],
        capture_output=True,
        text=True,
        check=False,
        timeout=60,
      )
      assert run_pipe2.returncode == 0, (
        f"Second in-container `bellhop run` failed:\n{run_pipe2.stdout}\n{run_pipe2.stderr}"
      )

      h2 = (await client.get("/api/health")).json()
      assert h2["channel_count"] == 3
      assert h2["epg_program_count"] == 2
      assert h2["epg_status"]["refreshing"] is False
      assert h2["lineup_updated_at"] > h1["lineup_updated_at"]

      lineup2_r = await client.get("/api/lineup")
      assert lineup2_r.status_code == 200
      channels2 = {ch["chno"]: ch for ch in lineup2_r.json()["channels"]}
      assert 1101 in channels2
      assert 1401 in channels2
      assert channels2[1101]["now_playing"]["title"] == "Le Téléjournal v2"
      assert channels2[1401]["now_playing"]["title"] == "SportsCentre Live"
      v2_logo_url = channels2[1101]["logo"]
      assert v2_logo_url != v1_logo_url
      for old_png in v1_logo_pngs:
        assert not old_png.exists(), f"Expected old logo PNG pruned: {old_png}"
      v2_pngs = list((cache_dir / "logos" / "assets").glob("*.png"))
      assert len(v2_pngs) >= 1
      for lpng in v2_pngs:
        assert lpng.stat().st_uid == uid
        assert lpng.stat().st_gid == gid

      # Single-tuner HLS preemption works on newly hot-reloaded channel 1401.
      hls_r = await client.get("/api/hls/1401/index.m3u8?client=c1")
      assert hls_r.status_code == 200
      assert "#EXTM3U" in hls_r.text
      seg_lines = [
        line.strip()
        for line in hls_r.text.splitlines()
        if line.strip() and not line.startswith("#")
      ]
      assert len(seg_lines) >= 1
      seg_r = await client.get(seg_lines[0])
      assert seg_r.status_code == 200
      assert seg_r.content[0] == 0x47
      assert fake_xtream.connection_limit_violations == 0

      # 7. Verify Passthrough Xtream Codes API & on-demand `/get.php` M3U8.
      xt_auth = await client.get(
        "/player_api.php",
        params={"username": "container_xt", "password": "container_xt_pw"},
      )
      assert xt_auth.status_code == 200
      assert xt_auth.json()["user_info"]["auth"] == 1

      xt_streams = await client.get(
        "/player_api.php",
        params={
          "username": "container_xt",
          "password": "container_xt_pw",
          "action": "get_live_streams",
        },
      )
      assert xt_streams.status_code == 200
      stream_ids = {int(s["stream_id"]) for s in xt_streams.json()}
      assert 1101 in stream_ids
      assert 1401 in stream_ids
      cbft_stream = next(
        s for s in xt_streams.json() if int(s["stream_id"]) == 1101
      )
      assert "/logos/" in cbft_stream["stream_icon"]
      logo_r = await client.get(urlsplit(cbft_stream["stream_icon"]).path)
      assert logo_r.status_code == 200
      assert logo_r.headers["content-type"].startswith("image/png")

      xt_m3u = await client.get(
        "/get.php",
        params={
          "username": "container_xt",
          "password": "container_xt_pw",
          "type": "m3u_plus",
        },
      )
      assert xt_m3u.status_code == 200
      assert "/live/container_xt/container_xt_pw/1101.ts" in xt_m3u.text
      assert "/live/container_xt/container_xt_pw/1401.ts" in xt_m3u.text

      xt_epg = await client.get(
        "/xmltv.php",
        params={"username": "container_xt", "password": "container_xt_pw"},
      )
      assert xt_epg.status_code == 200
      assert "Le Téléjournal v2" in xt_epg.text
      assert "SportsCentre Live" in xt_epg.text
      assert "up_secret" not in xt_epg.text

      xt_live = await client.get("/live/container_xt/container_xt_pw/1101.ts")
      assert xt_live.status_code == 302
      assert (
        xt_live.headers["location"]
        == f"{fake_xtream.base_url}/live/up_user/up_secret/710101.ts"
      )

    # 8. Stop container cleanly via SIGTERM and verify exit code 0 (no SIGKILL).
    stop_res = await asyncio.to_thread(
      subprocess.run,
      [container_cli, "stop", "-t", "5", container_name],
      capture_output=True,
      text=True,
      check=False,
      timeout=15,
    )
    assert stop_res.returncode == 0
    inspect_code = await asyncio.to_thread(
      subprocess.run,
      [container_cli, "inspect", "-f", "{{.State.ExitCode}}", container_name],
      capture_output=True,
      text=True,
      check=False,
      timeout=10,
    )
    assert inspect_code.stdout.strip() == "0", (
      f"Expected clean SIGTERM exit 0, got {inspect_code.stdout.strip()}"
    )
  finally:
    await asyncio.to_thread(
      subprocess.run,
      [container_cli, "rm", "-f", container_name],
      capture_output=True,
      check=False,
    )
    await fake_xtream.stop()


def test_docker_entrypoint_and_shim_reject_root_and_unsafe_tz(
  tmp_path: Path,
) -> None:
  """Verify entrypoint & shim reject root/zero `PUID`/`PGID` & unsafe `TZ`."""
  fake_bin = tmp_path / "fake_bin"
  fake_bin.mkdir(parents=True, exist_ok=True)
  fake_id = fake_bin / "id"
  fake_id.write_text("#!/bin/sh\necho 0\n", encoding="utf-8")
  fake_id.chmod(0o755)
  # Provide harmless `find` & `su-exec` stubs so valid PUID paths stay safe.
  for stub_name in ("su-exec", "find", "chown", "addgroup", "adduser"):
    stub = fake_bin / stub_name
    stub.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    stub.chmod(0o755)

  base_env = {
    "PATH": f"{fake_bin}:{os.environ.get('PATH', '/usr/bin:/bin')}",
    "BELLHOP_CONFIG_DIR": str(tmp_path / "cfg"),
    "BELLHOP_STATE_DIR": str(tmp_path / "state"),
    "BELLHOP_CACHE_DIR": str(tmp_path / "cache"),
    "BELLHOP_OUTPUT_DIR": str(tmp_path / "out"),
    "BELLHOP_LOG_DIR": str(tmp_path / "logs"),
    "BELLHOP_DEFAULT_CONFIG": str(tmp_path / "missing_default.yaml"),
  }

  for script_rel in ("docker/entrypoint.sh", "docker/bellhop-shim.sh"):
    script_path = REPO_ROOT / script_rel
    for bad_env in (
      {"PUID": "0", "PGID": "1000"},
      {"PUID": "00", "PGID": "1000"},
      {"PUID": "1000", "PGID": "000"},
      {"PUID": "1000:0", "PGID": "1000"},
    ):
      res = subprocess.run(
        ["/bin/sh", str(script_path), "--version"],
        env={**base_env, **bad_env},
        capture_output=True,
        text=True,
        check=False,
        timeout=5,
      )
      assert res.returncode != 0, f"{script_rel} accepted {bad_env}"
      assert "ERROR" in res.stderr

  tz_res = subprocess.run(
    ["/bin/sh", str(REPO_ROOT / "docker" / "entrypoint.sh"), "true"],
    env={**base_env, "PUID": "1000", "PGID": "1000", "TZ": "../../etc/passwd"},
    capture_output=True,
    text=True,
    check=False,
    timeout=5,
  )
  assert tz_res.returncode == 0
  assert "WARNING: Ignoring unsafe TZ value" in tz_res.stderr
