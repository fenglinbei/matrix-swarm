#!/usr/bin/env bash
# Build standalone Node.js-free matrix-swarm wheel with bundled web/dist assets.
set -euo pipefail

REPO_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
WEB_DIR="${REPO_ROOT}/web"
EMBED_DIR="${REPO_ROOT}/matrix_swarm/_web_dist"

echo "[build_wheel] Repo root: ${REPO_ROOT}"

if [[ ! -d "${WEB_DIR}" ]]; then
  echo "[build_wheel] ERROR: web/ directory not found at ${WEB_DIR}" >&2
  exit 1
fi

echo "[build_wheel] Building frontend bundle in web/..."
pushd "${WEB_DIR}" >/dev/null
if [[ "${SKIP_NPM_INSTALL:-0}" != "1" ]]; then
  if [[ -f "package-lock.json" ]]; then
    npm ci
  else
    npm install
  fi
fi
npm run build
popd >/dev/null

if [[ ! -f "${WEB_DIR}/dist/index.html" ]]; then
  echo "[build_wheel] ERROR: web/dist/index.html missing after npm run build" >&2
  exit 1
fi

echo "[build_wheel] Copying web/dist -> matrix_swarm/_web_dist..."
rm -rf "${EMBED_DIR}"
mkdir -p "${EMBED_DIR}"
cp -R "${WEB_DIR}/dist/." "${EMBED_DIR}/"
touch "${EMBED_DIR}/.gitkeep"

echo "[build_wheel] Running uv build..."
pushd "${REPO_ROOT}" >/dev/null
rm -rf dist/
uv build
popd >/dev/null

WHEEL_PATH="$(ls -1 "${REPO_ROOT}"/dist/matrix_swarm-*.whl | head -n 1)"
if [[ -z "${WHEEL_PATH}" || ! -f "${WHEEL_PATH}" ]]; then
  echo "[build_wheel] ERROR: built wheel not found in dist/" >&2
  exit 1
fi

echo "[build_wheel] Verifying bundled _web_dist/index.html inside ${WHEEL_PATH}..."
python3 - "${WHEEL_PATH}" <<'PY'
import sys, zipfile
whl = sys.argv[1]
with zipfile.ZipFile(whl, "r") as zf:
    names = set(zf.namelist())
if "matrix_swarm/_web_dist/index.html" not in names:
    sys.stderr.write(f"ERROR: matrix_swarm/_web_dist/index.html missing from {whl}\n")
    sys.exit(1)
print(f"[build_wheel] Verified {whl} ({len(names)} files, bundled UI ready)")
PY
