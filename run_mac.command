#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
#  QueekSync launcher for macOS  —  double-click this file in Finder to start.
#
#  Companion to run.bat (Windows) and run_qt.sh (Linux / WSL).
#  It is self-locating, so it keeps working if the project folder moves.
#
#  On each launch it:
#    1. Finds a Python 3.10+ interpreter (Homebrew python3.13/3.12/3.11/3.10,
#       python.org installs, or any python3 on PATH that is new enough).
#    2. Creates the project-local .venv on first run.
#    3. Installs / updates dependencies from requirements.txt (only when
#       requirements.txt has changed since the last run).
#    4. Starts the PyQt6 UI.  Log: ~/Library/Logs/QueekSync.log
#
#  Safe to re-run. Close the Terminal window to quit the app.
# ─────────────────────────────────────────────────────────────────────────────

APP_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "$APP_DIR" || exit 1

LOG_DIR="$HOME/Library/Logs"
LOG="$LOG_DIR/QueekSync.log"
VENV="$APP_DIR/.venv"
VENV_PY="$VENV/bin/python"
STAMP="$APP_DIR/.queeksync-requirements.sha256"

mkdir -p "$LOG_DIR"

_die() {
    echo ""
    echo "════════════════════════════════════════════"
    echo "  QueekSync could not start."
    echo "  $1"
    echo "  Log: $LOG"
    echo "════════════════════════════════════════════"
    tail -25 "$LOG" 2>/dev/null
    echo ""
    # Only wait when a human is watching this window.
    if [ -t 0 ]; then
        echo "Press Return to close this window."
        read -r _
    fi
    exit 1
}

# ── 1 · Locate a usable Python (3.10 or newer) ───────────────────────────────
find_python() {
    local candidates=(
        /opt/homebrew/bin/python3.13
        /opt/homebrew/bin/python3.12
        /opt/homebrew/bin/python3.11
        /opt/homebrew/bin/python3.10
        /usr/local/bin/python3.13
        /usr/local/bin/python3.12
        /usr/local/bin/python3.11
        /usr/local/bin/python3.10
        /Library/Frameworks/Python.framework/Versions/3.13/bin/python3
        /Library/Frameworks/Python.framework/Versions/3.12/bin/python3
        /Library/Frameworks/Python.framework/Versions/3.11/bin/python3
        "$(command -v python3 2>/dev/null)"
    )
    local py
    for py in "${candidates[@]}"; do
        [ -n "$py" ] && [ -x "$py" ] || continue
        if "$py" -c 'import sys; sys.exit(0 if sys.version_info >= (3,10) else 1)' 2>/dev/null; then
            echo "$py"; return 0
        fi
    done
    return 1
}

STARTED=0

# Fast path: an existing venv with the packages already present.
if [ -x "$VENV_PY" ] && "$VENV_PY" -c "import PyQt6, paramiko, watchdog, schedule" >/dev/null 2>&1; then
    STARTED=1
fi

if [ "$STARTED" -eq 0 ]; then
    echo "──────────────────────────────────────────────"
    echo "  QueekSync — first-time setup / repair"
    echo "──────────────────────────────────────────────"

    PYTHON="$(find_python)" || {
        echo ""
        echo "  No Python 3.10 or newer was found on this Mac."
        echo "  Install it by running this in Terminal:"
        echo ""
        echo "      brew install python@3.13 python-tk@3.13"
        echo ""
        echo "  ...then double-click this launcher again."
        echo ""
        if [ -t 0 ]; then
            echo "Press Return to close this window."
            read -r _
        fi
        exit 1
    }
    echo "[QueekSync] Using $("$PYTHON" --version 2>&1) at $PYTHON"

    # Rebuild an existing venv that a too-old Python created.
    if [ -x "$VENV_PY" ]; then
        VENV_OK=$("$VENV_PY" -c 'import sys; print(1 if sys.version_info >= (3,10) else 0)' 2>/dev/null || echo 0)
        [ "$VENV_OK" = "1" ] || { echo "[QueekSync] Rebuilding outdated virtual environment..."; rm -rf "$VENV"; }
    fi

    if [ ! -x "$VENV_PY" ]; then
        echo "[QueekSync] Creating virtual environment..."
        "$PYTHON" -m venv "$VENV" || _die "could not create the virtual environment."
    fi

    "$VENV_PY" -m pip --version >/dev/null 2>&1 || "$VENV_PY" -m ensurepip --upgrade >/dev/null 2>&1 || true

    REQ_HASH="$(shasum -a 256 requirements.txt 2>/dev/null | awk '{print $1}')"
    if [ -f "$STAMP" ] && [ "$(cat "$STAMP" 2>/dev/null)" = "$REQ_HASH" ]; then
        echo "[QueekSync] Dependencies already up to date."
    else
        echo "[QueekSync] Installing dependencies (this takes a minute the first time)..."
        if "$VENV_PY" -m pip install --upgrade -r requirements.txt; then
            printf '%s\n' "$REQ_HASH" > "$STAMP"
        else
            _die "dependency installation failed."
        fi
    fi

    "$VENV_PY" -c "import PyQt6, paramiko, watchdog, schedule" >/dev/null 2>&1 \
        || _die "required packages are still missing after installation."
fi

# ── 2 · Launch ───────────────────────────────────────────────────────────────
echo ""
echo "──────────────────────────────────────────────"
echo "  Starting QueekSync (PyQt6 UI)"
echo "  Log: $LOG"
echo "  Leave this window open; close it to quit."
echo "──────────────────────────────────────────────"
echo ""

"$VENV_PY" main_qt.py "$@" 2>&1 | tee "$LOG"
STATUS=${PIPESTATUS[0]}

# A signal exit (128 + N) means the app was terminated from outside — force quit,
# `kill`, or the terminal window closing. That is a normal way to stop the app,
# so do not dress it up as a startup failure.
if [ "$STATUS" -ge 128 ]; then
    echo ""
    echo "[QueekSync] App closed (terminated by signal $((STATUS - 128))). Log: $LOG"
    exit 0
fi

if [ "$STATUS" -ne 0 ]; then
    _die "the app exited with status $STATUS."
fi
