"""Server side of Peer Sync: can other computers connect to this one?

Peer Sync always dials out over SSH, so this computer needs no QueekSync code
to receive a sync — only an SSH server (Remote Login on macOS, sshd on Linux,
OpenSSH Server on Windows). These helpers answer "is it on?", "what do the
other computers type in?", and turn it on where the OS allows it.
"""

from __future__ import annotations

import getpass
import os
import shutil
import socket
import subprocess
import sys
from typing import Dict, List, Tuple

SSH_PORT = 22

# System Settings panes that hold the Remote Login switch (macOS 13+ first).
_SHARING_URLS = (
    "x-apple.systempreferences:com.apple.Sharing-Settings.extension",
    "x-apple.systempreferences:com.apple.preferences.sharing",
)


def ssh_port_open(port: int = SSH_PORT) -> bool:
    """True when something answers on this computer's SSH port."""
    for host in ("127.0.0.1", "::1"):
        try:
            with socket.create_connection((host, port), timeout=0.8):
                return True
        except OSError:
            continue
    return False


def lan_addresses() -> List[str]:
    """IPv4 addresses other computers on the network can reach, best first."""
    ips: List[str] = []
    # The address the routing table would pick for outbound traffic. No packet
    # is sent; a UDP connect only asks the kernel which interface it would use.
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("10.255.255.255", 1))
            ip = s.getsockname()[0]
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    try:
        for info in socket.getaddrinfo(socket.gethostname(), None, socket.AF_INET):
            ip = str(info[4][0])
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips


def connection_details(port: int = SSH_PORT) -> Dict[str, object]:
    """Everything the other computer needs to connect to this one."""
    return {
        "username": getpass.getuser(),
        "port": port,
        "addresses": lan_addresses(),
        "hostname": socket.gethostname(),
        "accepting": ssh_port_open(port),
    }


def invite_text(details: Dict[str, object]) -> str:
    """Copy-and-paste block for the QueekSync connection form on the other computer."""
    lines = ["QueekSync - Peer Sync: connect to this computer"]
    addresses = [str(a) for a in (details.get("addresses") or [])]
    if addresses:
        lines.append(f"IP address : {addresses[0]}")
    hostname = str(details.get("hostname") or "")
    if hostname:
        lines.append(f"Hostname   : {hostname}")
    lines.append(f"SSH port   : {details.get('port', SSH_PORT)}")
    lines.append(f"Username   : {details.get('username', '')}")
    lines.append("Password   : this computer's login password")
    return "\n".join(lines)


def enable_ssh_server() -> Tuple[bool, str]:
    """Turn this computer's SSH server on, asking for admin approval if needed.

    Returns (now_accepting, message).  The caller reports the message; it is
    empty or an OS error when the user cancels the approval dialog.
    """
    if sys.platform == "darwin":
        script = ('do shell script "/usr/sbin/systemsetup -setremotelogin on" '
                  'with administrator privileges')
        try:
            result = subprocess.run(["osascript", "-e", script],
                                    capture_output=True, text=True, timeout=180)
        except (OSError, subprocess.TimeoutExpired) as exc:
            return False, f"Could not ask macOS for administrator approval: {exc}"
        if result.returncode == 0:
            return ssh_port_open(), "Remote Login is on."
        return False, (result.stderr or result.stdout or "Cancelled.").strip()

    if sys.platform.startswith("linux"):
        systemctl = shutil.which("systemctl")
        pkexec = shutil.which("pkexec")
        if systemctl and pkexec:
            for unit in ("ssh", "sshd"):
                result = subprocess.run([pkexec, systemctl, "enable", "--now", unit],
                                        capture_output=True, text=True)
                if result.returncode == 0:
                    return ssh_port_open(), "The SSH server is on."
            return False, "Could not enable the SSH service."
        return False, ("Install and enable an SSH server first "
                       "(sudo apt install openssh-server, then sudo systemctl enable --now ssh).")

    if sys.platform == "win32":
        return False, ("Turn on Settings -> System -> Optional features -> OpenSSH Server, "
                       "then start the 'OpenSSH SSH Server' service.")
    return False, "This system has no SSH server that QueekSync can switch on."


def open_sharing_settings() -> bool:
    """Open the macOS System Settings page that holds the Remote Login switch."""
    if sys.platform != "darwin":
        return False
    for url in _SHARING_URLS:
        try:
            if subprocess.run(["open", url], capture_output=True).returncode == 0:
                return True
        except OSError:
            continue
    return False
