#!/usr/bin/env bash
# One-time setup for Linux, macOS and WSL. Creates .venv and installs everything.
#   ./setup.sh            then:   .venv/bin/canvas-downloader
set -euo pipefail
cd "$(dirname "$0")"

PY="${PYTHON:-python3}"
if ! command -v "$PY" >/dev/null 2>&1; then
  echo "Python 3 was not found. Install Python 3.10 or newer first (e.g. 'sudo apt install python3 python3-venv')." >&2
  exit 1
fi
if ! "$PY" -c 'import sys; sys.exit(sys.version_info < (3, 10))'; then
  echo "Python 3.10 or newer is required (found $("$PY" --version 2>&1))." >&2
  exit 1
fi

echo "==> Creating virtual environment in .venv"
if ! "$PY" -m venv .venv 2>/dev/null; then
  echo "Could not create a virtual environment. On Ubuntu/WSL run: sudo apt install python3-venv" >&2
  exit 1
fi

echo "==> Installing Python packages"
.venv/bin/python -m pip install --quiet --upgrade pip
.venv/bin/python -m pip install --quiet -e .

echo "==> Installing the Chromium browser used for login and PDF export"
.venv/bin/python -m playwright install chromium

if [[ "$(uname -s)" == "Linux" ]]; then
  # Chromium needs a few system libraries that minimal Linux/WSL installs lack.
  if ! .venv/bin/python - <<'EOF' >/dev/null 2>&1
from playwright.sync_api import sync_playwright
with sync_playwright() as p:
    p.chromium.launch().close()
EOF
  then
    echo
    echo "Chromium is missing system libraries. Install them with:"
    echo "    sudo .venv/bin/python -m playwright install-deps chromium"
  fi
fi

if ! command -v ffmpeg >/dev/null 2>&1; then
  echo
  echo "Optional: install ffmpeg for videos that are only available as streams"
  echo "and for the best YouTube quality ('sudo apt install ffmpeg' or 'brew install ffmpeg')."
fi

echo
echo "Done. Start the download with:"
echo "    .venv/bin/canvas-downloader"
echo "A browser window opens for the Georgia Tech login (SSO + Duo)."
