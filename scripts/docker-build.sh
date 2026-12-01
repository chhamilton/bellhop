#!/usr/bin/env bash
# Local Bellhop Docker build and publish helper.
# Reads canonical semver from VERSION and optional local defaults from .docker-build.local.
set -euo pipefail
umask 022

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "${ROOT_DIR}"

# Load non-secret local defaults if present, without overriding environment vars.
LOCAL_CFG="${ROOT_DIR}/.docker-build.local"
if [[ -f "${LOCAL_CFG}" ]]; then
  while IFS= read -r raw_line || [[ -n "${raw_line}" ]]; do
    line="${raw_line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    line="${line%"${line##*[![:space:]]}"}"
    [[ -z "${line}" || "${line}" == \#* || "${line}" != *=* ]] && continue
    key="${line%%=*}"
    val="${line#*=}"
    key="${key%"${key##*[![:space:]]}"}"
    val="${val#"${val%%[![:space:]]*}"}"
    if [[ "${val}" == \"*\" && "${val}" == *\" && ${#val} -ge 2 ]]; then
      val="${val:1:${#val}-2}"
    elif [[ "${val}" == \'*\' && "${val}" == *\' && ${#val} -ge 2 ]]; then
      val="${val:1:${#val}-2}"
    fi
    case "${key}" in
      BELLHOP_DOCKER_IMAGE)
        [[ -z "${BELLHOP_DOCKER_IMAGE:-}" ]] && BELLHOP_DOCKER_IMAGE="${val}"
        ;;
      BELLHOP_DOCKER_PLATFORMS)
        [[ -z "${BELLHOP_DOCKER_PLATFORMS:-}" ]] && BELLHOP_DOCKER_PLATFORMS="${val}"
        ;;
      INSTALL_FFMPEG)
        [[ -z "${INSTALL_FFMPEG:-}" ]] && INSTALL_FFMPEG="${val}"
        ;;
      *)
        echo "Warning: Ignoring unrecognized key '${key}' in .docker-build.local" >&2
        ;;
    esac
  done < "${LOCAL_CFG}"
fi

IMAGE="${BELLHOP_DOCKER_IMAGE:-bellhop}"
PLATFORMS="${BELLHOP_DOCKER_PLATFORMS:-linux/amd64}"
FFMPEG_ARG="${INSTALL_FFMPEG:-1}"
PUSH=0
INCLUDE_LATEST=1
INCLUDE_SHA=1
ALLOW_DIRTY=0
RUN_TESTS=0
NO_CACHE=0
DRY_RUN=0
EXTRA_TAGS=()

usage() {
  cat <<'EOF'
Usage: ./scripts/docker-build.sh [OPTIONS]

Build (and optionally push) the Bellhop Alpine Docker image with OCI labels
derived from VERSION and git metadata.

Options:
  --image <repo>        Target image repo (default: BELLHOP_DOCKER_IMAGE or "bellhop")
  --platform <list>     Target platform(s) (default: BELLHOP_DOCKER_PLATFORMS or "linux/amd64")
  --push                Push tagged images to the registry after building
  --no-latest           Do not apply/push the :latest tag
  --no-sha              Do not apply/push the :sha-<shortsha> tag
  --tag <tag>           Additional tag (repeatable; bare tag uses --image repo)
  --no-ffmpeg           Build with INSTALL_FFMPEG=0 (omit ffmpeg/ffprobe)
  --test                Run `pytest -m docker --no-cov -v` before building
  --allow-dirty         Allow building/pushing with uncommitted changes (-dirty suffix)
  --no-cache            Pass --no-cache to docker buildx build
  --dry-run             Print resolved metadata, tags, and commands without running Docker
  -h, --help            Show this help message and exit

Optional gitignored `.docker-build.local` keys:
  BELLHOP_DOCKER_IMAGE=<dockerhub-user>/bellhop
  BELLHOP_DOCKER_PLATFORMS=linux/amd64
  INSTALL_FFMPEG=1
EOF
}

require_arg() {
  if [[ $# -lt 2 || -z "$2" ]]; then
    echo "Error: Option '$1' requires a non-empty argument." >&2
    exit 2
  fi
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --image)
      require_arg "$@"
      IMAGE="$2"
      shift 2
      ;;
    --platform)
      require_arg "$@"
      PLATFORMS="$2"
      shift 2
      ;;
    --push)
      PUSH=1
      shift
      ;;
    --no-latest)
      INCLUDE_LATEST=0
      shift
      ;;
    --no-sha)
      INCLUDE_SHA=0
      shift
      ;;
    --tag)
      require_arg "$@"
      EXTRA_TAGS+=("$2")
      shift 2
      ;;
    --no-ffmpeg)
      FFMPEG_ARG=0
      shift
      ;;
    --test)
      RUN_TESTS=1
      shift
      ;;
    --allow-dirty)
      ALLOW_DIRTY=1
      shift
      ;;
    --no-cache)
      NO_CACHE=1
      shift
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "Error: Unknown option: $1" >&2
      usage >&2
      exit 2
      ;;
  esac
done

VERSION_FILE="${ROOT_DIR}/VERSION"
if [[ ! -f "${VERSION_FILE}" ]]; then
  echo "Error: Missing ${VERSION_FILE}." >&2
  exit 1
fi
VERSION="$(tr -d ' \t\r\n' < "${VERSION_FILE}")"
if [[ ! "${VERSION}" =~ ^[0-9]+\.[0-9]+\.[0-9]+(-[0-9A-Za-z.-]+)?$ ]]; then
  echo "Error: Invalid semver in VERSION: '${VERSION}'" >&2
  exit 1
fi

sanitize_source_url() {
  local raw="$1"
  if [[ -z "${raw}" ]]; then
    printf ''
    return 0
  fi
  if [[ "${raw}" =~ ^(https?://)([^/@]+@)(.+)$ ]]; then
    raw="${BASH_REMATCH[1]}${BASH_REMATCH[3]}"
  elif [[ "${raw}" =~ ^(https?://.+)$ ]]; then
    raw="${BASH_REMATCH[1]}"
  elif [[ "${raw}" =~ ^ssh://([^@]+@)?([^/]+)(/.*)$ ]]; then
    raw="https://${BASH_REMATCH[2]}${BASH_REMATCH[3]}"
  elif [[ "${raw}" != *://* && "${raw}" =~ ^([^@]+@)?([^:]+):(.+)$ ]]; then
    raw="https://${BASH_REMATCH[2]}/${BASH_REMATCH[3]}"
  fi
  raw="${raw%.git}"
  if [[ "${raw}" != https://* && "${raw}" != http://* ]]; then
    raw=""
  fi
  printf '%s' "${raw}"
}

if git -C "${ROOT_DIR}" rev-parse --is-inside-work-tree >/dev/null 2>&1; then
  GIT_SHA="$(git -C "${ROOT_DIR}" rev-parse HEAD)"
  SHORT_SHA="$(git -C "${ROOT_DIR}" rev-parse --short=7 HEAD)"
  RAW_ORIGIN="$(git -C "${ROOT_DIR}" remote get-url origin 2>/dev/null || true)"
  DIRTY_OUT="$(git -C "${ROOT_DIR}" status --porcelain)"
else
  GIT_SHA="unknown"
  SHORT_SHA="unknown"
  RAW_ORIGIN=""
  DIRTY_OUT=""
fi

BUILD_DATE="$(date -u +%Y-%m-%dT%H:%M:%SZ)"
SOURCE_URL="$(sanitize_source_url "${RAW_ORIGIN}")"

REVISION="${GIT_SHA}"
SHA_TAG="sha-${SHORT_SHA}"
if [[ -n "${DIRTY_OUT}" ]]; then
  if [[ "${PUSH}" -eq 1 && "${ALLOW_DIRTY}" -eq 0 ]]; then
    echo "Error: Working tree has uncommitted changes. Commit first or pass --allow-dirty to push anyway." >&2
    exit 1
  fi
  if [[ "${ALLOW_DIRTY}" -eq 0 ]]; then
    echo "Warning: Working tree has uncommitted changes; marking revision as -dirty." >&2
  fi
  REVISION="${GIT_SHA}-dirty"
  SHA_TAG="sha-${SHORT_SHA}-dirty"
fi

if [[ "${PUSH}" -eq 1 && "${IMAGE}" != */* ]]; then
  echo "Error: --push requires a namespaced repository (e.g. --image <user>/bellhop or BELLHOP_DOCKER_IMAGE in .docker-build.local); got '${IMAGE}'." >&2
  exit 1
fi

IS_MULTI_ARCH=0
if [[ "${PLATFORMS}" == *,* ]]; then
  IS_MULTI_ARCH=1
fi

if [[ "${IS_MULTI_ARCH}" -eq 1 && "${PUSH}" -eq 0 ]]; then
  echo "Error: Multi-arch platforms (${PLATFORMS}) require --push because Docker cannot --load a multi-arch manifest list locally." >&2
  exit 1
fi

RAW_TAGS=("${IMAGE}:${VERSION}")
if [[ "${INCLUDE_SHA}" -eq 1 && "${SHORT_SHA}" != "unknown" ]]; then
  RAW_TAGS+=("${IMAGE}:${SHA_TAG}")
fi
if [[ "${INCLUDE_LATEST}" -eq 1 ]]; then
  RAW_TAGS+=("${IMAGE}:latest")
fi
if [[ ${#EXTRA_TAGS[@]} -gt 0 ]]; then
  for extra in "${EXTRA_TAGS[@]}"; do
    if [[ "${extra}" == *:* ]]; then
      RAW_TAGS+=("${extra}")
    else
      RAW_TAGS+=("${IMAGE}:${extra}")
    fi
  done
fi

TAGS=()
for candidate in "${RAW_TAGS[@]}"; do
  case " ${TAGS[*]:-} " in
    *" ${candidate} "*) ;;
    *) TAGS+=("${candidate}") ;;
  esac
done

if [[ "${RUN_TESTS}" -eq 1 ]]; then
  if [[ -x "${ROOT_DIR}/.venv/bin/pytest" ]]; then
    PYTEST_BIN="${ROOT_DIR}/.venv/bin/pytest"
  else
    PYTEST_BIN="pytest"
  fi
  if [[ "${DRY_RUN}" -eq 1 ]]; then
    echo "Would run: BELLHOP_REQUIRE_DOCKER=1 ${PYTEST_BIN} -m docker --no-cov -v"
  else
    echo "==> Running Docker E2E verification suite..."
    BELLHOP_REQUIRE_DOCKER=1 "${PYTEST_BIN}" -m docker --no-cov -v
  fi
fi

BUILD_ARGS=(
  --platform "${PLATFORMS}"
  --build-arg "INSTALL_FFMPEG=${FFMPEG_ARG}"
  --build-arg "BELLHOP_VERSION=${VERSION}"
  --build-arg "BELLHOP_REVISION=${REVISION}"
  --build-arg "BELLHOP_BUILD_DATE=${BUILD_DATE}"
  --build-arg "BELLHOP_SOURCE=${SOURCE_URL}"
)
if [[ "${NO_CACHE}" -eq 1 ]]; then
  BUILD_ARGS+=(--no-cache)
fi
if [[ "${IS_MULTI_ARCH}" -eq 1 ]]; then
  BUILD_ARGS+=(--push)
else
  BUILD_ARGS+=(--load)
fi
for tag in "${TAGS[@]}"; do
  BUILD_ARGS+=(-t "${tag}")
done

echo "==> Bellhop Docker Build"
echo "    Image:      ${IMAGE}"
echo "    Version:    ${VERSION}"
echo "    Revision:   ${REVISION}"
echo "    Build Date: ${BUILD_DATE}"
echo "    Source:     ${SOURCE_URL:-<none>}"
echo "    Platforms:  ${PLATFORMS}"
echo "    FFmpeg:     ${FFMPEG_ARG}"
echo "    Push:       ${PUSH}"
echo "    Tags:"
for tag in "${TAGS[@]}"; do
  echo "      - ${tag}"
done

if [[ "${DRY_RUN}" -eq 1 ]]; then
  printf 'Would run: docker buildx build'
  printf ' %q' "${BUILD_ARGS[@]}" "${ROOT_DIR}"
  printf '\n'
  if [[ "${IS_MULTI_ARCH}" -eq 0 ]]; then
    printf 'Would run: docker run --rm --entrypoint bellhop %q --version\n' "${IMAGE}:${VERSION}"
    if [[ "${PUSH}" -eq 1 ]]; then
      for tag in "${TAGS[@]}"; do
        printf 'Would run: docker push %q\n' "${tag}"
      done
    fi
  fi
  exit 0
fi

docker buildx build "${BUILD_ARGS[@]}" "${ROOT_DIR}"

if [[ "${IS_MULTI_ARCH}" -eq 0 ]]; then
  echo "==> Smoke testing ${IMAGE}:${VERSION}..."
  docker run --rm --entrypoint bellhop "${IMAGE}:${VERSION}" --version
  if [[ "${PUSH}" -eq 1 ]]; then
    for tag in "${TAGS[@]}"; do
      echo "==> Pushing ${tag}..."
      docker push "${tag}"
    done
  fi
fi
