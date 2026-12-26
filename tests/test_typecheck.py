"""Enforces static type checks, Google style formatting, and frontend tests.

Covers:
  - Python `mypy --strict` across `src/` and `tests/`.
  - Python `ruff check` and `ruff format --check` (Google style, 2-space
    indentation, no tabs) plus tab-free verification across source files.
  - TypeScript `tsc --noEmit` strict checking and build-sync verification
    between `src/bellhop/web/frontend/*.ts` and `src/bellhop/web/static/*.js`.
  - Node unit tests across all frontend suites (`tests/frontend/*.test.mjs`).
"""

from __future__ import annotations

import importlib
import importlib.metadata
import ipaddress
import json
import os
import re
import shutil
import stat
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import pytest
import yaml

from bellhop import __version__, _resolve_version
from bellhop.common.api_contracts import render_typescript_api_contracts
from bellhop.common.file_utils import ensure_private_dir, write_private_text
from bellhop.epg.db import EpgDatabase

REPO_ROOT = Path(__file__).resolve().parents[1]


def _resolve_venv_tool(name: str) -> str | None:
  """Resolve an executable in the active Python environment or PATH."""
  # Do NOT `.resolve()` sys.executable: venv python is a symlink to system
  # python.
  candidate = Path(sys.executable).parent / name
  if candidate.is_file():
    return str(candidate)
  return shutil.which(name)


def test_mypy_strict_passes_with_zero_errors() -> None:
  mypy_api = pytest.importorskip("mypy.api")
  stdout, stderr, exit_code = mypy_api.run(
    [
      "--config-file",
      str(REPO_ROOT / "pyproject.toml"),
      str(REPO_ROOT / "src"),
      str(REPO_ROOT / "tests"),
      str(REPO_ROOT / "third_party"),
    ]
  )
  assert exit_code == 0, f"mypy --strict failed:\n{stdout}\n{stderr}"


def test_ruff_google_style_and_no_tabs() -> None:
  ruff_bin = _resolve_venv_tool("ruff")
  if ruff_bin is None:
    pytest.skip("ruff not installed in test environment")

  lint = subprocess.run(
    [ruff_bin, "check", "src", "tests", "third_party"],
    cwd=REPO_ROOT,
    capture_output=True,
    text=True,
    check=False,
  )
  assert lint.returncode == 0, (
    f"ruff check failed:\n{lint.stdout}\n{lint.stderr}"
  )

  fmt = subprocess.run(
    [ruff_bin, "format", "--check", "src", "tests", "third_party"],
    cwd=REPO_ROOT,
    capture_output=True,
    text=True,
    check=False,
  )
  assert fmt.returncode == 0, (
    f"ruff format --check failed (run `ruff format src tests third_party`):\n"
    f"{fmt.stdout}\n{fmt.stderr}"
  )

  # Ensure zero tab characters exist in any non-vendored source file.
  tab_files: list[str] = []
  for root in (
    REPO_ROOT / "src",
    REPO_ROOT / "tests",
    REPO_ROOT / "third_party",
  ):
    for path in root.rglob("*"):
      if (
        path.is_file()
        and path.suffix in {".py", ".ts", ".js", ".mjs", ".css", ".html"}
        and "vendor" not in path.parts
        and "\t" in path.read_text(encoding="utf-8")
      ):
        tab_files.append(str(path.relative_to(REPO_ROOT)))
  assert tab_files == [], f"Tab characters found in: {tab_files}"


def test_typescript_strict_and_compiled_assets_in_sync(tmp_path: Path) -> None:
  contracts_dts = (
    REPO_ROOT / "src" / "bellhop" / "web" / "frontend" / "api_contracts.d.ts"
  )
  assert contracts_dts.is_file(), (
    "Missing generated frontend/api_contracts.d.ts"
  )
  assert contracts_dts.read_text(encoding="utf-8") == (
    render_typescript_api_contracts()
  ), (
    "src/bellhop/web/frontend/api_contracts.d.ts is out of sync with "
    "src/bellhop/common/api_contracts.py"
  )

  node_bin = _resolve_venv_tool("node")
  tsc_js = REPO_ROOT / "node_modules" / "typescript" / "bin" / "tsc"
  if node_bin is None or not tsc_js.is_file():
    pytest.skip("node / typescript toolchain not installed")

  check = subprocess.run(
    [node_bin, str(tsc_js), "--noEmit"],
    cwd=REPO_ROOT,
    capture_output=True,
    text=True,
    check=False,
  )
  assert check.returncode == 0, (
    f"TypeScript strict typecheck failed:\n{check.stdout}\n{check.stderr}"
  )

  out_dir = tmp_path / "compiled_static"
  build = subprocess.run(
    [node_bin, str(tsc_js), "--outDir", str(out_dir)],
    cwd=REPO_ROOT,
    capture_output=True,
    text=True,
    check=False,
  )
  assert build.returncode == 0, (
    f"TypeScript build failed:\n{build.stdout}\n{build.stderr}"
  )

  static_dir = REPO_ROOT / "src" / "bellhop" / "web" / "static"
  compiled_js = (
    "prefs.js",
    "login.js",
    "guide_logic.js",
    "render.js",
    "player.js",
    "admin.js",
    "admin_accounts.js",
    "admin_page.js",
    "settings.js",
    "app.js",
  )
  for filename in compiled_js:
    fresh = (out_dir / filename).read_text(encoding="utf-8")
    committed = (static_dir / filename).read_text(encoding="utf-8")
    assert committed == fresh, (
      f"{static_dir / filename} is out of sync with TypeScript sources; "
      "rebuild via `.venv/bin/node ./node_modules/typescript/bin/tsc`."
    )


def test_frontend_unit_tests_pass() -> None:
  node_bin = _resolve_venv_tool("node")
  if node_bin is None:
    pytest.skip("node not installed in test environment")

  frontend_tests = sorted(
    str(p.relative_to(REPO_ROOT))
    for p in (REPO_ROOT / "tests" / "frontend").glob("*.test.mjs")
  )
  assert len(frontend_tests) >= 8, (
    f"Expected >= 8 frontend test suites, found: {frontend_tests}"
  )

  res = subprocess.run(
    [node_bin, "--test", *frontend_tests],
    cwd=REPO_ROOT,
    capture_output=True,
    text=True,
    check=False,
  )
  assert res.returncode == 0, (
    f"Frontend unit tests failed:\n{res.stdout}\n{res.stderr}"
  )


def test_repository_and_private_permissions_hygiene(tmp_path: Path) -> None:
  """Ensure repo trees stay non-writable and secrets stay `0600`/`0700`."""
  executable_scripts = {
    Path(".agents/scripts/bootstrap.sh"),
    Path("docker/entrypoint.sh"),
    Path("docker/bellhop-shim.sh"),
    Path("scripts/docker-build.sh"),
    Path("third_party/iptv_org/build.py"),
  }
  checked_trees = [
    REPO_ROOT / "src",
    REPO_ROOT / "tests",
    REPO_ROOT / "contrib",
    REPO_ROOT / "docker",
    REPO_ROOT / "scripts",
    REPO_ROOT / "third_party",
    REPO_ROOT / ".agents",
  ]
  if (REPO_ROOT / ".github").exists():
    checked_trees.append(REPO_ROOT / ".github")

  writable_violations: list[str] = []
  exec_violations: list[str] = []

  root_mode = stat.S_IMODE(REPO_ROOT.stat().st_mode)
  if root_mode & 0o022:
    writable_violations.append(f". ({oct(root_mode)})")

  for item in REPO_ROOT.iterdir():
    if item.is_file() and not item.name.startswith(
      (".git", ".coverage", ".pytest_cache", ".mypy_cache", ".ruff_cache")
    ):
      mode = stat.S_IMODE(item.stat().st_mode)
      if mode & 0o022:
        writable_violations.append(
          f"{item.relative_to(REPO_ROOT)} ({oct(mode)})"
        )

  for tree in checked_trees:
    for entry in (tree, *tree.rglob("*")):
      if entry.is_symlink():
        continue
      rel = entry.relative_to(REPO_ROOT)
      if any(
        part == "__pycache__" or part.endswith(".egg-info")
        for part in rel.parts
      ):
        continue
      mode = stat.S_IMODE(entry.stat().st_mode)
      if mode & 0o022:
        writable_violations.append(f"{rel} ({oct(mode)})")
      if entry.is_file():
        if rel in executable_scripts:
          if (mode & 0o111) == 0:
            exec_violations.append(f"{rel} missing +x ({oct(mode)})")
        elif mode & 0o111:
          exec_violations.append(f"{rel} unexpected +x ({oct(mode)})")

  assert writable_violations == [], (
    f"Group/world-writable paths found in repository: {writable_violations}"
  )
  assert exec_violations == [], (
    f"Unexpected executable permission bits in repository: {exec_violations}"
  )

  # Even under a permissive `umask(0)`, `ensure_private_dir`,
  # `write_private_text`,
  # and `EpgDatabase` must enforce strict `0o700` / `0o600` on all created
  # paths.
  prev_umask = os.umask(0)
  try:
    nested_dir = tmp_path / "perm_check" / "cache" / "nested"
    ensure_private_dir(nested_dir)
    for ancestor in (
      tmp_path / "perm_check",
      tmp_path / "perm_check" / "cache",
      nested_dir,
    ):
      assert stat.S_IMODE(ancestor.stat().st_mode) == 0o700

    secret_file = nested_dir / "secret.yaml"
    write_private_text(secret_file, "token: secret\n")
    assert stat.S_IMODE(secret_file.stat().st_mode) == 0o600

    db_path = nested_dir / "epg.sqlite3"
    db = EpgDatabase(db_path)
    db.ensure_initialized()
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600
    for suffix in ("-wal", "-shm"):
      sidecar = Path(f"{db_path}{suffix}")
      if sidecar.is_file():
        assert stat.S_IMODE(sidecar.stat().st_mode) == 0o600
  finally:
    os.umask(prev_umask)


def test_no_personal_setup_identifiers_in_tracked_files() -> None:
  """Verify repo files remain free of personal hosts, IDs, and metrics."""
  if not (REPO_ROOT / ".git").exists():
    pytest.skip("requires git checkout")

  ls = subprocess.run(
    ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
    cwd=REPO_ROOT,
    capture_output=True,
    check=False,
  )
  assert ls.returncode == 0, f"git ls-files failed: {ls.stderr.decode()}"

  binary_suffixes = {
    ".png",
    ".ico",
    ".jpg",
    ".jpeg",
    ".webp",
    ".gif",
    ".woff",
    ".woff2",
  }
  generic_skip = {
    "bellhop",
    "admin",
    "password",
    "changeme",
    "default",
    "localhost",
    "127.0.0.1",
    "runner",
    "root",
    "ubuntu",
    "user",
    "docker",
    "vscode",
    "codespace",
    "github",
    "nobody",
  }
  forbidden_patterns: list[tuple[str, re.Pattern[str]]] = [
    (
      "local home path",
      re.compile(
        r"(?:/home/(?!bellhop\b)[A-Za-z0-9._-]+|/Users/[A-Za-z0-9._-]+)"
      ),
    ),
    (
      "assistant brand token",
      re.compile("Anti" + "gravity", re.IGNORECASE),
    ),
    ("legacy synth epg domain", re.compile(r"\bbell\.\d+\.ca\b")),
  ]

  def _add_token(
    label: str, raw: object, *, min_len: int = 6, word_bound: bool = False
  ) -> None:
    tok = str(raw or "").strip()
    if len(tok) < min_len or tok.lower() in generic_skip:
      return
    escaped = re.escape(tok)
    expr = rf"\b{escaped}\b" if word_bound else escaped
    forbidden_patterns.append((label, re.compile(expr, re.IGNORECASE)))

  for env_user in (os.environ.get("USER", ""), Path.home().name):
    _add_token("local_user", env_user, min_len=4, word_bound=True)

  creds_path = REPO_ROOT / "credentials.yaml"
  if creds_path.is_file():
    creds_raw = yaml.safe_load(creds_path.read_text(encoding="utf-8")) or {}
    if isinstance(creds_raw, dict):
      accts_raw = creds_raw.get("accounts")
      if isinstance(accts_raw, dict):
        for acct in accts_raw.values():
          if not isinstance(acct, dict):
            continue
          for key in ("email", "upstream_username", "upstream_password"):
            _add_token(f"cred.{key}", acct.get(key))
          email_val = str(acct.get("email") or "").strip()
          if "@" in email_val:
            _add_token("cred.email_local", email_val.split("@", 1)[0])
      sd_raw = creds_raw.get("schedules_direct")
      if isinstance(sd_raw, dict):
        for key in ("username", "password"):
          _add_token(f"sd.{key}", sd_raw.get(key))

  cfg_path = REPO_ROOT / "config.yaml"
  if cfg_path.is_file():
    cfg_raw = yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}
    if isinstance(cfg_raw, dict):
      pipe_raw = cfg_raw.get("pipeline")
      if isinstance(pipe_raw, dict):
        lineups_raw = pipe_raw.get("lineups")
        if isinstance(lineups_raw, dict):
          for lk, lv in lineups_raw.items():
            _add_token("cfg.lineup_key", lk, word_bound=True)
            if isinstance(lv, dict):
              _add_token("cfg.lineup_id", lv.get("lineup_id"))
      xt_raw = cfg_raw.get("upstream_xtream") or (
        pipe_raw.get("upstream_xtream") if isinstance(pipe_raw, dict) else None
      )
      if isinstance(xt_raw, dict):
        host = urlparse(str(xt_raw.get("server_url") or "")).hostname or ""
        _add_token("cfg.xtream_host", host)
      ws_raw = cfg_raw.get("web_server")
      if isinstance(ws_raw, dict):
        for base_url in ws_raw.get("public_base_urls") or ():
          host = urlparse(str(base_url or "")).hostname or ""
          _add_token("cfg.public_host", host)

  ip_url_re = re.compile(r"https?://(\d{1,3}(?:\.\d{1,3}){3})")
  allowed_ip_nets = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("10.0.0.0/8"),
    ipaddress.ip_network("172.16.0.0/12"),
    ipaddress.ip_network("192.168.0.0/16"),
    ipaddress.ip_network("169.254.0.0/16"),
    ipaddress.ip_network("100.64.0.0/10"),
    ipaddress.ip_network("192.0.2.0/24"),
    ipaddress.ip_network("198.51.100.0/24"),
    ipaddress.ip_network("203.0.113.0/24"),
    ipaddress.ip_network("0.0.0.0/8"),
  )

  leaks: list[str] = []
  for raw_rel in ls.stdout.split(b"\x00"):
    if not raw_rel:
      continue
    rel = raw_rel.decode("utf-8", errors="replace")
    path = REPO_ROOT / rel
    if not path.is_file() or path.suffix.lower() in binary_suffixes:
      continue
    text = path.read_text(encoding="utf-8", errors="ignore")
    lines = text.splitlines()
    for label, pattern in forbidden_patterns:
      for lineno, line in enumerate(lines, start=1):
        if not pattern.search(line):
          continue
        leaks.append(f"{rel}:{lineno} [{label}]")
    if not rel.startswith("third_party/iptv_org/"):
      for lineno, line in enumerate(lines, start=1):
        for match in ip_url_re.finditer(line):
          raw_ip = match.group(1)
          try:
            addr = ipaddress.ip_address(raw_ip)
          except ValueError:
            continue
          if not any(addr in net for net in allowed_ip_nets):
            leaks.append(f"{rel}:{lineno} [public ipv4 url: {raw_ip}]")

  assert leaks == [], (
    f"Personal setup identifiers found in tracked files: {leaks}"
  )


def test_version_metadata_in_sync(tmp_path: Path) -> None:
  """Keep VERSION, package metadata, pyproject.toml & package.json aligned."""
  version_text = (REPO_ROOT / "VERSION").read_text(encoding="utf-8").strip()
  assert re.fullmatch(r"\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?", version_text), (
    f"Invalid semver in VERSION: {version_text!r}"
  )
  assert __version__ == version_text
  assert _resolve_version(tmp_path / "missing") == importlib.metadata.version(
    "bellhop"
  )
  assert _resolve_version(tmp_path / "missing") == version_text

  pkg_json: dict[str, Any] = json.loads(
    (REPO_ROOT / "package.json").read_text(encoding="utf-8")
  )
  assert pkg_json["version"] == version_text

  tomllib_mod = importlib.import_module("tomllib")
  pyproject_data: dict[str, Any] = tomllib_mod.loads(
    (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
  )
  assert "version" in pyproject_data["project"]["dynamic"]
  assert pyproject_data["tool"]["setuptools"]["dynamic"]["version"] == {
    "file": ["VERSION"]
  }
