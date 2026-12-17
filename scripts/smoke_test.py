#!/usr/bin/env python3
"""Cross-platform smoke check for QueekSync (Linux, Windows or macOS).

Run it from the project folder with the interpreter that has the requirements
installed:

    python scripts/smoke_test.py

It imports every shared module, builds the stylesheet for the platform it is
running on, then builds each UI panel on Qt's offscreen platform. Nothing opens
on screen. Exit code 0 means the code loads and the panels construct on this
machine; it does not exercise syncing itself.
"""

from __future__ import annotations

import os
import sys
import traceback

PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, PROJECT)
sys.path.insert(0, os.path.join(PROJECT, "src"))

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

MODULES = [
    "core.config", "core.profile", "core.peer", "core.syncer",
    "core.scheduler", "core.watcher",
    "ui_qt.theme", "ui_qt.crash_log", "ui_qt.peer_panel", "ui_qt.dashboard",
    "ui_qt.profiles_panel", "ui_qt.settings_panel", "ui_qt.monitor_panel",
    "ui_qt.app",
]

failures: list[str] = []


def main() -> int:
    print(f"platform: {sys.platform}   python: {sys.version.split()[0]}")

    import importlib
    for name in MODULES:
        try:
            importlib.import_module(name)
        except Exception as exc:                      # noqa: BLE001 - report, don't stop
            failures.append(f"import {name}: {type(exc).__name__}: {exc}")

    try:
        from ui_qt import theme as T
        for light in (False, True):
            qss = T.build_qss(light)
            assert "font-family" in qss and len(qss) > 1000
        print(f"stylesheet: ok  fonts={T.FONT_STACK}")
    except Exception as exc:                           # noqa: BLE001
        failures.append(f"stylesheet: {type(exc).__name__}: {exc}")

    # A Windows peer sends backslashes and drive roots; both must normalise the
    # same way on every host, or a favourite never matches its folder row.
    try:
        from core.peer import _remote_norm, _sftp_home
        from ui_qt.peer_panel import _leaf, _norm

        class _Sftp:
            """Just enough of an SFTP client to test home detection."""

            def __init__(self, realpath):
                self.realpath = realpath

            def normalize(self, _path):
                return self.realpath

        checks = [
            (_norm(r"C:\Users\me\Docs"), "C:/Users/me/Docs"),
            (_norm("C:/Users/me/Docs/"), "C:/Users/me/Docs"),
            (_leaf(r"C:\Users\me\Docs"), "Docs"),
            (_norm("C:/"), "C:/"),
            (_norm("C:\\"), "C:/"),
            (_norm("/Users/me/Docs/"), "/Users/me/Docs"),
            # remote paths are kept in the form SFTP listings use
            (_remote_norm("C:\\"), "/C:/"),
            (_remote_norm("D:/Projects/Web"), "/D:/Projects/Web"),
            (_remote_norm("/D:/Projects/"), "/D:/Projects"),
            # Windows OpenSSH home: realpath(".") -> /C:/Users/me (no shell probe)
            (_sftp_home(_Sftp("/C:/Users/me")), "/C:/Users/me"),
            (_sftp_home(_Sftp("C:/Users/me")), "/C:/Users/me"),
            (_sftp_home(_Sftp("C:/")), "/C:/"),
            (_sftp_home(_Sftp("/home/me/")), "/home/me"),
        ]
        wrong = [f"{got!r} != {want!r}" for got, want in checks if got != want]
        if wrong:
            failures.extend(f"windows paths: {w}" for w in wrong)
        else:
            print("windows paths: ok")
    except Exception as exc:                           # noqa: BLE001
        failures.append(f"windows paths: {type(exc).__name__}: {exc}")

    # Incoming connections: this computer as the far side of Peer Sync.
    try:
        from core.peerserver import connection_details, invite_text, ssh_port_open

        details = connection_details()
        assert isinstance(details["accepting"], bool)
        assert isinstance(ssh_port_open(), bool)
        assert isinstance(details["username"], str) and details["username"]
        sample = dict(details, addresses=["192.168.1.50"], hostname="host.local",
                      username="me", port=22, accepting=False)
        text = invite_text(sample)
        assert "192.168.1.50" in text and "host.local" in text and "me" in text
        print(f"incoming connections: ok  accepting={details['accepting']} "
              f"address={details['addresses'][:1] or details['hostname']}")
    except Exception as exc:                           # noqa: BLE001
        failures.append(f"incoming connections: {type(exc).__name__}: {exc}")

    try:
        from PyQt6.QtWidgets import QApplication
        from ui_qt.app import QueekSyncApp
        from ui_qt.crash_log import install_crash_log

        install_crash_log()
        app = QApplication.instance() or QApplication(sys.argv[:1])
        window = QueekSyncApp()
        window.resize(1200, 800)
        window.show()
        app.processEvents()
        for page in list(getattr(window, "_PAGE_TITLES", {})):
            window.navigate(page)
            app.processEvents()
        window.close()
        print("ui: ok  panels built offscreen")
    except Exception as exc:                           # noqa: BLE001
        failures.append(f"ui: {type(exc).__name__}: {exc}")
        traceback.print_exc()

    if failures:
        print("\nFAILED:")
        for line in failures:
            print("  -", line)
        return 1

    print("\nall checks passed")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
