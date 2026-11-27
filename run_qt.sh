#!/usr/bin/env bash
# QueekSync launcher for Linux / WSL (PyQt6 UI).
#
# Bootstraps the app's own virtual environment on first run: creates .venv
# (if missing), installs every dependency from requirements.txt (skipped when
# nothing changed since the last run), then launches the app.
set -e

LOG="$HOME/.local/share/QueekSync/queeksync.log"
mkdir -p "$(dirname "$LOG")"

_die() {
    echo ""
    echo "══════════════════════════════════════════"
    echo "  QueekSync failed to start. Error log:"
    echo "  $LOG"
    echo "══════════════════════════════════════════"
    echo ""
    tail -30 "$LOG" 2>/dev/null || true
    if [ -t 1 ]; then
        read -rp "Press Enter to close..." _
    fi
    exit 1
}
trap _die ERR

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$SCRIPT_DIR"

# ── WSLg display setup ───────────────────────────────────────────────────────
if grep -qi microsoft /proc/version 2>/dev/null; then
    export DISPLAY="${DISPLAY:-:0}"
    export WAYLAND_DISPLAY="${WAYLAND_DISPLAY:-wayland-0}"
    export XDG_RUNTIME_DIR="${XDG_RUNTIME_DIR:-/mnt/wslg/runtime-dir}"
fi

# ── Own virtual environment ──────────────────────────────────────────────────
# Find a Python 3.10+ interpreter. On macOS `python3` is usually Apple's 3.9,
# which is too old, so Homebrew and python.org locations are checked first.
find_python() {
    check_py() {
        [ -n "$1" ] && [ -x "$1" ] || return 1
        "$1" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null
    }
    local candidates=()
    if [ "$(uname -s)" = "Darwin" ]; then
        candidates=(
            /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12
            /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3.10
            /usr/local/bin/python3.13 /usr/local/bin/python3.12
            /usr/local/bin/python3.11 /usr/local/bin/python3.10
            /Library/Frameworks/Python.framework/Versions/3.13/bin/python3
            /Library/Frameworks/Python.framework/Versions/3.12/bin/python3
            /Library/Frameworks/Python.framework/Versions/3.11/bin/python3
        )
    fi
    candidates+=("$(command -v python3 2>/dev/null)" "$(command -v python 2>/dev/null)")
    local py
    for py in "${candidates[@]}"; do
        if check_py "$py"; then
            echo "$py"; return 0
        fi
    done
    return 1
}

if ! PYTHON="$(find_python)"; then
    echo "[QueekSync] ERROR: no Python 3.10 or newer found." >&2
    if [ "$(uname -s)" = "Darwin" ]; then
        echo "[QueekSync]        On macOS install it with: brew install python@3.13 python-tk@3.13" >&2
    else
        echo "[QueekSync]        Install Python 3.10+ and re-run." >&2
    fi
    exit 1
fi
echo "[QueekSync] Using $("$PYTHON" --version 2>&1) at $PYTHON"

VENV="$SCRIPT_DIR/.venv"
VENV_PY="$VENV/bin/python"
STAMP=".queeksync-requirements.sha256"

if [ -f "$VENV_PY" ]; then
    VENV_OK=$("$VENV_PY" -c 'import sys; print(1 if sys.version_info >= (3,10) else 0)' 2>/dev/null || echo 0)
    if [ "$VENV_OK" != "1" ]; then
        echo "[QueekSync] Rebuilding virtual environment created by an older Python..."
        rm -rf "$VENV"
    fi
fi

if [ ! -f "$VENV_PY" ]; then
    echo "[QueekSync] Creating virtual environment..."
    "$PYTHON" -m venv "$VENV"
fi

if ! "$VENV_PY" -m pip --version >/dev/null 2>&1; then
    echo "[QueekSync] Installing pip..."
    "$VENV_PY" -m ensurepip --upgrade >/dev/null 2>&1 || true
fi

# Install all dependencies (requirements.txt) when needed; the stamp keeps
# repeat launches fast. This is what guarantees paramiko/PyQt6/... exist.
REQ_HASH="$("$PYTHON" -c "import hashlib;print(hashlib.sha256(open('requirements.txt','rb').read()).hexdigest())" 2>/dev/null || true)"
if [ -f "$STAMP" ] && [ "$(cat "$STAMP" 2>/dev/null || true)" = "$REQ_HASH" ]; then
    :
else
    echo "[QueekSync] Installing dependencies into the app virtual environment..."
    "$VENV_PY" -m pip install --quiet --upgrade -r requirements.txt
    printf '%s\n' "$REQ_HASH" > "$STAMP"
fi

# ── Launch ───────────────────────────────────────────────────────────────────
echo "[QueekSync] Starting (PyQt6 UI)... (log: $LOG)"
"$VENV_PY" main_qt.py "$@" 2>&1 | tee "$LOG"
