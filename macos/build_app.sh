#!/bin/bash
# ─────────────────────────────────────────────────────────────────────────────
#  Rebuilds QueekSync.app — the clickable macOS app (no Terminal window).
#
#  Usage:   ./macos/build_app.sh [destination-folder]
#
#  Default destination: /Applications. Re-run this after pulling new code or
#  changing dependencies; the built app bundles Python, PyQt6 and the rest, so
#  the machine it runs on needs nothing installed.
#
#  Build steps: locate Python 3.10+, create a build virtual environment at
#  ~/.queeksync-build-venv (kept out of the app), install requirements + py2app,
#  build the icon, then run macos/setup.py py2app.
# ─────────────────────────────────────────────────────────────────────────────
set -euo pipefail

HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
APP_DIR="$(cd "$HERE/.." && pwd)"
DEST="${1:-/Applications}"
BUILD_VENV="${QS_BUILD_VENV:-$HOME/.queeksync-build-venv}"

die() { echo "[build] ERROR: $1" >&2; exit 1; }

# ── 1 · Python 3.10+ ─────────────────────────────────────────────────────────
find_python() {
    local candidates=(
        /opt/homebrew/bin/python3.13 /opt/homebrew/bin/python3.12 /opt/homebrew/bin/python3.11 /opt/homebrew/bin/python3.10
        /usr/local/bin/python3.13 /usr/local/bin/python3.12 /usr/local/bin/python3.11 /usr/local/bin/python3.10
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

PYTHON="$(find_python)" || die "no Python 3.10 or newer found (try: brew install python@3.13)"

# ── 2 · Build environment ────────────────────────────────────────────────────
if [ ! -x "$BUILD_VENV/bin/python" ]; then
    echo "[build] creating build environment at $BUILD_VENV"
    "$PYTHON" -m venv "$BUILD_VENV"
fi
echo "[build] installing build requirements (quiet; cached after the first run)"
"$BUILD_VENV/bin/python" -m pip install --quiet --upgrade pip
"$BUILD_VENV/bin/python" -m pip install --quiet -r "$APP_DIR/requirements.txt" py2app

# ── 3 · Icon ─────────────────────────────────────────────────────────────────
ICONSET="$(mktemp -d)/QueekSync.iconset"
mkdir -p "$ICONSET"
for size in 16 32 64 128 256 512 1024; do
    sips -z "$size" "$size" "$HERE/icon.png" --out "$ICONSET/icon_${size}x${size}.png" >/dev/null
done
cp "$ICONSET/icon_32x32.png"   "$ICONSET/icon_16x16@2x.png"
cp "$ICONSET/icon_64x64.png"   "$ICONSET/icon_32x32@2x.png"
cp "$ICONSET/icon_256x256.png" "$ICONSET/icon_128x128@2x.png"
cp "$ICONSET/icon_512x512.png" "$ICONSET/icon_256x256@2x.png"
iconutil -c icns "$ICONSET" -o "$HERE/QueekSync.icns"

# ── 4 · Build the app ────────────────────────────────────────────────────────
cd "$APP_DIR"
rm -rf build dist
echo "[build] freezing the app (a minute or two)..."
PYTHONPATH="$APP_DIR/src" "$BUILD_VENV/bin/python" "$HERE/setup.py" py2app >/dev/null 2>"$HERE/build.log" \
    || die "py2app failed — see macos/build.log"

[ -d "$APP_DIR/dist/QueekSync.app" ] || die "py2app produced no app bundle"

# Package metadata: some libraries call importlib.metadata.version() at import
# time and raise PackageNotFoundError when the .dist-info folder is missing
# (paramiko does exactly this), and py2app does not copy that metadata. Copy it
# in or Peer Sync imports fail only once the app is frozen.
SITE_PKGS="$("$BUILD_VENV/bin/python" -c 'import site; print(site.getsitepackages()[0])')"
BUNDLE_LIB="$APP_DIR/dist/QueekSync.app/Contents/Resources/lib/python3.13"
if [ -d "$BUNDLE_LIB" ]; then
    for info in "$SITE_PKGS"/*.dist-info; do
        [ -d "$info" ] || continue
        cp -R "$info" "$BUNDLE_LIB/" 2>/dev/null || true
    done
fi

# ── 5 · Install ──────────────────────────────────────────────────────────────
mkdir -p "$DEST"
rm -rf "$DEST/QueekSync.app"
cp -R "$APP_DIR/dist/QueekSync.app" "$DEST/QueekSync.app"
/System/Library/Frameworks/CoreServices.framework/Frameworks/LaunchServices.framework/Support/lsregister -f "$DEST/QueekSync.app" >/dev/null 2>&1 || true

echo "[build] installed $DEST/QueekSync.app  ($(du -sh "$DEST/QueekSync.app" | awk '{print $1}'))"
echo "[build] click it in Finder, the Dock or Launchpad."
