
"""
Peer sync support.

Lets the user connect to another computer over SSH (SFTP), browse folders
on both machines, and sync the folders they select. The heavy lifting is
done by the existing sync engine; this module only manages the remote
connection, folder listing, and per-pair status comparison.
"""

from __future__ import annotations

import heapq
import json
import os
import shlex
import shutil
import stat as stat_mod
import subprocess
import threading
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from core.config import APP_DIR_NAME
from core.profile import EndpointConfig, FilterConfig, Profile, SyncOptions
from core.syncer import FileInfo, LocalFS, SFTPFS


DEFAULT_EXCLUDES: List[str] = list(FilterConfig().exclude_patterns)

# ---------------------------------------------------------------------------
# Fast remote listing: one `find` round trip instead of one SFTP listing per
# directory. The SFTP walk costs a measured 15.6 ms per directory, so a tree
# with 4,000 folders spent about a minute doing nothing but round trips.
# ---------------------------------------------------------------------------

_WALK_TEMPLATE = "find {root} -mindepth 1 -printf '%P\t%s\t%T@\t%y\n'"
_NEWEST_TEMPLATE = (
    "find {root} {prune}-type f -printf '%T@\t%s\t%P\n' | sort -rn | head -n {limit}"
)


_LOCAL_FIND: Optional[str] = shutil.which("find") if os.name != "nt" else None


def _run_local_find(cmd: str, timeout: float = 180.0) -> Optional[str]:
    """Run a local `find` one-liner. ``None`` = not usable on this machine."""
    if _LOCAL_FIND is None:
        return None
    try:
        proc = subprocess.run(cmd, shell=True, capture_output=True, text=True, timeout=timeout)
    except Exception:
        return None
    if proc.returncode == 0:
        return proc.stdout
    err = (proc.stderr or "").lower()
    if "no such file or directory" in err:
        raise FileNotFoundError(proc.stderr.strip() or "path not found")
    return None   # no -printf (e.g. BSD/macOS find) or other trouble -> Python walk


def _parse_newest(out: str, target: str, exclude: List[str]) -> List[FileInfo]:
    """Parse `%T@\t%s\t%P` lines into FileInfo, honouring the excludes."""
    cache: Dict[str, bool] = {}
    name_cache: Optional[Dict[Tuple[str, bool], bool]] = (
        {} if not any("/" in p for p in exclude) else None
    )
    newest: List[FileInfo] = []
    for line in out.splitlines():
        parts = line.split("\t")
        if len(parts) != 3:
            continue
        mtime, size, rel = parts
        if not rel:
            continue
        if _path_excluded(rel, exclude, [], False, cache, name_cache):
            continue
        try:
            newest.append(FileInfo(f"{target}/{rel}", rel, int(size or 0), float(mtime or 0), False))
        except ValueError:
            continue
    newest.sort(key=lambda f: f.mtime, reverse=True)
    return newest


def _dir_excluded(rel_dir: str, exclude: List[str], cache: Dict[str, bool]) -> bool:
    """Memoised: is this folder excluded, or inside an excluded folder?

    The SFTP walk never descends into an excluded directory, so a flat `find`
    listing has to reproduce that or it drags in every file under `venv/` and
    `__pycache__/` as bogus differences. Memoising per folder keeps the check
    linear: a tree of 85,000 files holds only a few thousand folders.
    """
    if not rel_dir:
        return False
    hit = cache.get(rel_dir)
    if hit is not None:
        return hit
    parent, _, name = rel_dir.rpartition("/")
    if parent and _dir_excluded(parent, exclude, cache):
        result = True
    else:
        result = LocalFS._excluded(name, exclude, [], rel_dir, is_dir=True)
    cache[rel_dir] = result
    return result


def _path_excluded(
    rel: str,
    exclude: List[str],
    include: List[str],
    is_dir: bool,
    cache: Dict[str, bool],
    name_cache: Optional[Dict[Tuple[str, bool], bool]] = None,
) -> bool:
    """True when this entry OR any of its parent folders is excluded.

    ``name_cache`` may be supplied when no pattern is path-qualified: matching
    then depends on the entry's name and type only, which saves re-running the
    pattern list for every file (126,000 lines cost ~3s of fnmatch without it).
    """
    parent, _, name = rel.rpartition("/")
    if parent and _dir_excluded(parent, exclude, cache):
        return True
    if name_cache is None:
        return LocalFS._excluded(name, exclude, include, rel, is_dir=is_dir)
    key = (name, is_dir)
    hit = name_cache.get(key)
    if hit is None:
        hit = LocalFS._excluded(name, exclude, include, rel, is_dir=is_dir)
        name_cache[key] = hit
    return hit


def _find_prune_clause(patterns: List[str]) -> str:
    """Turn folder excludes into a `find` prelude that skips whole trees.

    Only plain name patterns can be handed to `find -name`; anything with a
    path separator is filtered in Python afterwards instead.
    """
    parts = []
    for pat in patterns:
        pat = (pat or "").strip()
        if not pat or "/" in pat or "\\" in pat:
            continue
        parts.append("-name " + shlex.quote(pat))
    if not parts:
        return ""
    return f"\\( {' -o '.join(parts)} \\) -prune -o "

# ---------------------------------------------------------------------------
# Content-type classification (used by the pre-sync safety check so the user
# can see at a glance what kind of files each folder holds).
# ---------------------------------------------------------------------------

_CONTENT_CATEGORIES: List[Tuple[str, frozenset]] = [
    ("Images", frozenset({".jpg", ".jpeg", ".png", ".gif", ".bmp", ".webp", ".svg",
                          ".tiff", ".tif", ".heic", ".ico", ".raw", ".psd"})),
    ("Documents", frozenset({".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx",
                             ".txt", ".md", ".rtf", ".odt", ".ods", ".odp", ".csv", ".epub"})),
    ("Code", frozenset({".py", ".js", ".ts", ".jsx", ".tsx", ".java", ".c", ".h", ".cpp",
                        ".hpp", ".cs", ".go", ".rs", ".rb", ".php", ".sh", ".bash",
                        ".html", ".htm", ".css", ".json", ".yaml", ".yml", ".toml",
                        ".xml", ".sql", ".vue", ".ipynb", ".lua", ".swift", ".kt",
                        ".m", ".dart"})),
    ("Audio", frozenset({".mp3", ".wav", ".flac", ".ogg", ".m4a", ".aac", ".opus", ".wma"})),
    ("Video", frozenset({".mp4", ".mkv", ".avi", ".mov", ".webm", ".flv", ".wmv", ".m4v"})),
    ("Archives", frozenset({".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz", ".zst"})),
]
_OTHER_CONTENT = "Other files"
_CONTENT_ORDER: List[str] = [label for label, _ in _CONTENT_CATEGORIES] + [_OTHER_CONTENT]


def classify_file_type(name: str) -> str:
    """Return the content category of a file name (images/documents/code/…)."""
    ext = os.path.splitext(name)[1].lower()
    for label, exts in _CONTENT_CATEGORIES:
        if ext in exts:
            return label
    return _OTHER_CONTENT


# ---------------------------------------------------------------------------
# "Program files only" compare mode
#
# A folder of videos, recordings or generated data outweighs the handful of
# source files in any count-scored verdict, so a folder holding a brand-new
# project used to read as "that PC has the newer version". This mode restricts
# the comparison to source code, config and project metadata, which is what
# actually answers "which computer has the latest software?".
# ---------------------------------------------------------------------------

PROGRAM_EXTENSIONS = frozenset({
    # source
    ".py", ".pyw", ".pyi", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".vue", ".svelte",
    ".java", ".kt", ".kts", ".scala", ".groovy", ".c", ".h", ".cc", ".cpp", ".cxx",
    ".hpp", ".hh", ".hxx", ".cs", ".fs", ".vb", ".go", ".rs", ".rb", ".php", ".pl",
    ".pm", ".lua", ".swift", ".m", ".mm", ".dart", ".r", ".jl", ".ex", ".exs", ".erl",
    ".hrl", ".clj", ".cljs", ".hs", ".ml", ".mli", ".elm", ".zig", ".nim", ".asm",
    ".s", ".svelte", ".astro", ".vue",
    # scripts
    ".sh", ".bash", ".zsh", ".fish", ".ps1", ".bat", ".cmd",
    # schema / queries / shaders
    ".sql", ".graphql", ".gql", ".proto", ".glsl", ".vert", ".frag", ".comp",
    # markup, styles, config
    ".html", ".htm", ".css", ".scss", ".sass", ".less", ".json", ".jsonc", ".json5",
    ".yaml", ".yml", ".toml", ".ini", ".cfg", ".conf", ".properties", ".xml", ".qml",
    ".gradle", ".cmake", ".mk", ".tf", ".hcl", ".dockerfile", ".bicep",
    # docs that version a project
    ".md", ".rst", ".ipynb",
})

PROGRAM_NAMES = frozenset({
    "makefile", "gnumakefile", "dockerfile", "containerfile", "cmakelists.txt",
    "requirements.txt", "constraints.txt", "setup.py", "setup.cfg", "pyproject.toml",
    "manifest.in", "package.json", "package-lock.json", "yarn.lock", "pnpm-lock.yaml",
    "tsconfig.json", "jsconfig.json", "vite.config.js", "vite.config.ts",
    "webpack.config.js", "rollup.config.js", "cargo.toml", "cargo.lock", "go.mod",
    "go.sum", "gemfile", "gemfile.lock", "composer.json", "pom.xml", "build.gradle",
    "settings.gradle", "gradlew", "procfile", "tox.ini", "pytest.ini", "ruff.toml",
    ".gitignore", ".gitattributes", ".dockerignore", ".editorconfig", ".env.example",
})


def is_program_file(rel_path: str) -> bool:
    """True when a path is source code, a script, config or project metadata."""
    name = os.path.basename((rel_path or "").replace("\\", "/")).lower()
    if not name:
        return False
    return name in PROGRAM_NAMES or os.path.splitext(name)[1] in PROGRAM_EXTENSIONS


def _program_only(files: List[FileInfo]) -> List[FileInfo]:
    """Keep only the program files, leaving directory rows out."""
    return [f for f in files if not f.is_dir and is_program_file(f.rel_path)]

# Name of the favourites file each computer keeps in its home directory.
# It lives in the home dir so the *other* computer can read it over SFTP
# and show these folders immediately when connecting.
FAVORITES_FILE_NAME = ".queeksync-favorites.json"


def favorites_file_path() -> str:
    """Absolute path of this computer's favourites file."""
    return os.path.join(os.path.expanduser("~"), FAVORITES_FILE_NAME)


def load_local_favorites() -> List[str]:
    """Load this computer's favourite folder paths (may be empty)."""
    try:
        with open(favorites_file_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        favs = data.get("favorites", []) if isinstance(data, dict) else []
        return [f for f in favs if isinstance(f, str)]
    except Exception:
        return []


def save_local_favorites(paths: List[str]) -> None:
    """Persist this computer's favourite folder paths."""
    cleaned = sorted({os.path.normpath(p) for p in paths if p})
    data = {"version": 1, "favorites": cleaned}
    tmp = favorites_file_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, favorites_file_path())


def add_local_favorite(path: str) -> bool:
    """Add a favourite folder. Returns True when newly added."""
    norm = os.path.normpath(path)
    favs = load_local_favorites()
    if norm in favs:
        return False
    favs.append(norm)
    save_local_favorites(favs)
    return True


def remove_local_favorite(path: str) -> bool:
    """Remove a favourite folder. Returns True when it was present."""
    norm = os.path.normpath(path)
    favs = load_local_favorites()
    if norm not in favs:
        return False
    favs.remove(norm)
    save_local_favorites(favs)
    return True


# ---------------------------------------------------------------------------
# Peer sync list
# ---------------------------------------------------------------------------

# Name of the sync-list file each computer keeps in its home directory.
# The other computer downloads it over SFTP and can sync those folders with
# one click - like favourites, but as "please sync these folders" instead
# of "pin these folders".
SYNC_LIST_FILE_NAME = ".queeksync-sync-list.json"


def sync_list_path() -> str:
    """Absolute path of this computer's sync-list file."""
    return os.path.join(os.path.expanduser("~"), SYNC_LIST_FILE_NAME)


def load_local_sync_list() -> List[str]:
    """Load this computer's sync-list folder paths (may be empty)."""
    try:
        with open(sync_list_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        folders = data.get("folders", []) if isinstance(data, dict) else []
        return [f for f in folders if isinstance(f, str)]
    except Exception:
        return []


def save_local_sync_list(paths: List[str]) -> None:
    """Persist this computer's sync-list folder paths."""
    cleaned = sorted({os.path.normpath(p) for p in paths if p})
    data = {"version": 1, "folders": cleaned}
    tmp = sync_list_path() + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, sync_list_path())


def add_to_sync_list(path: str) -> bool:
    """Add a folder to the sync list. Returns True when newly added."""
    norm = os.path.normpath(path)
    items = load_local_sync_list()
    if norm in items:
        return False
    items.append(norm)
    save_local_sync_list(items)
    return True


def remove_from_sync_list(path: str) -> bool:
    """Remove a folder from the sync list. Returns True when it was present."""
    norm = os.path.normpath(path)
    items = load_local_sync_list()
    if norm not in items:
        return False
    items.remove(norm)
    save_local_sync_list(items)
    return True


def read_remote_sync_list(peer: "PeerConnection") -> List[str]:
    """Read the other computer's sync-list folders over SFTP (empty if none)."""
    try:
        remote_path = f"{peer.home_dir.rstrip('/')}/{SYNC_LIST_FILE_NAME}"
        with peer.sftp_lock, peer.sftp.open(remote_path, "r") as fh:
            data = json.load(fh)
        folders = data.get("folders", []) if isinstance(data, dict) else []
        return [_remote_norm(f) for f in folders if isinstance(f, str)]
    except Exception:
        return []


# ---------------------------------------------------------------------------
# Saved peer connections
# ---------------------------------------------------------------------------

@dataclass
class PeerConnectionConfig:
    """A saved connection to another computer for Peer Sync."""

    name: str
    host: str
    port: int = 22
    username: str = ""
    password: str = ""
    remember_password: bool = True


def peer_connections_path() -> str:
    """Absolute path of the saved-connections file (app config dir)."""
    if os.name == "nt":
        base = os.environ.get("APPDATA", os.path.expanduser("~"))
    else:
        base = os.environ.get("XDG_CONFIG_HOME", os.path.expanduser("~/.config"))
    return os.path.join(base, APP_DIR_NAME, "peer_connections.json")


def load_peer_connections() -> List[PeerConnectionConfig]:
    """Load saved Peer Sync connections (empty when none exist)."""
    try:
        with open(peer_connections_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        entries = data.get("connections", []) if isinstance(data, dict) else data
        conns = []
        for e in entries:
            if not isinstance(e, dict) or not e.get("host"):
                continue
            conns.append(
                PeerConnectionConfig(
                    name=str(e.get("name") or e["host"]),
                    host=str(e["host"]),
                    port=int(e.get("port") or 22),
                    username=str(e.get("username") or ""),
                    password=str(e.get("password") or ""),
                    remember_password=bool(e.get("remember_password", True)),
                )
            )
        return conns
    except Exception:
        return []


def save_peer_connections(conns: List[PeerConnectionConfig]) -> None:
    """Persist saved Peer Sync connections."""
    data = {
        "version": 1,
        "connections": [
            {
                "name": c.name,
                "host": c.host,
                "port": c.port,
                "username": c.username,
                "password": c.password if c.remember_password else "",
                "remember_password": c.remember_password,
            }
            for c in conns
        ],
    }
    path = peer_connections_path()
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
    os.replace(tmp, path)


def upsert_peer_connection(conn: PeerConnectionConfig) -> bool:
    """Add or replace a saved connection (matched by name). Returns True when new."""
    conns = load_peer_connections()
    existing = next((c for c in conns if c.name == conn.name), None)
    if existing is not None:
        existing.host = conn.host
        existing.port = conn.port
        existing.username = conn.username
        existing.password = conn.password if conn.remember_password else ""
        existing.remember_password = conn.remember_password
        save_peer_connections(conns)
        return False
    conns.append(conn)
    save_peer_connections(conns)
    return True


def delete_peer_connection(name: str) -> bool:
    """Remove a saved connection by name. Returns True when it existed."""
    conns = load_peer_connections()
    remaining = [c for c in conns if c.name != name]
    if len(remaining) == len(conns):
        return False
    save_peer_connections(remaining)
    return True


def rename_peer_connection(old_name: str, new_name: str) -> bool:
    """Rename a saved connection, keeping its position in the list.

    Returns True when the rename happened; False when the old name is
    missing, the new name is empty, or the new name is already taken.
    """
    new_name = (new_name or "").strip()
    if not new_name or new_name == old_name:
        return False
    conns = load_peer_connections()
    if any(c.name == new_name for c in conns):
        return False
    conn = next((c for c in conns if c.name == old_name), None)
    if conn is None:
        return False
    conn.name = new_name
    save_peer_connections(conns)
    return True


def touch_peer_connection(name: str) -> None:
    """Move a connection to the front of the list (most recently used)."""
    conns = load_peer_connections()
    conn = next((c for c in conns if c.name == name), None)
    if conn is None:
        return
    conns.remove(conn)
    conns.insert(0, conn)
    save_peer_connections(conns)


def read_remote_favorites(peer: "PeerConnection") -> List[str]:
    """Read the other computer's favourite folders over SFTP (empty if none)."""
    try:
        remote_path = f"{peer.home_dir.rstrip('/')}/{FAVORITES_FILE_NAME}"
        with peer.sftp_lock, peer.sftp.open(remote_path, "r") as fh:
            data = json.load(fh)
        favs = data.get("favorites", []) if isinstance(data, dict) else []
        # Canonicalise on read too: the other computer may have written the list
        # itself (Windows drive paths without the leading slash, or backslashes),
        # while the folder rows here are keyed on the SFTP form.
        return [_remote_norm(f) for f in favs if isinstance(f, str)]
    except Exception:
        return []


def _sftp_home(sftp) -> str:
    """Login folder of the SFTP session, in the form the server accepts.

    SFTP's own realpath of "." is used instead of a shell command: Windows
    OpenSSH hands SFTP sessions paths like ``/C:/Users/me`` and cannot run the
    POSIX ``printf "$HOME"`` probe at all. Without this the home folder fell
    back to ``/home/<user>`` (a path that does not exist on Windows), so saving
    a favourite there failed with ``[Errno 2] No such file``.
    """
    try:
        real = (sftp.normalize(".") or "").strip()
    except Exception:
        return ""
    if not real or real == ".":
        return ""
    real = real.replace("\\", "/")
    if len(real) >= 2 and real[1] == ":" and not real.startswith("/"):
        real = "/" + real                 # C:/Users/me -> /C:/Users/me (Win32-OpenSSH form)
    if not real.endswith(":/"):
        real = real.rstrip("/") or "/"
    return real


def _remote_norm(path: str) -> str:
    """Normalise a path that lives on the other computer (always POSIX).

    The other computer may be Windows: its paths arrive as ``C:\\Users\\me\\Docs``
    and are stored in the POSIX form the rest of the peer code expects. A drive
    root keeps its slash — ``C:/`` is the root of drive C, whereas ``C:`` means
    "the current folder on drive C" and would point somewhere else entirely.
    """
    posix = path.replace("\\", "/")
    if len(posix) >= 2 and posix[1] == ":" and not posix.startswith("/"):
        # "D:/Projects" -> "/D:/Projects": the form SFTP listings use, so a path
        # written by the other computer still matches the folder rows here.
        posix = "/" + posix
    trimmed = posix.rstrip("/")
    if not trimmed:
        return "/"
    if trimmed.endswith(":"):               # "/D:" is the root of drive D
        return trimmed + "/"
    return trimmed


def write_remote_favorites(peer: "PeerConnection", paths: List[str]) -> None:
    """Replace the other computer's favourites file over SFTP.

    Written to a temporary file and renamed into place, so losing the
    connection mid-write cannot leave the other computer with a truncated
    favourites file. Raises on failure so the caller can tell the user.
    """
    remote_path = f"{peer.home_dir.rstrip('/')}/{FAVORITES_FILE_NAME}"
    tmp_path = remote_path + ".tmp"
    if peer.sftp is None:
        raise RuntimeError("Not connected to the other computer.")
    cleaned = sorted({_remote_norm(p) for p in paths if p})
    payload = json.dumps({"version": 1, "favorites": cleaned}, indent=2)
    with peer.sftp_lock:          # one channel: writes must not race a listing
        with peer.sftp.open(tmp_path, "w") as fh:
            fh.write(payload)
        try:
            peer.sftp.posix_rename(tmp_path, remote_path)
        except IOError:
            # Server without the POSIX rename extension: remove then rename.
            try:
                peer.sftp.remove(remote_path)
            except IOError:
                pass
            peer.sftp.rename(tmp_path, remote_path)


def add_remote_favorite(peer: "PeerConnection", path: str) -> bool:
    """Add a folder to the other computer's own favourites over SFTP.

    The favourite is stored on that computer, so it shows up there too and
    any other computer connecting to it sees the same ★ row. Returns True
    when newly added, False when it was already a favourite; raises when the
    write fails.
    """
    norm = _remote_norm(path)
    favs = read_remote_favorites(peer)
    if any(_remote_norm(f) == norm for f in favs):
        return False
    write_remote_favorites(peer, favs + [norm])
    return True


def remove_remote_favorite(peer: "PeerConnection", path: str) -> bool:
    """Remove a folder from the other computer's own favourites over SFTP.

    Returns True when it was a favourite, False when it was not; raises when
    the write fails.
    """
    norm = _remote_norm(path)
    favs = read_remote_favorites(peer)
    kept = [f for f in favs if _remote_norm(f) != norm]
    if len(kept) == len(favs):
        return False
    write_remote_favorites(peer, kept)
    return True


# ---------------------------------------------------------------------------
# Remote connection
# ---------------------------------------------------------------------------

class PeerConnection:
    """An SSH/SFTP connection to another computer."""

    def __init__(
        self,
        host: str,
        port: int,
        username: str,
        password: str = "",
        key_file: str = "",
    ) -> None:
        self.host = host
        self.port = port
        self.username = username
        self.password = password
        self.key_file = key_file
        self._ssh = None
        self._sftp = None
        self.home_dir: str = ""
        self._find_ok: Optional[bool] = None   # does the other side have a usable `find`?
        # paramiko's SFTPClient is NOT thread-safe and one request pair in flight
        # can block for ever when two threads share it. Every use of this channel
        # must hold this lock (measured: 4 overlapping listdir calls = deadlock).
        self._sftp_lock = threading.RLock()

    # ------------------------------------------------------------------

    @property
    def connected(self) -> bool:
        return self._sftp is not None

    @property
    def sftp(self):
        """The live paramiko SFTP client (owned by this connection)."""
        return self._sftp

    @property
    def sftp_lock(self) -> "threading.RLock":
        """Re-entrant lock guarding ``sftp`` — hold it around every channel call."""
        return self._sftp_lock

    def connect(self) -> str:
        """Open the SSH/SFTP connection. Returns the remote home directory."""
        import paramiko  # type: ignore[import]

        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        client.connect(
            hostname=self.host,
            port=self.port,
            username=self.username,
            password=self.password or None,
            key_filename=os.path.expanduser(self.key_file) if self.key_file else None,
            timeout=10,
        )
        self._ssh = client
        with self._sftp_lock:
            self._sftp = client.open_sftp()
        # A dead channel used to block a reader for ever (the UI froze instead of
        # reporting an error); a timeout turns that into a normal exception.
        try:
            channel = self._sftp.get_channel()
            if channel is not None:
                channel.settimeout(30.0)
            transport = client.get_transport()
            if transport is not None:
                transport.set_keepalive(15)
        except Exception:
            pass

        home = _sftp_home(self._sftp)
        if not home:
            # Shell probe for servers where realpath(".") is not useful. Windows
            # OpenSSH runs this in cmd.exe, where `printf "$HOME"` produces
            # nothing — that is why the SFTP realpath is tried first.
            try:
                _stdin, stdout, _stderr = client.exec_command("printf '%s' \"$HOME\"", timeout=10)
                home = stdout.read().decode("utf-8", "replace").strip()
            except Exception:
                home = ""
        if not home:
            home = f"/home/{self.username}" if self.username else "/"
        self.home_dir = home
        return home

    def disconnect(self) -> None:
        if self._sftp is not None:
            try:
                with self._sftp_lock:
                    self._sftp.close()
            except Exception:
                pass
        if self._ssh is not None:
            try:
                self._ssh.close()
            except Exception:
                pass
        self._sftp = None
        self._ssh = None
        self.home_dir = ""

    # ------------------------------------------------------------------
    # Fast remote listing (one round trip for a whole tree)
    # ------------------------------------------------------------------

    def exec_capture(self, cmd: str, timeout: float = 180.0) -> Tuple[str, str, int]:
        """Run a shell command on the other computer: (stdout, stderr, exit code)."""
        if self._ssh is None:
            raise RuntimeError("Not connected to the other computer.")
        _stdin, stdout, stderr = self._ssh.exec_command(cmd, timeout=timeout)
        out = stdout.read().decode("utf-8", "replace")
        err = stderr.read().decode("utf-8", "replace")
        return out, err, stdout.channel.recv_exit_status()

    def _run_find(self, cmd: str) -> Optional[str]:
        """Run a `find` one-liner, returning its stdout.

        ``None`` means the other computer cannot run it (no ``find``, or a
        version without ``-printf``) so the caller should fall back to the slow
        SFTP walk. Raises FileNotFoundError when the target path is gone.
        """
        out, err, status = self.exec_capture(cmd)
        if status == 0:
            self._find_ok = True
            return out
        low = err.lower()
        if "no such file or directory" in low:
            self._find_ok = True
            raise FileNotFoundError(err.strip() or "path not found")
        if "-printf" in low or "unknown predicate" in low or "not found" in low:
            self._find_ok = False
            return None
        return None

    def walk_files_fast(
        self,
        root: str,
        exclude: Optional[List[str]] = None,
        include: Optional[List[str]] = None,
    ) -> Optional[List[FileInfo]]:
        """List a whole remote tree in ONE round trip. ``None`` = unsupported."""
        if self._ssh is None or self._sftp is None or self._find_ok is False:
            return None
        target = root.rstrip("/") or "/"
        out = self._run_find(_WALK_TEMPLATE.format(root=shlex.quote(target)))
        if out is None:
            return None

        excl = exclude if exclude is not None else DEFAULT_EXCLUDES
        include_patterns = include or []
        cache: Dict[str, bool] = {}
        # Path-qualified patterns ("docs/**") make the decision depend on the
        # entry's full path, so only cache by name when there are none.
        name_cache: Optional[Dict[Tuple[str, bool], bool]] = (
            {} if not any("/" in p for p in list(excl) + include_patterns) else None
        )
        folders: List[FileInfo] = []
        for line in out.splitlines():
            parts = line.split("\t")
            if len(parts) != 4:
                continue
            rel, size, mtime, kind = parts
            if not rel:
                continue
            is_dir = kind == "d"
            if _path_excluded(rel, excl, include_patterns, is_dir, cache, name_cache):
                continue
            try:
                folders.append(FileInfo(f"{target}/{rel}", rel, int(size or 0), float(mtime or 0), is_dir))
            except ValueError:
                continue
        return folders

    def newest_files_fast(
        self,
        root: str,
        limit: int = 10,
        exclude: Optional[List[str]] = None,
    ) -> Optional[List[FileInfo]]:
        """The ``limit`` most recently modified files, in ONE round trip.

        The remote side does the sorting (`find ... | sort -rn | head`), so this
        never depends on how many files the folder holds. ``None`` = unsupported
        (fall back to a full scan); raises FileNotFoundError when the path is gone.
        """
        if self._ssh is None or self._sftp is None or self._find_ok is False:
            return None
        target = root.rstrip("/") or "/"
        excl = exclude if exclude is not None else DEFAULT_EXCLUDES
        out = self._run_find(
            _NEWEST_TEMPLATE.format(
                root=shlex.quote(target),
                prune=_find_prune_clause(excl),
                limit=max(1, int(limit)),
            )
        )
        if out is None:
            return None
        return _parse_newest(out, target, excl)

    # ------------------------------------------------------------------

    def list_folders(self, path: str) -> List[dict]:
        """List top-level directories under ``path`` on the remote machine.

        Returns a list of ``{"name", "mtime", "size"}`` dicts sorted by name.
        Raises FileNotFoundError when the remote path does not exist.
        """
        folders: List[dict] = []
        with self._sftp_lock:
            entries = self._sftp.listdir_attr(path)
        for attr in entries:
            if stat_mod.S_ISDIR(attr.st_mode):
                folders.append(
                    {
                        "name": attr.filename,
                        "mtime": float(attr.st_mtime or 0),
                        "size": int(attr.st_size or 0),
                    }
                )
        folders.sort(key=lambda d: d["name"].lower())
        return folders

    def make_endpoint(self, path: str) -> EndpointConfig:
        return EndpointConfig(
            type="sftp",
            path=path,
            host=self.host,
            port=self.port,
            username=self.username,
            password=self.password,
            key_file=self.key_file,
        )


# ---------------------------------------------------------------------------
# Local folder listing
# ---------------------------------------------------------------------------

def list_local_folders(path: str) -> List[dict]:
    """List top-level directories under a local path.

    Returns the same shape as :meth:`PeerConnection.list_folders`.
    Raises FileNotFoundError when the path does not exist.
    """
    folders: List[dict] = []
    with os.scandir(path) as it:
        for entry in it:
            try:
                if entry.is_dir(follow_symlinks=False):
                    st = entry.stat(follow_symlinks=False)
                    folders.append({"name": entry.name, "mtime": st.st_mtime, "size": 0})
            except OSError:
                continue
    folders.sort(key=lambda d: d["name"].lower())
    return folders


# ---------------------------------------------------------------------------
# Places on the other computer
# ---------------------------------------------------------------------------

@dataclass
class PeerPlace:
    """A browsable location on the other computer (drive, home, filesystem root)."""

    label: str
    path: str
    kind: str = "drive"     # "home" | "root" | "drive"


# Mount roots that hold removable / extra drives on Linux. Windows mounts get
# listed too (the drive letters appear as folders under the SFTP root). Plain
# /media is deliberately excluded - it would list the user's own media folder
# (/media/<user>) as if it were a drive.
_DRIVE_ROOTS: Tuple[str, ...] = ("/media/{user}", "/run/media/{user}", "/mnt")


def remote_places(peer: "PeerConnection") -> List[PeerPlace]:
    """Browsable locations on the other computer, drives included.

    Returns its home folder, the filesystem root, and every mounted volume
    (each folder under /media/<user>, /run/media/<user>, /mnt and /media) so a
    base folder on another drive can be picked without typing its path.
    """
    places: List[PeerPlace] = []
    seen: set = set()

    def _add(label: str, path: str, kind: str) -> None:
        norm = path.rstrip("/") or "/"
        if not norm or norm in seen:
            return
        seen.add(norm)
        places.append(PeerPlace(label=label, path=norm, kind=kind))

    home = (peer.home_dir or "").rstrip("/")
    username = peer.username or os.path.basename(home)
    _add("Home folder", home, "home")
    _add("File system", "/", "root")

    for root in _DRIVE_ROOTS:
        root_path = root.format(user=username).rstrip("/") or "/"
        try:
            for folder in peer.list_folders(root_path):
                _add(folder["name"], f"{root_path}/{folder['name']}", "drive")
        except Exception:
            continue
    return places


# ---------------------------------------------------------------------------
# Per-folder scan results
# ---------------------------------------------------------------------------

@dataclass
class FolderScan:
    """Summary of one folder (local or remote)."""

    name: str
    path: str
    file_count: int = 0
    latest_mtime: float = 0.0
    total_size: int = 0
    error: str = ""
    missing: bool = False     # folder does not exist on that side
    contents: Dict[str, int] = field(default_factory=dict)  # category -> count
    latest_name: str = ""     # rel path of the newest file (shown by compare)

    def summary_line(self) -> str:
        if self.missing:
            return "not present"
        if self.error:
            return f"error: {self.error}"
        from datetime import datetime
        when = datetime.fromtimestamp(self.latest_mtime).strftime("%Y-%m-%d %H:%M") if self.latest_mtime else "never"
        return f"{self.file_count} file(s), latest {when}"

    def content_summary(self) -> str:
        """Human-readable breakdown of what this folder holds, e.g.
        '3 documents · 2 images · 1 archive'."""
        if not self.contents:
            return "no files"
        parts = []
        for label in _CONTENT_ORDER:
            n = self.contents.get(label, 0)
            if n:
                parts.append(f"{n} {label.lower()}")
        return " · ".join(parts)


def _summarize(name: str, path: str, files: List[FileInfo]) -> FolderScan:
    files_only = [f for f in files if not f.is_dir]
    newest = max(files_only, key=lambda f: f.mtime, default=None)
    latest = newest.mtime if newest is not None else 0.0
    total = sum(f.size for f in files_only)
    contents: Dict[str, int] = {}
    for f in files_only:
        cat = classify_file_type(f.rel_path)
        contents[cat] = contents.get(cat, 0) + 1
    return FolderScan(
        name=name,
        path=path,
        file_count=len(files_only),
        latest_mtime=latest,
        total_size=total,
        contents=contents,
        latest_name=newest.rel_path if newest is not None else "",
    )


def _scan_local_files(path: str, exclude: Optional[List[str]],
                      code_only: bool = False) -> Tuple[List[FileInfo], str, bool]:
    """Scan a local folder. Returns (files, error, missing)."""
    try:
        files = LocalFS.scan(path, [], exclude if exclude is not None else DEFAULT_EXCLUDES)
        return (_program_only(files) if code_only else files), "", False
    except FileNotFoundError:
        return [], "", True
    except Exception as exc:
        return [], str(exc), False


def _scan_remote_files(peer: PeerConnection, path: str, exclude: Optional[List[str]],
                       code_only: bool = False) -> Tuple[List[FileInfo], str, bool]:
    """Scan a remote folder. Returns (files, error, missing).

    Prefers a single `find` round trip (see ``PeerConnection.walk_files_fast``)
    and falls back to walking the tree one SFTP listing at a time when the other
    computer cannot run it.
    """
    excl = exclude if exclude is not None else DEFAULT_EXCLUDES

    def _keep(files: List[FileInfo]) -> List[FileInfo]:
        return _program_only(files) if code_only else files

    try:
        fast = peer.walk_files_fast(path, excl)
        if fast is not None:
            return _keep(fast), "", False
    except FileNotFoundError:
        return [], "", True
    except Exception:
        pass   # unsupported/failed -> slow path below
    fs = SFTPFS(
        peer.host,
        peer.port,
        peer.username,
        peer.password,
        peer.key_file,
        sftp=peer.sftp,
    )
    try:
        with peer.sftp_lock:      # the shared channel: never walk it concurrently
            files = fs.scan(path, [], exclude if exclude is not None else DEFAULT_EXCLUDES)
        return _keep(files), "", False
    except FileNotFoundError:
        return [], "", True
    except Exception as exc:
        return [], str(exc), False


def scan_local_folder(path: str, name: str, exclude: Optional[List[str]] = None) -> FolderScan:
    """Recursively scan a local folder (respecting default excludes)."""
    files, error, missing = _scan_local_files(path, exclude)
    if missing:
        return FolderScan(name=name, path=path, missing=True)
    if error:
        return FolderScan(name=name, path=path, error=error)
    return _summarize(name, path, files)


def scan_remote_folder(peer: PeerConnection, path: str, name: str, exclude: Optional[List[str]] = None) -> FolderScan:
    """Recursively scan a remote folder over the peer's SFTP connection."""
    files, error, missing = _scan_remote_files(peer, path, exclude)
    if missing:
        return FolderScan(name=name, path=path, missing=True)
    if error:
        return FolderScan(name=name, path=path, error=error)
    return _summarize(name, path, files)


def compare_pair(
    peer: PeerConnection,
    local_path: str,
    remote_path: str,
    name: str,
    exclude: Optional[List[str]] = None,
    code_only: bool = False,
) -> PairCompare:
    """Scan both sides of one folder pair and produce a full comparison.

    The returned :class:`PairCompare` has the per-file diff counters filled
    in, so its ``verdict`` reflects which side is actually newer.
    """
    local_files, local_error, local_missing = _scan_local_files(local_path, exclude, code_only)
    remote_files, remote_error, remote_missing = _scan_remote_files(peer, remote_path, exclude,
                                                                   code_only)

    local = FolderScan(name=name, path=local_path)
    if local_missing:
        local.missing = True
    elif local_error:
        local.error = local_error
    else:
        local = _summarize(name, local_path, local_files)

    remote = FolderScan(name=name, path=remote_path)
    if remote_missing:
        remote.missing = True
    elif remote_error:
        remote.error = remote_error
    else:
        remote = _summarize(name, remote_path, remote_files)

    cmp = compare_folders(name, local, remote)
    cmp.code_only = code_only
    if not (local.error or local.missing or remote.error or remote.missing):
        (
            cmp.local_newer_files,
            cmp.remote_newer_files,
            cmp.same_files,
            cmp.only_local_files,
            cmp.only_remote_files,
        ) = diff_file_maps(local_files, remote_files)
        cmp.only_local_names, cmp.only_remote_names = diff_file_name_lists(local_files, remote_files)
    return cmp


# ---------------------------------------------------------------------------
# Quick compare: the newest few files only
# ---------------------------------------------------------------------------

QUICK_COMPARE_LIMIT = 10   # how many newest files each side contributes


def _newest_local_files(
    path: str, limit: int, exclude: List[str], code_only: bool = False
) -> Tuple[List[FileInfo], str, bool]:
    """The ``limit`` newest local files: (files, error, missing).

    A local `find` answers this in a fraction of the time a full Python walk
    needs (0.2 s versus 2.5 s for 53,000 files), and the walk is the fallback
    for machines without a GNU `find`.
    """
    target = path.rstrip("/") or "/"
    # In program-only mode the newest N *program* files are wanted, so ask for a
    # wider sample: filtering after the cut would hide code behind recent media.
    want = max(1, int(limit)) * 12 if code_only else max(1, int(limit))
    if _LOCAL_FIND is not None:
        try:
            out = _run_local_find(
                _NEWEST_TEMPLATE.format(
                    root=shlex.quote(target),
                    prune=_find_prune_clause(exclude),
                    limit=want,
                )
            )
            if out is not None:
                rows = _parse_newest(out, target, exclude)
                if code_only:
                    rows = _program_only(rows)[:limit]
                return rows, "", False
        except FileNotFoundError:
            return [], "", True
        except Exception:
            pass   # fall through to the Python walk
    try:
        files = [f for f in LocalFS.scan(path, [], exclude) if not f.is_dir]
    except FileNotFoundError:
        return [], "", True
    except Exception as exc:
        return [], str(exc), False
    if code_only:
        files = _program_only(files)
    return heapq.nlargest(limit, files, key=lambda f: f.mtime), "", False


def quick_compare(
    peer: PeerConnection,
    local_path: str,
    remote_path: str,
    name: str,
    limit: int = QUICK_COMPARE_LIMIT,
    exclude: Optional[List[str]] = None,
    code_only: bool = False,
) -> PairCompare:
    """Compare only the newest ``limit`` files on each side.

    Answers "which computer holds the newer work?" without walking either tree
    completely: the other computer's newest files arrive in one round trip
    (`find ... | sort -rn | head`) and the local side comes from a local walk.
    ``PairCompare.quick`` marks the result, because the file counts describe the
    sample, not the folder total.

    Only files present on BOTH sides are scored: a file that merely missed the
    other side's newest-N sample says nothing about the folder as a whole, and
    counting those produced bogus "mixed"/"local_newer" verdicts on folders that
    were simply much larger on one side. Sample files that exist on one side
    only are still reported (``only_local_names`` / ``only_remote_names``).
    """
    excl = exclude if exclude is not None else DEFAULT_EXCLUDES

    local_files, local_error, local_missing = _newest_local_files(local_path, limit, excl,
                                                                 code_only)
    sample = max(1, int(limit)) * 12 if code_only else limit   # wide enough to filter

    remote_files: List[FileInfo] = []
    remote_error = ""
    remote_missing = False
    try:
        fast = peer.newest_files_fast(remote_path, sample, excl)
    except FileNotFoundError:
        fast, remote_missing = None, True
    except Exception as exc:
        fast, remote_error = None, str(exc)
    if fast is not None:
        remote_files = _program_only(fast)[:limit] if code_only else fast
    elif not (remote_missing or remote_error):
        # No usable `find` over there: fall back to a full scan, then keep the newest.
        scanned, remote_error, remote_missing = _scan_remote_files(peer, remote_path, excl,
                                                                   code_only)
        if not (remote_error or remote_missing):
            pool = _program_only(scanned) if code_only else [f for f in scanned if not f.is_dir]
            remote_files = heapq.nlargest(limit, pool, key=lambda f: f.mtime)

    local = FolderScan(name=name, path=local_path)
    if local_missing:
        local.missing = True
    elif local_error:
        local.error = local_error
    else:
        local = _summarize(name, local_path, local_files)

    remote = FolderScan(name=name, path=remote_path)
    if remote_missing:
        remote.missing = True
    elif remote_error:
        remote.error = remote_error
    else:
        remote = _summarize(name, remote_path, remote_files)

    cmp = compare_folders(name, local, remote)
    cmp.quick = True
    cmp.quick_limit = limit
    cmp.code_only = code_only
    if not (local.error or local.missing or remote.error or remote.missing):
        local_names = {f.rel_path for f in local_files}
        remote_names = {f.rel_path for f in remote_files}
        shared = local_names & remote_names
        shared_local = [f for f in local_files if f.rel_path in shared]
        shared_remote = [f for f in remote_files if f.rel_path in shared]
        (
            cmp.local_newer_files,
            cmp.remote_newer_files,
            cmp.same_files,
            _only_local,
            _only_remote,
        ) = diff_file_maps(shared_local, shared_remote)
        # Report the one-sided sample files without letting them decide the
        # verdict (see the docstring): a bigger folder would always "win".
        cmp.only_local_names = sorted(local_names - shared)
        cmp.only_remote_names = sorted(remote_names - shared)
        cmp.only_local_files = 0
        cmp.only_remote_files = 0
        if not shared:
            # Nothing overlapping to compare: the newest file decides.
            if local.latest_mtime > remote.latest_mtime + 2:
                cmp.local_newer_files = 1
            elif remote.latest_mtime > local.latest_mtime + 2:
                cmp.remote_newer_files = 1
            else:
                cmp.same_files = 1
    return cmp


# ---------------------------------------------------------------------------
# Pair comparison (which side is newer?)
# ---------------------------------------------------------------------------

@dataclass
class PairCompare:
    """Result of comparing one local folder with one remote folder."""

    name: str
    local: FolderScan
    remote: FolderScan
    local_newer_files: int = 0
    remote_newer_files: int = 0
    same_files: int = 0
    only_local_files: int = 0
    only_remote_files: int = 0
    only_local_names: List[str] = field(default_factory=list)   # rel paths
    only_remote_names: List[str] = field(default_factory=list)  # rel paths
    quick: bool = False          # quick compare: the newest files only
    quick_limit: int = 0         # how many newest files each side contributed
    code_only: bool = False      # program files only (source, config, metadata)

    # ------------------------------------------------------------------

    @property
    def verdict(self) -> str:
        """One of: error, empty, only_local, only_remote, in_sync,
        local_newer, remote_newer, mixed, new_files_local, new_files_remote.

        "Which side has the newer version?" is answered by *when each side
        was last worked on*, not by how many files differ: 30 files that
        changed a month ago must not outvote one file edited an hour ago.
        The differing-file counts stay available as detail; the winner is
        decided by :attr:`newest_side` (the most recent file mtime)."""
        if self.local.missing and self.remote.missing:
            return "empty"
        if self.local.missing:
            return "only_remote"
        if self.remote.missing:
            return "only_local"
        if self.local.error or self.remote.error:
            return "error"
        if self.local.file_count == 0 and self.remote.file_count == 0:
            return "empty"
        if self.local.file_count > 0 and self.remote.file_count == 0:
            return "only_local"
        if self.local.file_count == 0 and self.remote.file_count > 0:
            return "only_remote"

        if (
            self.local_newer_files == 0
            and self.remote_newer_files == 0
            and self.only_local_files == 0
            and self.only_remote_files == 0
        ):
            return "in_sync"

        # A brand-new project is not a "newer version". When nothing is actually
        # newer on either side and every difference is one-sided, say that plainly
        # instead of letting the file counts crown one computer as newer.
        if self.local_newer_files == 0 and self.remote_newer_files == 0:
            if self.only_local_files and not self.only_remote_files:
                return "new_files_local"
            if self.only_remote_files and not self.only_local_files:
                return "new_files_remote"

        # Both sides differ in a genuinely two-way way (or the file counts tie):
        # crown the side that was *last worked on*. This is what matches the
        # user's own record of "when did I last touch this app" — counting
        # changed files instead let a pile of old edits outvote one fresh one.
        side = self.newest_side
        if side == "local":
            return "local_newer"
        if side == "remote":
            return "remote_newer"
        return "mixed"

    @property
    def sync_action(self) -> str:
        v = self.verdict
        if v in ("only_local", "new_files_local"):
            return "copy to other PC"
        if v in ("only_remote", "new_files_remote"):
            return "copy to this PC"
        if v in ("in_sync", "empty"):
            return "nothing to do"
        if v == "error":
            return "blocked"
        return "two-way sync"

    def detail_text(self) -> str:
        parts = [
            f"{self.same_files} in sync",
            f"{self.local_newer_files} newer on this PC",
            f"{self.remote_newer_files} newer on other PC",
        ]
        if self.only_local_files:
            parts.append(f"{self.only_local_files} only on this PC")
        if self.only_remote_files:
            parts.append(f"{self.only_remote_files} only on other PC")
        text = "  ·  ".join(parts)
        if self.code_only:
            text += "  ·  program files only"
        return text

    # ------------------------------------------------------------------
    # Pre-sync safety reporting

    @property
    def has_differences(self) -> bool:
        """True when the two folders differ in a way the user should be
        warned about before syncing: different file names, newer files on
        either side, or one of the folders missing/empty."""
        if self.local.error or self.remote.error:
            return False
        return bool(
            self.only_local_names
            or self.only_remote_names
            or self.local_newer_files
            or self.remote_newer_files
            or self.local.missing
            or self.remote.missing
            or self.local.file_count == 0
            or self.remote.file_count == 0
        )

    def difference_lines(self) -> List[str]:
        """Human-readable warnings for the pre-sync dialog (empty strings
        omitted). Distinguishes missing folders from genuinely empty ones."""
        lines: List[str] = []
        if self.local.missing:
            lines.append("This PC folder does not exist — nothing will be copied from it.")
        elif not self.local.error and self.local.file_count == 0:
            lines.append("This PC folder is empty — nothing will be copied from it.")
        if self.remote.missing:
            lines.append("Other PC folder does not exist — nothing will be copied from it.")
        elif not self.remote.error and self.remote.file_count == 0:
            lines.append("Other PC folder is empty — nothing will be copied from it.")
        if self.only_local_names:
            lines.append(
                f"{len(self.only_local_names)} file(s) only on this PC: {_short_list(self.only_local_names)}"
            )
        if self.only_remote_names:
            lines.append(
                f"{len(self.only_remote_names)} file(s) only on other PC: {_short_list(self.only_remote_names)}"
            )
        if self.local_newer_files:
            lines.append(f"{self.local_newer_files} file(s) newer on this PC")
        if self.remote_newer_files:
            lines.append(f"{self.remote_newer_files} file(s) newer on other PC")
        return lines

    @property
    def newest_side(self) -> str:
        """Which side holds the most recently modified file.

        "local" / "remote" when that side's newest file is more than 2s
        newer (same heuristic as the per-file diff), "tie" when both
        sides have the same newest mtime, "none" when either side is
        missing, errored, or has no files. This answers "which side has
        the latest update" even when the per-file counts tie (mixed).
        """
        if self.local.error or self.remote.error:
            return "none"
        if self.local.missing or self.remote.missing:
            return "none"
        if self.local.latest_mtime <= 0 and self.remote.latest_mtime <= 0:
            return "none"
        if self.local.latest_mtime > self.remote.latest_mtime + 2:
            return "local"
        if self.remote.latest_mtime > self.local.latest_mtime + 2:
            return "remote"
        return "tie"

    @property
    def newest_mtime(self) -> float:
        """The single most recent file modification time across both sides."""
        return max(self.local.latest_mtime, self.remote.latest_mtime)


def compare_folders(name: str, local: FolderScan, remote: FolderScan) -> PairCompare:
    """Compare two already-scanned folders file by file.

    The caller is responsible for scanning both sides; this function only
    needs the two FolderScan summaries (mtime/size aggregates are used for
    the verdict when a full file diff is unavailable, otherwise the caller
    may fill in the diff counters directly).
    """
    return PairCompare(name=name, local=local, remote=remote)


def _short_list(names: List[str], max_show: int = 6) -> str:
    """Comma-join file names, truncating with '+N more' when long."""
    shown = names[:max_show]
    text = ", ".join(shown)
    if len(names) > max_show:
        text += f", … (+{len(names) - max_show} more)"
    return text


def diff_file_name_lists(
    local_files: List[FileInfo],
    remote_files: List[FileInfo],
) -> Tuple[List[str], List[str]]:
    """Return (only_local_names, only_remote_names) — rel paths of files
    present on exactly one side (sorted)."""
    local_names = {f.rel_path for f in local_files if not f.is_dir}
    remote_names = {f.rel_path for f in remote_files if not f.is_dir}
    return sorted(local_names - remote_names), sorted(remote_names - local_names)


def diff_file_maps(
    local_files: List[FileInfo],
    remote_files: List[FileInfo],
) -> Tuple[int, int, int, int, int]:
    """Diff two file lists and return
    (local_newer, remote_newer, same, only_local, only_remote).

    A file is "newer" when its size differs or its mtime differs by more
    than 2 seconds (same heuristic as the sync engine).
    """
    local_map: Dict[str, FileInfo] = {f.rel_path: f for f in local_files if not f.is_dir}
    remote_map: Dict[str, FileInfo] = {f.rel_path: f for f in remote_files if not f.is_dir}

    local_newer = 0
    remote_newer = 0
    same = 0
    only_local = 0
    only_remote = 0

    for rel in set(local_map) | set(remote_map):
        lf = local_map.get(rel)
        rf = remote_map.get(rel)
        if lf is None:
            only_remote += 1
        elif rf is None:
            only_local += 1
        elif lf.size == rf.size and abs(lf.mtime - rf.mtime) <= 2:
            same += 1
        elif lf.mtime > rf.mtime + 2:
            local_newer += 1
        elif rf.mtime > lf.mtime + 2:
            remote_newer += 1
        elif lf.size != rf.size:
            # Same timestamp, different content: prefer the larger side
            if lf.size > rf.size:
                local_newer += 1
            else:
                remote_newer += 1
        else:
            same += 1

    return local_newer, remote_newer, same, only_local, only_remote


# ---------------------------------------------------------------------------
# Profile construction for a selected pair
# ---------------------------------------------------------------------------

def build_peer_profile(
    folder_name: str,
    local_path: str,
    remote_cfg: EndpointConfig,
    mode: str = "two_way",
    host_label: str = "",
    remote_path: str = "",
    direction: str = "local_to_remote",
) -> Profile:
    """Build a Profile that syncs one local folder with one remote folder.

    ``direction`` is "local_to_remote" (or "two_way", where local is the
    source) or "remote_to_local" (for folders that only exist remotely).
    """
    label = f"Peer: {folder_name}" + (f" ({host_label})" if host_label else "")
    p = Profile(name=label, color="#8b5cf6")
    p.description = (
        f"Peer sync of '{folder_name}' between this computer and "
        f"{remote_cfg.username}@{remote_cfg.host}"
    )
    remote = EndpointConfig.from_dict(remote_cfg.to_dict())
    if remote_path:
        remote.path = remote_path
    if direction == "remote_to_local":
        p.source = remote
        p.destination = EndpointConfig(type="local", path=local_path)
    else:
        p.source = EndpointConfig(type="local", path=local_path)
        p.destination = remote
    p.options = SyncOptions(mode=mode, preserve_timestamps=True, delete_extra=False)
    return p


def _match_orientation(profile: Profile, local_path: str, remote_cfg: EndpointConfig) -> bool:
    """True when a profile syncs the given local folder with the given remote folder,
    regardless of which endpoint is the source."""
    local_norm = os.path.normpath(os.path.expanduser(local_path))
    remote_path = remote_cfg.path.rstrip("/")
    s, d = profile.source, profile.destination

    if s.type == "local" and d.type == "sftp":
        return (
            os.path.normpath(os.path.expanduser(s.path)) == local_norm
            and d.host == remote_cfg.host
            and d.port == remote_cfg.port
            and d.username == remote_cfg.username
            and d.path.rstrip("/") == remote_path
        )
    if s.type == "sftp" and d.type == "local":
        return (
            os.path.normpath(os.path.expanduser(d.path)) == local_norm
            and s.host == remote_cfg.host
            and s.port == remote_cfg.port
            and s.username == remote_cfg.username
            and s.path.rstrip("/") == remote_path
        )
    return False


def find_peer_profile(profile_mgr, local_path: str, remote_cfg: EndpointConfig) -> Optional[Profile]:
    """Find an existing profile for the same local folder + remote folder pair.

    Re-using the profile keeps the Profiles page tidy across repeated
    peer syncs and lets the user schedule the pair later.
    """
    for p in profile_mgr.all():
        if _match_orientation(p, local_path, remote_cfg):
            return p
    return None


def find_or_create_peer_profile(profile_mgr, profile: Profile) -> Profile:
    """Return the existing profile for this pair (updated), or save and return ``profile``."""
    if profile.source.type == "local":
        local_path, remote_cfg = profile.source.path, profile.destination
    else:
        local_path, remote_cfg = profile.destination.path, profile.source

    existing = find_peer_profile(profile_mgr, local_path, remote_cfg)
    if existing is not None:
        existing.name = profile.name
        existing.description = profile.description
        existing.color = profile.color
        existing.source = profile.source
        existing.destination = profile.destination
        existing.options = profile.options
        return existing
    profile_mgr.save(profile)
    return profile


# ---------------------------------------------------------------------------
# Pair plan (what the user has selected)
# ---------------------------------------------------------------------------

@dataclass
class PeerPlan:
    """One selected sync pair from the peer panel."""

    name: str
    key: str = ""            # unique row key (path-based)
    local_path: str = ""
    remote_path: str = ""
    local_checked: bool = False
    remote_checked: bool = False
    compare: Optional[PairCompare] = None

    @property
    def both_sides(self) -> bool:
        return self.local_checked and self.remote_checked

    @property
    def mode(self) -> str:
        return "two_way" if self.both_sides else "one_way"

    @property
    def direction(self) -> str:
        if self.both_sides:
            return "two-way"
        if self.local_checked:
            return "this PC → other PC"
        return "other PC → this PC"

    def build_profile(
        self,
        local_root: str,
        remote_root: str,
        remote_cfg: EndpointConfig,
        host_label: str,
        mode: Optional[str] = None,
        direction: Optional[str] = None,
    ) -> Profile:
        if self.local_checked:
            local_path = self.local_path or os.path.join(local_root, self.name)
        else:
            local_path = os.path.join(local_root, self.name)
        if self.remote_checked:
            remote_path = self.remote_path or f"{remote_root.rstrip('/')}/{self.name}"
        else:
            remote_path = f"{remote_root.rstrip('/')}/{self.name}"
        if mode is None:
            mode = self.mode
        if direction is None:
            direction = "remote_to_local" if self.remote_checked and not self.local_checked else "local_to_remote"
        return build_peer_profile(
            self.name,
            local_path,
            remote_cfg,
            mode=mode,
            host_label=host_label,
            remote_path=remote_path,
            direction=direction,
        )
