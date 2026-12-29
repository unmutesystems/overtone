#!/bin/sh
# Standalone installer for Overtone.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/unmutesystems/overtone/main/install.sh | sh
#   curl -fsSL https://raw.githubusercontent.com/unmutesystems/overtone/main/install.sh | sh -s -- uninstall
#   ./install.sh              # local checkout install
#   ./install.sh uninstall    # safely uninstall using manifest
#
# Without a local checkout, the latest release is downloaded and verified. Set OVERTONE_REF (a branch or tag) or
# OVERTONE_REPO_URL to build from a Git clone instead.
set -eu

REPO_URL=${OVERTONE_REPO_URL:-https://github.com/unmutesystems/overtone.git}
REPO_REF=${OVERTONE_REF:-main}
MANIFEST_URL=${OVERTONE_MANIFEST_URL:-https://github.com/unmutesystems/overtone/releases/latest/download/latest.json}
INSTALL_DIR=${OVERTONE_INSTALL_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/overtone}
CONFIG_DIR=${OVERTONE_CONFIG_DIR:-${XDG_CONFIG_HOME:-$HOME/.config}/overtone}
BIN_DIR=${OVERTONE_BIN_DIR:-$HOME/.local/bin}
GEMINI_CONFIG_DIR=${OVERTONE_GEMINI_CONFIG_DIR:-$HOME/.gemini/config}
APP_DIR="$INSTALL_DIR/app"
VENV_DIR="$INSTALL_DIR/venv"
OVERTONE_BIN="$VENV_DIR/bin/overtone"

if [ "${1:-}" = "uninstall" ]; then
  shift
  if [ -x "$OVERTONE_BIN" ]; then
    exec "$OVERTONE_BIN" uninstall \
      --install-dir "$INSTALL_DIR" \
      --config-dir "$CONFIG_DIR" \
      --bin-dir "$BIN_DIR" \
      --gemini-config-dir "$GEMINI_CONFIG_DIR" \
      "$@"
  elif command -v overtone >/dev/null 2>&1; then
    exec overtone uninstall \
      --install-dir "$INSTALL_DIR" \
      --config-dir "$CONFIG_DIR" \
      --bin-dir "$BIN_DIR" \
      --gemini-config-dir "$GEMINI_CONFIG_DIR" \
      "$@"
  else
    echo "overtone is not installed." >&2
    exit 0
  fi
fi

if ! command -v python3 >/dev/null 2>&1; then
  echo "error: python3 (3.11+) is required to install Overtone." >&2
  exit 1
fi

# Detect local repository checkout; otherwise download into a temporary directory (curl | sh mode).
SCRIPT_DIR=""
case "${0:-}" in
  */*)
    CANDIDATE_DIR=$(CDPATH= cd -- "$(dirname -- "$0")" 2>/dev/null && pwd || true)
    if [ -n "$CANDIDATE_DIR" ] && [ -f "$CANDIDATE_DIR/pyproject.toml" ] && [ -f "$CANDIDATE_DIR/src/overtone/__init__.py" ]; then
      SCRIPT_DIR="$CANDIDATE_DIR"
    fi
    ;;
esac
if [ -z "$SCRIPT_DIR" ] && [ -f "./pyproject.toml" ] && [ -f "./src/overtone/__init__.py" ]; then
  SCRIPT_DIR=$(pwd)
fi

TMP_CLONE=""
TMP_RELEASE=""
cleanup() {
  if [ -n "$TMP_CLONE" ] && [ -d "$TMP_CLONE" ]; then
    rm -rf "$TMP_CLONE"
  fi
  if [ -n "$TMP_RELEASE" ] && [ -d "$TMP_RELEASE" ]; then
    rm -rf "$TMP_RELEASE"
  fi
}
trap cleanup EXIT INT TERM

# Reads latest.json, and prints the asset URL and its SHA-256.
READ_MANIFEST='
import json, re, sys
with open(sys.argv[1], encoding="utf-8") as f:
    data = json.load(f)
url, sha256 = data["asset_url"], data["sha256"]
if not re.fullmatch(r"https://[!-~]+", url) or not re.fullmatch(r"[0-9a-fA-F]{64}", sha256):
    sys.exit("invalid release manifest")
print(url, sha256.lower())
'
# Exits with 3 if the archive does not match the SHA-256; otherwise extracts it.
EXTRACT_RELEASE='
import hashlib, sys, tarfile
archive, sha256, dest = sys.argv[1:]
with open(archive, "rb") as f:
    if hashlib.sha256(f.read()).hexdigest() != sha256:
        sys.exit(3)
with tarfile.open(archive, "r:gz") as tar:
    members = tar.getmembers()
    for m in members:
        if m.name.startswith("/") or ".." in m.name.split("/") or not (m.isreg() or m.isdir()):
            sys.exit("unsafe path in the release archive: " + m.name)
    tar.extractall(dest, members, **({"filter": "data"} if hasattr(tarfile, "data_filter") else {}))
'

# Sets SCRIPT_DIR to the extracted latest release. Fails if there is none, so that the caller can clone instead.
download_release() {
  command -v curl >/dev/null 2>&1 || return 1
  TMP_RELEASE=$(mktemp -d "${TMPDIR:-/tmp}/overtone-release.XXXXXX") || return 1
  curl -fsSL --proto '=https' --max-time 60 -o "$TMP_RELEASE/latest.json" "$MANIFEST_URL" 2>/dev/null || return 1
  release=$(python3 -I -c "$READ_MANIFEST" "$TMP_RELEASE/latest.json" 2>/dev/null) || return 1
  asset_url=${release% *}
  sha256=${release##* }
  echo "Downloading $asset_url..."
  curl -fsSL --proto '=https' -o "$TMP_RELEASE/release.tar.gz" "$asset_url" || return 1
  status=0
  python3 -I -c "$EXTRACT_RELEASE" "$TMP_RELEASE/release.tar.gz" "$sha256" "$TMP_RELEASE/release" || status=$?
  if [ "$status" -eq 3 ]; then
    # Not a reason to fall back: the download was corrupted or tampered with.
    echo "error: the downloaded release does not match its SHA-256 checksum; nothing was installed." >&2
    echo "Try again later, or set OVERTONE_REF=main to build from source." >&2
    exit 1
  fi
  [ "$status" -eq 0 ] || return 1
  for dir in "$TMP_RELEASE/release"/*/; do
    if [ -f "$dir/pyproject.toml" ] && [ -f "$dir/src/overtone/__init__.py" ]; then
      SCRIPT_DIR=${dir%/}
      return 0
    fi
  done
  return 1
}

if [ -z "$SCRIPT_DIR" ] && [ -z "${OVERTONE_REF:-}" ] && [ -z "${OVERTONE_REPO_URL:-}" ]; then
  download_release || echo "No usable release download; building from source instead."
fi

if [ -z "$SCRIPT_DIR" ]; then
  if ! command -v git >/dev/null 2>&1; then
    echo "error: git is required to download Overtone from $REPO_URL." >&2
    exit 1
  fi
  TMP_CLONE=$(mktemp -d "${TMPDIR:-/tmp}/overtone-install.XXXXXX")
  echo "Cloning Overtone ($REPO_REF) from $REPO_URL..."
  git clone --depth 1 --branch "$REPO_REF" "$REPO_URL" "$TMP_CLONE"
  SCRIPT_DIR="$TMP_CLONE"
fi

# Build GUI bundle if web/ sources exist and npm is available
if [ -f "$SCRIPT_DIR/web/package.json" ] && [ -f "$SCRIPT_DIR/web/src/main.tsx" ]; then
  if command -v npm >/dev/null 2>&1; then
    echo "Building Overtone GUI assets..."
    (cd "$SCRIPT_DIR/web" && [ -d node_modules ] || npm install --no-audit --no-fund)
    (cd "$SCRIPT_DIR/web" && npm run build)
  elif [ ! -f "$SCRIPT_DIR/src/overtone/web_dist/index.html" ]; then
    echo "warning: npm not found; skipping Web UI build. Install Node.js (npm) and re-run ./install.sh to enable the GUI." >&2
  fi
fi

mkdir -p "$INSTALL_DIR" "$APP_DIR"
rm -rf "$APP_DIR"
mkdir -p "$APP_DIR"

# An older OVERTONE_REF has no CHANGELOG.md.
CHANGELOG=""
[ ! -f "$SCRIPT_DIR/CHANGELOG.md" ] || CHANGELOG="CHANGELOG.md"

tar \
  --exclude='.venv' \
  --exclude='__pycache__' \
  --exclude='.pytest_cache' \
  --exclude='*.pyc' \
  --exclude='*.egg-info' \
  --exclude='.git' \
  --exclude='web/node_modules' \
  -cf - -C "$SCRIPT_DIR" pyproject.toml README.md LICENSE $CHANGELOG src tests | tar -xf - -C "$APP_DIR"

if [ ! -x "$VENV_DIR/bin/python" ]; then
  if ! python3 -m venv "$VENV_DIR" >/dev/null 2>&1; then
    rm -rf "$VENV_DIR"
    python3 -m venv --without-pip "$VENV_DIR"
  fi
fi

if [ -x "$VENV_DIR/bin/pip" ]; then
  "$VENV_DIR/bin/pip" install --quiet --upgrade "setuptools>=77.0" "mcp>=1.9.0" "pyyaml>=6.0" "httpx>=0.28" "starlette>=0.39" "uvicorn>=0.31" "websockets>=14.0"
  "$VENV_DIR/bin/pip" install --quiet --no-build-isolation --no-deps "$APP_DIR"
elif command -v pip3 >/dev/null 2>&1; then
  pip3 --python "$VENV_DIR/bin/python" install --quiet --upgrade "setuptools>=77.0" "mcp>=1.9.0" "pyyaml>=6.0" "httpx>=0.28" "starlette>=0.39" "uvicorn>=0.31" "websockets>=14.0"
  pip3 --python "$VENV_DIR/bin/python" install --quiet --no-build-isolation --no-deps "$APP_DIR"
else
  echo "error: pip3 is required when python3-venv ensurepip is unavailable." >&2
  exit 1
fi

"$OVERTONE_BIN" install \
  --install-dir "$INSTALL_DIR" \
  --config-dir "$CONFIG_DIR" \
  --bin-dir "$BIN_DIR" \
  --gemini-config-dir "$GEMINI_CONFIG_DIR"

echo ""
echo "Overtone installed! Next steps:"
case ":$PATH:" in
  *":$BIN_DIR:"*) ;;
  *) echo "  export PATH=\"$BIN_DIR:\$PATH\"   # add to ~/.bashrc or ~/.zshrc" ;;
esac
echo "  overtone status   # verify Antigravity integration & Claude / Codex auth"
echo "  overtone start    # start local Dispatcher & GUI server (http://127.0.0.1:8798)"
echo "  overtone gui      # start & open Overtone GUI"
