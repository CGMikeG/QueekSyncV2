"""py2app configuration: builds QueekSync.app from main_qt.py.

    /path/to/build-venv/bin/python macos/setup.py py2app

The result in dist/QueekSync.app is a self-contained macOS app: click it in
Finder, the Dock or Launchpad and the PyQt6 UI opens with no Terminal window,
no virtual environment and no Python needed on the machine.

Build notes
-----------
* Run it with PYTHONPATH=src so py2app can see the `ui_qt` / `core` packages,
  which main_qt.py imports as top-level modules after adding src to sys.path.
* `packages` lists those source packages explicitly, because modulegraph cannot
  follow a runtime sys.path.insert().
"""

from setuptools import setup

APP = ["main_qt.py"]

OPTIONS = {
    "argv_emulation": False,
    "iconfile": "macos/QueekSync.icns",
    "packages": [
        "ui_qt",
        "core",
        # Imported lazily inside functions (and in try/except blocks), so
        # modulegraph cannot see them — they must be listed or scheduled syncs
        # and folder watching silently lose their engines at runtime.
        "paramiko",
        "cryptography",   # paramiko's dependency; Rust extension, needs listing
        "bcrypt",
        "nacl",
        "cffi",
        "watchdog",
        "schedule",
        "darkdetect",
    ],
    "includes": [
        "PyQt6.QtCore", "PyQt6.QtGui", "PyQt6.QtWidgets",
        # Compiled C extensions that the pure-Python packages above load by
        # name — py2app does not trace them from `packages`.
        "_cffi_backend",
        "_bcrypt",
    ],
    "excludes": ["tkinter", "customtkinter", "ui"],   # legacy customtkinter UI
    "strip": False,
    "plist": {
        "CFBundleName": "QueekSync",
        "CFBundleDisplayName": "QueekSync",
        "CFBundleIdentifier": "org.queeksync.app",
        "CFBundleShortVersionString": "2.0",
        "CFBundleVersion": "2.0",
        "LSApplicationCategoryType": "public.app-category.utilities",
        "LSMinimumSystemVersion": "11.0",
        "NSHighResolutionCapable": True,
        "NSRequiresAquaSystemAppearance": False,
    },
}

setup(
    name="QueekSync",
    app=APP,
    options={"py2app": OPTIONS},
    setup_requires=["py2app"],
)
