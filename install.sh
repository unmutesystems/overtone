#!/bin/sh
# Standalone installer for Overtone.
# Usage:
#   curl -fsSL https://raw.githubusercontent.com/unmutesystems/overtone/main/install.sh | sh
#   curl -fsSL https://raw.githubusercontent.com/unmutesystems/overtone/main/install.sh | sh -s -- uninstall
#   ./install.sh              # local checkout install
#   ./install.sh uninstall    # safely uninstall using manifest
set -eu

REPO_URL=${OVERTONE_REPO_URL:-https://github.com/unmutesystems/overtone.git}
REPO_REF=${OVERTONE_REF:-main}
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

# Detect local repository checkout; otherwise clone into a temporary directory (curl | sh mode).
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
cleanup() {
  if [ -n "$TMP_CLONE" ] && [ -d "$TMP_CLONE" ]; then
    rm -rf "$TMP_CLONE"
  fi
}
trap cleanup EXIT INT TERM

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

tar \
  --exclude='.venv' \
  --exclude='__pycache__' \
  --exclude='.pytest_cache' \
  --exclude='*.pyc' \
  --exclude='*.egg-info' \
  --exclude='.git' \
  --exclude='web/node_modules' \
  -cf - -C "$SCRIPT_DIR" pyproject.toml README.md LICENSE src tests | tar -xf - -C "$APP_DIR"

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
