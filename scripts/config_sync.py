#!/usr/bin/env python3
"""Omarchy config-sync backend.

Every command prints a single JSON object to stdout. QML and tests both
speak this interface. Network git operations never prompt; they fail with
a message instead of hanging the panel.
"""
from __future__ import annotations

import argparse
import errno
import hashlib
import json
import os
import posixpath
import re
import shlex
import shutil
import signal
import socket
import stat
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

PLUGIN_ID = "gladimdim.config-sync"
STATE_VERSION = 1
SESSION_FILE = ".sync-session"
MARKER_NAME = ".omarchy-config.json"
MARKER_FORMAT = "omarchy-config"
# A review row shows the whole diff of a config file in most cases; the bytes
# cap keeps a panel of ~20 changed files well under MAX_RESPONSE_BYTES.
MAX_DIFF_LINES = 400
MAX_DIFF_BYTES = 40_000
CLONE_TIMEOUT = 600
FETCH_TIMEOUT = 180
PUSH_TIMEOUT = 600
MAX_RESPONSE_BYTES = 5 * 1024 * 1024
# All review-row diffs (previews and both-sides choice diffs) in one snapshot.
# Rows past it are sent without them and load on demand (`row-diff`).
MAX_SNAPSHOT_PREVIEW_BYTES = 2 * 1024 * 1024
MAX_SUBPROCESS_BYTES = 2 * 1024 * 1024
MAX_INVENTORY_FILES = 20_000
MAX_TEXT_FILE_BYTES = 2 * 1024 * 1024
MAX_SYNC_FILE_BYTES = 50 * 1024 * 1024
MAX_URL_INPUT_BYTES = 64 * 1024
# GitHub documents a 10 GiB on-disk repository guideline (the .git folder).
# There is no 512 MiB GitHub Pro cap; that was only this plugin. Keep a ceiling
# so a hostile remote cannot fill the disk, but allow a full plugin tree.
MAX_REPO_DISK_BYTES = 10 * 1024 * 1024 * 1024
# Aggregate bytes one apply/publish may copy (backup + installed files).
MAX_SYNC_TOTAL_BYTES = 10 * 1024 * 1024 * 1024


def format_byte_limit(n: int) -> str:
    gib = 1024 * 1024 * 1024
    if n >= gib:
        whole = n // gib
        if n % gib == 0:
            return f"{whole} GiB"
        return f"{n / gib:.1f} GiB"
    return f"{max(0, n) // (1024 * 1024)} MiB"


BIND_RE = re.compile(
    r"""o\.(?:bind|rebind)\(\s*"([^"]+)"\s*,\s*(?:nil|"([^"]*)")""",
    re.MULTILINE,
)
UNBIND_RE = re.compile(r"""hl\.unbind\(\s*"([^"]+)"\s*\)""")
LUA_CHAIN_RE = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*)\b")
LUA_IDENT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
LUA_LOCAL_ASSIGN_RE = re.compile(r"^\s*local\s+([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.+)$")
LUA_LOCAL_FUNCTION_RE = re.compile(r"^\s*local\s+function\s+([A-Za-z_][A-Za-z0-9_]*)\b")
LUA_LOCAL_NAME_RE = re.compile(r"^\s*local\s+([A-Za-z_][A-Za-z0-9_]*)\b")
LOCAL_BIN_NAME_RE = re.compile(r"\.local/bin/([A-Za-z0-9][A-Za-z0-9._+-]*)")
HELPER_BASENAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._+-]*$")
# Roots that stay valid after a bind is copied into another machine's file.
SAFE_LUA_ROOTS = {"hl", "os", "true", "false", "nil", "and", "or", "not"}

SKIP_DIR_NAMES = {".git", "__pycache__", ".mypy_cache", ".pytest_cache", "node_modules"}
SKIP_FILE_NAMES = {".DS_Store"}
# Leftovers from a save, a copy, or an editor: never config. A name that only
# contains "bak" (`bakery.lua`) is not one. Dot names (`.x.swp`) are already
# skipped by iter_files, so `.swp` here covers the visible `x.swp` form.
SKIP_NAME_RE = re.compile(r"(?:\.bak(?:[.-].*)?|\.backup|\.orig|\.old|\.sw[op])$|~$")
PROTECTED_PLUGINS = {PLUGIN_ID}  # this plugin is excluded from sync so it does not self-report or overwrite itself
PLUGIN_VERSION = "1.6.2"

FILE_SUMMARIES = {
    "hypr/autostart.lua": "Autostart programs",
    "hypr/bindings.lua": "Keyboard shortcuts",
    "hypr/hyprexpo.lua": "Workspace overview",
    "hypr/hyprland.lua": "Workspaces and window rules",
    "hypr/hyprsunset.conf": "Night light",
    "hypr/input.lua": "Keyboard, mouse, and touchpad",
    "hypr/looknfeel.lua": "Gaps, borders, animations, opacity",
    "hypr/monitors.lua": "Display layout (machine-specific)",
    "hypr/xdph.conf": "Screen share / XDG portal",
    "omarchy/shell.json": "Bar layout, widgets, and idle lock",
    "omarchy/shell.toml": "Shell font and type scale",
    "omarchy/theme.name": "Selected Omarchy theme",
}

# Always machine-local unless the user opts in with Include machine-local files.
DEFAULT_MACHINE_LOCAL_PATHS = frozenset({"hypr/monitors.lua"})
MACHINE_LOCAL_PATHS = set(DEFAULT_MACHINE_LOCAL_PATHS)
# Hypr/terminal overlays only. Do not match plugin files named Local.qml / local.js.
LOCAL_OVERLAY_EXACT = frozenset({"local.conf", "local.lua", "local.toml"})
LOCAL_OVERLAY_SUFFIXES = frozenset({"lua", "conf", "toml", "config"})
THEME_REL = "omarchy/theme.name"
SHELL_REL = "omarchy/shell.json"
THEME_SKIP_SUFFIXES = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".bmp", ".tif", ".tiff", ".avif", ".heic",
    # Video wallpapers are often tens of MB. Keep them out of the repo like images.
    ".mp4", ".webm", ".mkv", ".mov", ".m4v", ".avi",
}
# Git-installed plugins travel as entries in this list, not as copied files.
PLUGIN_LIST_REL = "plugins.json"
PLUGIN_LIST_FORMAT = "omarchy-config-plugins"
PLUGIN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
PLUGIN_SOURCE_HOST_RE = re.compile(r"^[A-Za-z0-9.-]+$")
PLUGIN_SOURCE_PATH_RE = re.compile(r"^[A-Za-z0-9._~/%+-]+$")
PLUGIN_SOURCE_SCP_RE = re.compile(r"^([A-Za-z0-9._-]+)@([A-Za-z0-9.-]+):([A-Za-z0-9._~/%+-]+)$")
PLUGIN_COMMIT_RE = re.compile(r"^[0-9a-f]{40}([0-9a-f]{24})?$")
PLUGIN_TERMINAL_LAUNCHER = "omarchy-launch-floating-terminal-with-presentation"


class SyncError(Exception):
    def __init__(self, message: str, extra: dict[str, Any] | None = None):
        super().__init__(message)
        self.extra = extra or {}


@dataclass
class Context:
    home: Path
    state_dir: Path
    default_clone: Path
    plugin_root: Path | None = None
    # Omarchy's install tree. Its default bindings tell which keys are already
    # taken before hypr/bindings.lua runs.
    omarchy_root: Path | None = None

    @classmethod
    def from_env(cls) -> "Context":
        home = Path(os.environ.get("HOME") or Path.home()).expanduser()
        data = Path(os.environ.get("XDG_DATA_HOME") or (home / ".local/share"))
        state_dir = data / "omarchy-config-sync"
        plugin_root = home / ".config" / "omarchy" / "plugins" / PLUGIN_ID
        if not plugin_root.is_dir():
            plugin_root = None
        omarchy_root = Path(os.environ.get("OMARCHY_PATH") or "/usr/share/omarchy")
        if not omarchy_root.is_dir():
            omarchy_root = None
        return cls(
            home=home,
            state_dir=state_dir,
            default_clone=state_dir / "repo",
            plugin_root=plugin_root,
            omarchy_root=omarchy_root,
        )

    @property
    def state_path(self) -> Path:
        return self.state_dir / "state.json"

    @property
    def config_hypr(self) -> Path:
        return self.home / ".config" / "hypr"

    @property
    def config_omarchy(self) -> Path:
        return self.home / ".config" / "omarchy"

    @property
    def config_plugins(self) -> Path:
        return self.config_omarchy / "plugins"

    @property
    def local_bin(self) -> Path:
        return self.home / ".local" / "bin"

    @property
    def theme_name_path(self) -> Path:
        return self.home / ".local" / "state" / "omarchy" / "current" / "theme.name"

    @property
    def user_themes(self) -> Path:
        return self.config_omarchy / "themes"


def now_iso() -> str:
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat()


def ok(payload: dict[str, Any] | None = None) -> dict[str, Any]:
    out = {"ok": True}
    if payload:
        out.update(payload)
    return out


def fail(message: str, **extra: Any) -> dict[str, Any]:
    out = {"ok": False, "error": message}
    out.update(extra)
    return out


def ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def file_too_large(path: Path, max_bytes: int | None = None) -> bool:
    """True when a file exceeds the cap. Untrusted repo files feed the text
    parsers and previews; slurping them without a bound is a memory DoS."""
    if max_bytes is None:
        max_bytes = MAX_TEXT_FILE_BYTES
    try:
        return path.is_file() and path.stat().st_size > max_bytes
    except OSError:
        return False


def _open_bound(path: Path | str, max_bytes: int | None = None, within: Path | None = None) -> int | None:
    """Open a file with every trust property bound to the opened inode:
    O_NOFOLLOW refuses a symlink leaf at open time, S_ISREG and the size cap
    run via fstat on the descriptor, and (when `within` is given) the opened
    inode's canonical path is rechecked through /proc/self/fd. Nothing a
    concurrent writer swaps in between a stat and an open can redirect the
    read, inflate it past its cap, or escape containment. Returns None when
    the file is missing, a symlink, non-regular, oversized, or out of tree."""
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        fd = os.open(str(path), flags)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "not a regular file")
        if max_bytes is not None and st.st_size > max_bytes:
            raise OSError(errno.EFBIG, "exceeds size cap")
        if within is not None:
            proc_link = f"/proc/self/fd/{fd}"
            if not os.path.lexists(proc_link):
                # Containment was requested; without /proc we cannot prove it,
                # so refuse rather than silently skipping the check.
                raise OSError(errno.ENOSYS, "cannot verify containment without /proc")
            actual = Path(os.path.realpath(proc_link))
            if not actual.is_relative_to(within.resolve()):
                raise OSError(errno.EXDEV, "resolves outside the allowed root")
        return fd
    except OSError:
        os.close(fd)
        return None


def _read_fd_capped(fd: int, max_bytes: int) -> bytes | None:
    """Read at most max_bytes from fd; None when more data exists (covers a
    file that grows after the fstat size check)."""
    chunks: list[bytes] = []
    remaining = max_bytes + 1
    while remaining > 0:
        try:
            chunk = os.read(fd, min(65536, remaining))
        except OSError:
            return None
        if not chunk:
            break
        chunks.append(chunk)
        remaining -= len(chunk)
    if remaining <= 0:
        return None
    return b"".join(chunks)


def _write_all(fd: int, data: bytes | memoryview) -> int:
    """Write the whole buffer to fd. POSIX permits short writes even to regular
    files, so a single os.write() may leave bytes unwritten; loop until every
    byte is out and fail on zero progress rather than installing a truncated
    file. (os.write already retries EINTR itself.) Returns bytes written."""
    view = memoryview(data)
    total = 0
    while total < len(view):
        n = os.write(fd, view[total:])
        if n <= 0:
            raise OSError(errno.EIO, "short write: no progress")
        total += n
    return total


class ByteBudget:
    """Running aggregate byte limit shared across the copies of one operation."""

    def __init__(self, limit: int, what: str) -> None:
        self.limit = limit
        self.what = what
        self.used = 0

    def consume(self, n: int) -> None:
        self.used += n
        if self.used > self.limit:
            raise SyncError(
                f"{self.what} exceeded the {format_byte_limit(self.limit)} per-operation size limit; "
                "select fewer files at a time."
            )


def _tree_disk_usage(root: Path, cap: int | None = None) -> int:
    """Allocated bytes (st_blocks) under root without following symlinks —
    covers worktree files, loose objects, packs and their temp files alike.
    Stops early once `cap` is exceeded so a runaway tree is not fully walked."""
    total = 0
    stack = [str(root)]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    total += st.st_blocks * 512
                    if entry.is_dir(follow_symlinks=False):
                        stack.append(entry.path)
                    if cap is not None and total > cap:
                        return total
        except OSError:
            continue
    return total


def read_bytes_bound(path: Path, max_bytes: int | None = None, within: Path | None = None) -> bytes | None:
    cap = MAX_TEXT_FILE_BYTES if max_bytes is None else max_bytes
    fd = _open_bound(path, cap, within)
    if fd is None:
        return None
    try:
        return _read_fd_capped(fd, cap)
    finally:
        os.close(fd)


def read_text(path: Path, within: Path | None = None) -> str:
    data = read_bytes_bound(path, within=within)
    if data is None:
        return ""
    return data.decode("utf-8", errors="replace")


def _open_dir_bound(root: Path, rel_parent: Path, create: bool = True) -> int:
    """Open root/rel_parent as a directory descriptor whose canonical location
    is verified to sit inside root. The walk is descriptor-relative end to
    end: each component is opened with openat() from the previous descriptor
    and missing ones are created with mkdirat(), so not even directory
    creation traverses a symlinked parent by pathname. A component that is a
    symlink is followed, but the directory it lands on is containment-checked
    on the opened descriptor via /proc/self/fd at every hop — symlinks that
    stay inside root (dotfiles setups) pass, escapes are refused."""
    if any(part in ("..", "") for part in rel_parent.parts):
        raise SyncError(f"Refusing to write through unsafe path: {rel_parent}")
    root_resolved = root.resolve()
    flags = os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0)
    try:
        fd = os.open(str(root), flags)
    except OSError as exc:
        raise SyncError(f"Cannot open destination directory: {root}") from exc

    def verify(fd_: int) -> None:
        proc_link = f"/proc/self/fd/{fd_}"
        if not os.path.lexists(proc_link):
            raise SyncError("Cannot verify write containment without /proc; refusing to write.")
        actual = Path(os.path.realpath(proc_link))
        if not actual.is_relative_to(root_resolved):
            raise SyncError(f"Refusing to write into {root / rel_parent}: it resolves outside {root}")

    try:
        verify(fd)
        for part in rel_parent.parts:
            try:
                nxt = os.open(part, flags, dir_fd=fd)
            except OSError as exc:
                if exc.errno != errno.ENOENT or not create:
                    raise SyncError(f"Cannot open destination directory: {root / rel_parent}") from exc
                try:
                    os.mkdir(part, 0o755, dir_fd=fd)
                except FileExistsError:
                    pass
                except OSError as mk_exc:
                    raise SyncError(f"Cannot create destination directory: {root / rel_parent}") from mk_exc
                try:
                    nxt = os.open(part, flags, dir_fd=fd)
                except OSError as exc2:
                    raise SyncError(f"Cannot open destination directory: {root / rel_parent}") from exc2
            os.close(fd)
            fd = nxt
            verify(fd)
        return fd
    except Exception:
        os.close(fd)
        raise


def _replace_at(dir_fd: int, name: str, mode: int, write_body) -> None:
    """Create an exclusive temp file relative to an already-verified directory
    descriptor, let write_body(fd) fill it, then atomically rename it over
    `name` inside that same directory. rename never follows a symlink target,
    so a planted link named `name` is replaced, not traversed."""
    tmp_name = f".{name}.tmp-{os.getpid()}-{os.urandom(4).hex()}"
    open_flags = (
        os.O_WRONLY
        | os.O_CREAT
        | os.O_EXCL
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_CLOEXEC", 0)
    )
    tmp_fd = os.open(tmp_name, open_flags, 0o600, dir_fd=dir_fd)
    try:
        os.fchmod(tmp_fd, mode)
        write_body(tmp_fd)
        os.fsync(tmp_fd)
    except Exception:
        os.close(tmp_fd)
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise
    os.close(tmp_fd)
    try:
        os.replace(tmp_name, name, src_dir_fd=dir_fd, dst_dir_fd=dir_fd)
    except Exception:
        try:
            os.unlink(tmp_name, dir_fd=dir_fd)
        except OSError:
            pass
        raise


def _write_within(root: Path, dst: Path, mode: int, write_body) -> None:
    """Write dst atomically with its parent directory bound to root: the
    directory is opened and containment-verified first, and both the temp
    file and the final rename are dir_fd-relative to that descriptor."""
    try:
        rel = dst.relative_to(root)
    except ValueError as exc:
        raise SyncError(f"Refusing to write {dst}: outside {root}") from exc
    dir_fd = _open_dir_bound(root, rel.parent)
    try:
        _replace_at(dir_fd, rel.name, mode, write_body)
    finally:
        os.close(dir_fd)


def atomic_write_text(path: Path, content: str, mode: int = 0o600, within: Path | None = None) -> None:
    data = content.encode("utf-8")
    if within is not None:
        def body(fd: int) -> None:
            _write_all(fd, data)
        _write_within(within, path, mode, body)
        return
    ensure_parent(path)
    with tempfile.NamedTemporaryFile(
        dir=path.parent,
        prefix=f".{path.name}.tmp-",
        delete=False,
    ) as tmp:
        tmp_path = Path(tmp.name)
        try:
            os.chmod(tmp.fileno(), mode)
            tmp.write(data)
            tmp.flush()
            os.fsync(tmp.fileno())
        except Exception:
            tmp.close()
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            raise
    os.replace(tmp_path, path)


def write_json(path: Path, data: Any, within: Path | None = None) -> None:
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    atomic_write_text(path, content, mode=0o600, within=within)


def load_json(path: Path, default: Any = None, within: Path | None = None) -> Any:
    if not path.is_file() or path.is_symlink() or os.path.islink(path):
        return default
    data = read_bytes_bound(path, within=within)
    if data is None:
        return default
    try:
        return json.loads(data.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return default


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_file(path: Path, within: Path | None = None) -> str | None:
    fd = _open_bound(path, MAX_SYNC_FILE_BYTES, within)
    if fd is None:
        return None
    h = hashlib.sha256()
    total = 0
    try:
        while True:
            chunk = os.read(fd, 1024 * 256)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_SYNC_FILE_BYTES:
                return None
            h.update(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    return h.hexdigest()


def canonical_shell_bytes(path: Path, within: Path | None = None) -> bytes | None:
    """Hash shell.json without this plugin's bar entry.

    Apply restores the tray widget after copying, so a naive hash would
    always look dirty. Stripping our own id keeps real bar edits visible.
    """
    if not path.is_file() or file_too_large(path):
        return None
    data = load_json(path, default=None, within=within)
    if not isinstance(data, dict):
        return read_bytes_bound(path, within=within)
    return canonical_shell_json(data)


def canonical_shell_data(data: dict[str, Any]) -> dict[str, Any]:
    """shell.json without this plugin's own bar entry (edits data in place)."""
    bar = data.get("bar")
    if isinstance(bar, dict):
        layout = bar.get("layout")
        if isinstance(layout, dict):
            for section, entries in list(layout.items()):
                if not isinstance(entries, list):
                    continue
                layout[section] = [
                    entry
                    for entry in entries
                    if (entry.get("id") if isinstance(entry, dict) else entry) != PLUGIN_ID
                ]
    return data


def canonical_shell_json(data: dict[str, Any]) -> bytes:
    return json.dumps(canonical_shell_data(data), sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def file_hash(path: Path, rel: str, within: Path | None = None) -> str | None:
    if rel == SHELL_REL:
        data = canonical_shell_bytes(path, within=within)
        return sha256_bytes(data) if data is not None else None
    return sha256_file(path, within=within)


def file_hash_bytes(rel: str, data: bytes) -> str:
    """file_hash() for content that is not on disk, such as a blob from git."""
    if rel == SHELL_REL:
        try:
            parsed = json.loads(data.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            return sha256_bytes(canonical_shell_json(parsed))
    return sha256_bytes(data)


def is_local_overlay_name(name: str) -> bool:
    """True for per-machine Hyprland/terminal overlays next to a shared config.

    Matches `local.conf`, `input.local.lua`, and `ghostty.local`.
    Does not match plugin files such as `Local.qml` or `local.js`.
    """
    base = Path(name).name.lower()
    if not base or base in {".", ".."}:
        return False
    if base in LOCAL_OVERLAY_EXACT:
        return True
    parts = base.split(".")
    if len(parts) >= 2 and parts[-1] == "local":
        return True
    return len(parts) >= 3 and parts[-2] == "local" and parts[-1] in LOCAL_OVERLAY_SUFFIXES


def is_local_overlay_rel(rel: str) -> bool:
    if not (rel.startswith("hypr/") or rel.startswith("terminals/")):
        return False
    return is_local_overlay_name(Path(rel).name)


def is_skipped_file(name: str) -> bool:
    return name in SKIP_FILE_NAMES or bool(SKIP_NAME_RE.search(name))


def machine_local_paths(repo: Path | None = None) -> set[str]:
    paths = set(DEFAULT_MACHINE_LOCAL_PATHS)
    if repo is None:
        return paths
    marker = load_json(repo / MARKER_NAME, default={}, within=repo)
    extra = marker.get("machine_local") if isinstance(marker, dict) else None
    if not isinstance(extra, list):
        return paths
    for item in extra:
        if isinstance(item, str) and validate_safe_rel_path(item):
            paths.add(item)
    return paths


def plugin_versions_tracked(repo: Path | None) -> bool:
    """False when `.omarchy-config.json` sets `plugin_list.track_versions` to false.

    Each machine then updates its git plugins on its own: plugins.json records
    only which plugins are installed, and version or commit drift between
    machines is not a change in either direction (#36).
    """
    if repo is None:
        return True
    marker = load_json(repo / MARKER_NAME, default={}, within=repo)
    section = marker.get("plugin_list") if isinstance(marker, dict) else None
    return not (isinstance(section, dict) and section.get("track_versions") is False)


def validate_safe_rel_path(rel: str) -> bool:
    if not rel or not isinstance(rel, str):
        return False
    rel = rel.strip()
    if not rel or rel.startswith("/") or rel.startswith("\\") or rel.startswith("-"):
        return False
    parts = Path(rel).parts
    if ".." in parts or "." in parts or "~" in parts:
        return False
    return not any(":" in p or "\0" in p or "\n" in p for p in parts)


def read_source_argument(args: argparse.Namespace) -> str:
    """Collect the repo URL/path for connect and set-url.

    With --stdin, read a *line* rather than a sized read(): the panel writes
    "<url>\\n" and keeps the pipe open, so read() would block for an EOF that
    never arrives and the helper would sit in anon_pipe_read forever. Falling
    back to argv keeps the CLI (`connect <url>`, `--url <url>`) working, and
    never blocks a second time on a pipe nobody is going to close.
    """
    if getattr(args, "stdin", False):
        source_raw = sys.stdin.readline(MAX_URL_INPUT_BYTES).strip()
        if source_raw:
            return source_raw
    return " ".join(getattr(args, "args", None) or []).strip() or (getattr(args, "url", None) or "")


def normalize_source(raw: str) -> tuple[str, str]:
    src = (raw or "").strip()
    if not src or src.startswith("-") or "\0" in src or "\n" in src:
        raise SyncError("Paste a git URL or a local path to your Omarchy config repo.")
    if src.startswith("git@") or src.startswith("ssh://") or src.startswith("file://"):
        return "url", src
    if src.startswith("http://") or src.startswith("https://"):
        return "url", src
    if src.startswith("github.com/") or src.startswith("gitlab.com/") or src.startswith("codeberg.org/"):
        return "url", "https://" + src
    if re.fullmatch(r"[\w.-]+/[\w.-]+", src) and not src.startswith("-"):
        return "url", f"https://github.com/{src}.git"
    path = Path(os.path.expanduser(src)).resolve()
    if path.exists() and not str(path).startswith("-"):
        return "path", str(path)
    raise SyncError(
        f"Not a local path, and not a git URL: {sanitize_url(src)}. "
        "Use https://github.com/you/omarchy-config.git or ~/Github/omarchy-config."
    )


def git_env() -> dict[str, str]:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    env["GIT_ASKPASS"] = env.get("GIT_ASKPASS") or "true"
    env.setdefault("GIT_SSH_COMMAND", "ssh -oBatchMode=yes")
    return env


def _drain_capped(pipe: Any, sink: list[bytes], max_bytes: int, overflow: threading.Event) -> None:
    """Read a child pipe to EOF, keeping at most max_bytes and flagging overflow.

    Draining continues past the cap (discarding) so the child never blocks on a
    full pipe; the overflow flag lets the parent kill the process group instead."""
    kept = 0
    total = 0
    try:
        while True:
            chunk = pipe.read(65536)
            if not chunk:
                return
            total += len(chunk)
            if kept < max_bytes:
                take = chunk[: max_bytes - kept]
                sink.append(take)
                kept += len(take)
            if total > max_bytes:
                overflow.set()
    except (OSError, ValueError):
        pass


def run_bounded(
    cmd: list[str],
    *,
    input: str | None = None,
    env: dict[str, str] | None = None,
    cwd: str | None = None,
    timeout: float = 30,
    max_bytes: int = MAX_SUBPROCESS_BYTES,
    disk_root: Path | None = None,
    max_disk_bytes: int | None = None,
) -> subprocess.CompletedProcess[str]:
    """subprocess.run(capture_output=True) with the byte cap enforced WHILE the
    child (git on an untrusted remote, hyprctl, omarchy-shell) is running, not
    after it exits: output streams through capped drain threads, nothing is
    spooled to disk, and a child that exceeds its output budget has its whole
    process group killed immediately instead of running until the timeout.

    With disk_root/max_disk_bytes, the tree's allocated size is also sampled
    while the child runs (packs, loose objects, worktree files and anything a
    helper descendant writes there) and the process group is killed the moment
    it exceeds the budget; a final check after exit makes the bound hard even
    for a child that finished between two samples."""
    proc = subprocess.Popen(
        cmd,
        stdin=subprocess.PIPE if input is not None else subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        cwd=cwd,
        start_new_session=True,
    )

    def kill_group() -> None:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            proc.kill()

    overflow = threading.Event()
    out_chunks: list[bytes] = []
    err_chunks: list[bytes] = []
    readers = [
        threading.Thread(target=_drain_capped, args=(proc.stdout, out_chunks, max_bytes, overflow), daemon=True),
        threading.Thread(target=_drain_capped, args=(proc.stderr, err_chunks, max_bytes, overflow), daemon=True),
    ]
    for t in readers:
        t.start()
    if input is not None and proc.stdin is not None:
        try:
            proc.stdin.write(input.encode("utf-8"))
            proc.stdin.close()
        except (BrokenPipeError, OSError):
            pass

    disk_overflow = threading.Event()
    watcher_done = threading.Event()
    watcher: threading.Thread | None = None
    if disk_root is not None and max_disk_bytes is not None:
        def watch_disk() -> None:
            while not watcher_done.is_set():
                if _tree_disk_usage(disk_root, max_disk_bytes) > max_disk_bytes:
                    disk_overflow.set()
                    return
                watcher_done.wait(0.25)

        watcher = threading.Thread(target=watch_disk, daemon=True)
        watcher.start()

    def close_pipes() -> None:
        for pipe in (proc.stdout, proc.stderr, proc.stdin):
            try:
                if pipe is not None:
                    pipe.close()
            except OSError:
                pass

    deadline = time.monotonic() + timeout
    truncated = False
    disk_exceeded = False
    try:
        while True:
            try:
                proc.wait(timeout=0.05)
                break
            except subprocess.TimeoutExpired:
                pass
            if overflow.is_set() or disk_overflow.is_set():
                truncated = overflow.is_set()
                disk_exceeded = disk_overflow.is_set()
                kill_group()
                proc.wait()
                break
            if time.monotonic() >= deadline:
                kill_group()
                proc.wait()
                for t in readers:
                    t.join(timeout=2)
                close_pipes()
                raise subprocess.TimeoutExpired(cmd, timeout)
    finally:
        watcher_done.set()
        if watcher is not None:
            watcher.join(timeout=5)
    for t in readers:
        t.join(timeout=5)
    close_pipes()
    returncode = proc.returncode
    if disk_root is not None and max_disk_bytes is not None and not disk_exceeded:
        if _tree_disk_usage(disk_root, max_disk_bytes) > max_disk_bytes:
            disk_exceeded = True
    out = b"".join(out_chunks).decode("utf-8", errors="replace")
    err = b"".join(err_chunks).decode("utf-8", errors="replace")
    if truncated:
        err = (err + "\n[output truncated: process exceeded its output limit and was stopped]").strip()
    if disk_exceeded:
        err = (err + f"\n[repository exceeded its {format_byte_limit(max_disk_bytes or 0)} on-disk budget and was stopped]").strip()
        if returncode == 0:
            returncode = 1
    return subprocess.CompletedProcess(cmd, returncode, out, err)


def run_git(
    repo: Path | None,
    args: list[str],
    timeout: int = 30,
    check: bool = False,
    cwd: Path | None = None,
    disk_root: Path | None = None,
    input: str | None = None,
) -> subprocess.CompletedProcess[str]:
    """disk_root enables the on-disk budget for operations that can grow the
    clone from untrusted data (clone, fetch, pull, merge, checkout).

    core.hooksPath is cleared on the invocation so a host-wide hook (a
    pre-push that rejects unknown remotes, a commit-msg linter, …) cannot
    intercept clone/fetch/commit/push of the linked config repo. Credential
    helpers and the rest of git config still come from the environment.
    """
    cmd = ["git"]
    if repo is not None:
        cmd += ["-C", str(repo)]
    cmd += ["-c", "core.hooksPath="]
    cmd += args
    try:
        result = run_bounded(
            cmd,
            input=input,
            timeout=timeout,
            env=git_env(),
            cwd=str(cwd) if cwd else None,
            disk_root=disk_root,
            max_disk_bytes=MAX_REPO_DISK_BYTES if disk_root is not None else None,
        )
    except subprocess.TimeoutExpired as exc:
        raise SyncError(f"git {' '.join(args)} timed out after {timeout}s") from exc
    if check and result.returncode != 0:
        raise SyncError(git_error_message(args, result))
    return result


_URL_CREDENTIALS_RE = re.compile(r"^(https?://)([^/@]+)@(.+)$")
_CRLF_NUL_RE = re.compile(r"[\r\n\x00]")


def _write_credential_store(path: Path, protocol: str, host: str, username: str, secret: str) -> None:
    """Write the git-credential-store file ourselves through a verified
    descriptor: the secret never enters a subprocess, O_NOFOLLOW blocks a
    raced-in symlink, O_NONBLOCK keeps a raced-in FIFO from blocking the open,
    and the S_ISREG check runs on the opened descriptor itself (fstat), so no
    pathname race between a stat and the open can redirect the write."""
    flags = os.O_CREAT | os.O_RDWR | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags, 0o600)
    except OSError as exc:
        raise SyncError("Refusing to write git credentials: unsafe credential store path.") from exc
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise SyncError("Refusing to write git credentials: credential store is not a regular file.")
        os.fchmod(fd, 0o600)
        line = (
            f"{protocol}://{urllib.parse.quote(username, safe='')}:"
            f"{urllib.parse.quote(secret, safe='')}@{host}\n"
        )
        os.ftruncate(fd, 0)
        _write_all(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)


def prepare_git_credentials(ctx: Context, url: str) -> tuple[str, Path | None]:
    """Strip HTTP(S) credentials embedded in a git URL before it ever becomes a
    git child-process argument. The credential is stashed in a 0600 git
    credential-store file instead, so git authenticates via credential.helper
    rather than argv, .git/config, or our own state/UI carrying the secret."""
    match = _URL_CREDENTIALS_RE.match(url)
    if not match:
        return url, None
    scheme, userinfo, rest = match.groups()
    username, _, secret = userinfo.partition(":")
    username = urllib.parse.unquote(username)
    secret = urllib.parse.unquote(secret) if secret else "x-oauth-basic"
    host = rest.split("/", 1)[0]
    protocol = scheme.split("://", 1)[0]
    # Percent-decoding can smuggle CR/LF into the line-based store format and
    # git's credential protocol; reject it rather than let it inject fields.
    if any(_CRLF_NUL_RE.search(v) for v in (username, secret, host)):
        raise SyncError("Git URL contains invalid characters in its credentials.")
    clean_url = f"{scheme}{rest}"
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    cred_file = ctx.state_dir / ".git-credentials"
    _write_credential_store(cred_file, protocol, host, username, secret)
    return clean_url, cred_file


def _cred_helper_value(cred_file: Path) -> str:
    """credential.helper value with the store path single-quoted for the shell
    git uses to split helper commands, so a space or metacharacter in
    HOME/XDG_DATA_HOME cannot break or extend the helper command line."""
    p = str(cred_file)
    if _CRLF_NUL_RE.search(p):
        raise SyncError("Unsafe characters in the credential store path.")
    return "store --file=" + "'" + p.replace("'", "'\\''") + "'"


def git_cred_config_args(cred_file: Path | None) -> list[str]:
    if not cred_file:
        return []
    return ["-c", f"credential.helper={_cred_helper_value(cred_file)}"]


def persist_git_credential_helper(repo: Path, cred_file: Path | None) -> None:
    if not cred_file:
        return
    run_git(repo, ["config", "credential.helper", _cred_helper_value(cred_file)], check=False)


def sanitize_url(text: str) -> str:
    """Mask tokens or passwords embedded in git URLs (e.g. https://token@github.com)."""
    return re.sub(r"://([^/@:]+):([^/@]+)@", "://***:***@", re.sub(r"://([^/@:]+)@", "://***@", text))


def git_error_message(args: list[str], result: subprocess.CompletedProcess[str]) -> str:
    err = (result.stderr or result.stdout or "").strip()
    err = re.sub(r"\s+", " ", err)
    err = sanitize_url(err)
    if "Permission denied" in err or "Could not read from remote" in err:
        return "Git could not authenticate with the remote. Set up SSH keys or a credential helper, then try again."
    if "Repository not found" in err or "not found" in err.lower():
        return "Remote repository was not found. Check the URL and that this machine can access it."
    if "Authentication failed" in err or "could not read Username" in err:
        return "Git asked for a username/password and we refused so the panel would not hang. Use SSH or a stored credential."
    if not err:
        err = f"git {' '.join(args)} failed with exit {result.returncode}"
    if len(err) > 400:
        err = err[:397] + "..."
    return err


def git_out(repo: Path, *args: str, timeout: int = 20) -> str:
    result = run_git(repo, list(args), timeout=timeout)
    if result.returncode != 0:
        return ""
    return (result.stdout or "").strip()


def load_state(ctx: Context) -> dict[str, Any]:
    bind_install_session(ctx)
    data = load_json(ctx.state_path, default={}, within=ctx.state_dir)
    if not isinstance(data, dict):
        return {}
    return data


def save_state(ctx: Context, state: dict[str, Any]) -> None:
    state["version"] = STATE_VERSION
    session = read_or_create_session(ctx.plugin_root) if ctx.plugin_root is not None else None
    if session:
        state["plugin_instance"] = session
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    write_json(ctx.state_path, state, within=ctx.state_dir)


def read_or_create_session(plugin_root: Path | None) -> str | None:
    if plugin_root is None:
        return None
    path = plugin_root / SESSION_FILE
    value = read_text(path, within=plugin_root).strip()
    if value:
        return value
    value = uuid.uuid4().hex
    try:
        atomic_write_text(path, value + "\n", mode=0o600, within=plugin_root)
    except (OSError, SyncError):
        return None
    return value


def _remove_managed_clone(ctx: Context, clone: Path) -> bool:
    """Delete a plugin-managed clone (incomplete, over budget, or being
    forgotten) only if it sits inside state_dir, relative to a verified
    state_dir descriptor: the containment-checked path cannot be swapped for
    a symlink between the check and the rmtree, the rmtree descends
    dir_fd-relative, and a symlink at the top is refused. Never touches a
    user's own checkout."""
    if not clone.is_dir():
        return False
    try:
        rel = clone.resolve().relative_to(ctx.state_dir.resolve())
    except (ValueError, OSError):
        return False
    if not rel.parts:
        return False
    try:
        state_fd = _open_dir_bound(ctx.state_dir, Path(), create=False)
    except SyncError:
        return False
    try:
        shutil.rmtree(str(rel), ignore_errors=True, dir_fd=state_fd)
    finally:
        os.close(state_fd)
    return not clone.is_dir()


def purge_saved_settings(ctx: Context) -> bool:
    """Forget linked-repo settings. Never deletes a user clone outside state_dir."""
    deleted_clone = False
    state: dict[str, Any] = {}
    if ctx.state_path.is_file():
        loaded = load_json(ctx.state_path, default={}, within=ctx.state_dir)
        if isinstance(loaded, dict):
            state = loaded
    clone = Path(state.get("clone_path") or "")
    using_existing = bool(state.get("using_existing_clone"))
    if not using_existing:
        deleted_clone = _remove_managed_clone(ctx, clone)
    if ctx.state_dir.is_dir():
        # rmtree refuses a symlinked root itself, and state_dir is a fixed
        # plugin-owned path, so a plain pathname delete is safe here.
        shutil.rmtree(ctx.state_dir, ignore_errors=True)
    return deleted_clone


def bind_install_session(ctx: Context) -> None:
    """Drop leftover XDG settings when this plugin folder is a new install.

    Omarchy's plugin remove only deletes ~/.config/omarchy/plugins/<id>/.
    Linked-repo state lives in XDG, so a reinstall would otherwise reconnect
    automatically. A session file in the plugin folder dies with the plugin;
    a new folder gets a new id and leftover settings are purged.
    """
    if ctx.plugin_root is None or not ctx.plugin_root.is_dir():
        return
    if not ctx.state_path.is_file():
        return
    session = read_or_create_session(ctx.plugin_root)
    if not session:
        return
    data = load_json(ctx.state_path, default={}, within=ctx.state_dir)
    if not isinstance(data, dict) or not data:
        return
    stored = str(data.get("plugin_instance") or "")
    if stored == session:
        return
    if stored:
        purge_saved_settings(ctx)
        return
    data["plugin_instance"] = session
    try:
        write_json(ctx.state_path, data, within=ctx.state_dir)
    except (OSError, SyncError):
        return


def configured_repo(ctx: Context, state: dict[str, Any] | None = None) -> Path:
    state = state if state is not None else load_state(ctx)
    raw = state.get("clone_path") or ""
    if not raw:
        raise SyncError("No config repo is linked yet. Paste a git URL to get started.")
    path = Path(raw)
    if not path.is_dir():
        raise SyncError(f"Linked repo is missing on disk: {path}")
    return path


def validate_repo(path: Path) -> dict[str, Any]:
    reasons: list[str] = []
    score = 0
    if not path.is_dir():
        return {"valid": False, "score": 0, "reasons": [], "error": f"Not a directory: {path}"}

    marker = path / MARKER_NAME
    if marker.is_file():
        marker_data = load_json(marker, default={}, within=path)
        if isinstance(marker_data, dict) and marker_data.get("format") == MARKER_FORMAT:
            score += 5
            reasons.append("Omarchy config marker")
        else:
            score += 1
            reasons.append("config marker file")

    hypr = path / "hypr"
    hypr_files = []
    if hypr.is_dir():
        hypr_files = [p.name for p in hypr.iterdir() if p.is_file() and p.suffix in {".lua", ".conf"}]
        if hypr_files:
            score += 2
            reasons.append(f"{len(hypr_files)} Hyprland config files")

    shell = path / "omarchy" / "shell.json"
    if shell.is_file():
        score += 2
        reasons.append("Omarchy shell.json")

    plugins_dir = path / "plugins"
    plugin_ids = []
    if plugins_dir.is_dir():
        for child in sorted(plugins_dir.iterdir()):
            if child.is_dir() and (child / "manifest.json").is_file():
                plugin_ids.append(child.name)
    # Git plugins live only in plugins.json once their copies are dropped.
    plugin_ids += [pid for pid in repo_plugin_list(path) if pid not in plugin_ids]
    if plugin_ids:
        score += 2
        reasons.append(f"{len(plugin_ids)} shell plugins")

    if (path / "apply.sh").is_file() or (path / "sync.sh").is_file():
        score += 1
        reasons.append("apply/sync scripts")

    if (path / "terminals").is_dir() and any((path / "terminals").iterdir()):
        score += 1
        reasons.append("terminal configs")

    has_core = bool(hypr_files) and (shell.is_file() or bool(plugin_ids) or (path / "apply.sh").is_file())
    valid = score >= 3 and (has_core or any(r == "Omarchy config marker" for r in reasons))
    if not hypr_files and not shell.is_file() and not plugin_ids:
        valid = any(r == "Omarchy config marker" for r in reasons) and score >= 5

    return {
        "valid": valid,
        "score": score,
        "reasons": reasons,
        "hypr_files": hypr_files,
        "plugin_ids": plugin_ids,
        "has_shell": shell.is_file(),
        "empty": False,
    }


STARTER_FILE_NAMES = {
    "readme",
    "readme.md",
    "readme.txt",
    "license",
    "license.md",
    "licence",
    "licence.md",
    "copying",
    "copying.md",
    ".gitignore",
    ".gitattributes",
    ".editorconfig",
    "code_of_conduct.md",
    "security.md",
    "contributing.md",
    "authors",
    "changelog.md",
}

STARTER_TOP_DIRS = {".github", ".git", "docs"}
PROJECT_MARKERS = {
    "hypr",
    "omarchy",
    "plugins",
    "apply.sh",
    "sync.sh",
    "src",
    "lib",
    "app",
    "package.json",
    "cargo.toml",
    "pyproject.toml",
    "go.mod",
    "makefile",
    "cmakelists.txt",
}


def is_seedable_empty(path: Path) -> bool:
    """True for a brand-new GitHub repo: empty, or only README/LICENSE/.gitignore."""
    if not path.is_dir():
        return False
    if validate_repo(path).get("valid"):
        return False
    for child in path.iterdir():
        name = child.name
        if name in {".git", ".github"}:
            continue
        if name.lower() in PROJECT_MARKERS:
            return False
        if child.is_dir() and name.lower() not in STARTER_TOP_DIRS:
            return False
        if child.is_file() and name.lower() not in STARTER_FILE_NAMES:
            return False
    for file_path in iter_files(path):
        rel = rel_posix(file_path, path).lower()
        if rel.startswith(".github/"):
            continue
        if Path(rel).name.lower() in STARTER_FILE_NAMES:
            continue
        return False
    return True


def write_marker(repo: Path) -> None:
    marker_path = repo / MARKER_NAME
    existing = load_json(marker_path, default={}, within=repo)
    data = existing if isinstance(existing, dict) else {}
    data.update({"format": MARKER_FORMAT, "version": 1, "synced_by": PLUGIN_ID})
    write_json(marker_path, data, within=repo)


def summary_for(rel: str) -> str:
    if rel in FILE_SUMMARIES:
        return FILE_SUMMARIES[rel]
    if rel.startswith("plugins/"):
        name = rel.split("/")[1] if "/" in rel else rel
        return f"Plugin {name}"
    if rel == THEME_REL:
        return "Selected Omarchy theme"
    if rel.startswith("omarchy/themes/"):
        parts = rel.split("/")
        slug = parts[2] if len(parts) > 2 else ""
        return f"Custom theme files ({theme_display_name(slug)})" if slug else "Custom theme files"
    if rel.startswith("omarchy/hooks/"):
        return "Automation hook"
    if rel.startswith("omarchy/agents/"):
        return "Agent helper"
    if rel.startswith("omarchy/branding/"):
        return "Branding text"
    if rel.startswith("omarchy/extensions/"):
        return "Menu extension"
    if rel.startswith("terminals/"):
        return "Terminal config"
    if rel.startswith("bin/"):
        return "Helper script"
    if rel.startswith("hypr/"):
        return "Hyprland config"
    if rel.startswith("omarchy/"):
        return "Omarchy setting"
    return rel


def is_machine_local(rel: str, local_paths: set[str] | None = None) -> bool:
    paths = DEFAULT_MACHINE_LOCAL_PATHS if local_paths is None else local_paths
    return rel in paths


def is_bundled_path(rel: str) -> bool:
    """True for plugin/hook/agent/helper trees that carry executable code or
    agent instructions and must never be auto-selected for Apply."""
    return (
        rel.startswith("plugins/")
        or rel.startswith("omarchy/hooks/")
        or rel.startswith("omarchy/agents/")
        or rel.startswith("omarchy/branding/")
        or rel.startswith("omarchy/extensions/")
        or rel.startswith("bin/")
    )


def is_executable_payload(rel: str) -> bool:
    """Files that would land as (or be treated as) runnable code."""
    return rel.endswith((".sh", ".py", ".hook"))


def _source_looks_runnable(fd: int, mode: int) -> bool:
    """True when the opened source inode is a script or binary meant to run.

    Git may have stored the file as 100644 after an earlier publish stripped
    the execute bit, so a shebang or ELF header is enough even without IXUSR.
    """
    if mode & stat.S_IXUSR:
        return True
    try:
        head = os.pread(fd, 4, 0)
    except OSError:
        return False
    return head.startswith(b"#!") or head == b"\x7fELF"


def copy_destination_mode(rel: str, src_mode: int, src_fd: int) -> int:
    """Mode for the destination inode of a synced file.

    `bin/` and `omarchy/hooks/` are explicit helper trees and always land
    executable. Plugin trees include helpers such as `radio-fetch` and
    `scripts/audio-*`; those keep (or regain) the execute bit when the
    source is executable, a shebang script, or an ELF binary. A script
    smuggled anywhere else, including themes, stays 0600.
    """
    helper_tree = rel.startswith("bin/") or rel.startswith("omarchy/hooks/")
    plugin_tree = rel.startswith("plugins/")
    if helper_tree or (plugin_tree and _source_looks_runnable(src_fd, src_mode)):
        return 0o755
    return 0o600


def is_hidden_item(kind: str, item_id: str, hidden_keys: set[str]) -> bool:
    if not hidden_keys:
        return False
    if f"{kind}:{item_id}" in hidden_keys or item_id in hidden_keys:
        return True
    if kind == "f":
        parts = item_id.split("/")
        if item_id.startswith("plugins/") and len(parts) >= 2:
            pid = parts[1]
            if f"g:plugin:{pid}" in hidden_keys or f"p:{pid}" in hidden_keys or f"plugin:{pid}" in hidden_keys:
                return True
        elif item_id.startswith("omarchy/hooks/") and len(parts) >= 3:
            event = parts[2].replace(".d", "")
            if f"g:hooks:{event}" in hidden_keys or f"hooks:{event}" in hidden_keys:
                return True
        elif item_id.startswith("omarchy/agents/"):
            if "g:agents" in hidden_keys or "agents" in hidden_keys:
                return True
        elif item_id.startswith("omarchy/branding/"):
            if "g:branding" in hidden_keys or "branding" in hidden_keys:
                return True
        elif item_id.startswith("omarchy/extensions/"):
            if "g:extensions" in hidden_keys or "extensions" in hidden_keys:
                return True
        elif item_id.startswith("bin/"):
            if "g:bin" in hidden_keys or "bin" in hidden_keys:
                return True
        elif item_id == THEME_REL or item_id.startswith("omarchy/themes/"):
            if "t:selected" in hidden_keys or "t:theme" in hidden_keys or "theme" in hidden_keys:
                return True
    elif kind == "g":
        if item_id.startswith("plugin:"):
            pid = item_id[7:]
            if f"p:{pid}" in hidden_keys:
                return True
    elif kind == "p":
        if f"g:plugin:{item_id}" in hidden_keys or f"plugin:{item_id}" in hidden_keys:
            return True
    return False


def iter_files(root: Path) -> list[Path]:
    if root.is_symlink() or os.path.islink(root):
        # os.walk(top) descends into a symlinked top directory even with
        # followlinks=False; refuse it so a repo cannot alias a config dir
        # to somewhere else (e.g. omarchy/hooks -> ~/.ssh).
        return []
    if not root.exists():
        return []
    if root.is_file():
        return [root]
    out: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d
            for d in dirnames
            if d not in SKIP_DIR_NAMES
            and not d.startswith(".")
            and not os.path.islink(os.path.join(dirpath, d))
        ]
        for name in filenames:
            if name.startswith(".") and name not in {MARKER_NAME}:
                continue
            if is_skipped_file(name):
                continue
            fpath = Path(dirpath) / name
            if fpath.is_symlink() or os.path.islink(fpath):
                continue
            out.append(fpath)
    return out


def rel_posix(path: Path, root: Path) -> str:
    return path.relative_to(root).as_posix()


def read_theme_slug(path: Path, within: Path | None = None) -> str:
    if not path.is_file():
        return ""
    for line in read_text(path, within=within).splitlines():
        slug = line.strip().lower().replace(" ", "-")
        if slug and not slug.startswith("#"):
            return slug
    return ""


def theme_display_name(slug: str) -> str:
    if not slug:
        return ""
    return " ".join(part[:1].upper() + part[1:] for part in slug.replace("_", "-").split("-") if part)


def is_theme_asset(path: Path) -> bool:
    return path.suffix.lower() in THEME_SKIP_SUFFIXES


def iter_theme_files(root: Path) -> list[Path]:
    out = []
    for path in iter_files(root):
        if is_theme_asset(path):
            continue
        out.append(path)
    return out


def terminal_map(ctx: Context) -> dict[str, Path]:
    return {
        "terminals/alacritty.toml": ctx.home / ".config" / "alacritty" / "alacritty.toml",
        "terminals/ghostty.config": ctx.home / ".config" / "ghostty" / "config",
        "terminals/kitty.conf": ctx.home / ".config" / "kitty" / "kitty.conf",
        "terminals/foot.ini": ctx.home / ".config" / "foot" / "foot.ini",
    }


PLUGIN_HELPER_SCAN_SUFFIXES = {
    ".qml",
    ".js",
    ".ts",
    ".lua",
    ".sh",
    ".py",
    ".json",
    ".toml",
    ".md",
    ".conf",
}


def helper_scan_paths(ctx: Context, repo: Path) -> list[tuple[Path, Path]]:
    """Hypr bindings/autostart, hooks, and plugin files that may name ~/.local/bin helpers."""
    out: list[tuple[Path, Path]] = []
    for root, within in ((ctx.config_hypr, ctx.home), (repo / "hypr", repo)):
        if not root.is_dir():
            continue
        for name in ("bindings.lua", "autostart.lua", "hyprland.lua"):
            path = root / name
            if path.is_file() and not path.is_symlink():
                out.append((path, within))
    for root, within in (
        (ctx.config_omarchy / "hooks", ctx.home),
        (repo / "omarchy" / "hooks", repo),
    ):
        for path in iter_files(root):
            out.append((path, within))
    for root, within in (
        (ctx.config_plugins, ctx.home),
        (repo / "plugins", repo),
    ):
        if not root.is_dir():
            continue
        for path in iter_files(root):
            suffix = path.suffix.lower()
            if suffix and suffix not in PLUGIN_HELPER_SCAN_SUFFIXES:
                continue
            out.append((path, within))
    return out


def helper_names_from_text(text: str) -> set[str]:
    names = set(LOCAL_BIN_NAME_RE.findall(text))
    if "o.bind(" not in text and "o.rebind(" not in text:
        return names
    for entry in extract_bind_statements(text):
        for raw in (entry.get("raw"), entry.get("sync_raw")):
            if not raw:
                continue
            names.update(LOCAL_BIN_NAME_RE.findall(raw))
            command = bind_command_text(str(raw))
            if command:
                names.update(helper_names_from_command(command))
    return names


def helper_names_from_command(command: str) -> set[str]:
    names = set(LOCAL_BIN_NAME_RE.findall(command))
    stripped = command.strip()
    if len(stripped) >= 2 and stripped[0] in "\"'" and stripped[-1] == stripped[0]:
        inner = stripped[1:-1].strip()
        token = inner.split(None, 1)[0] if inner else ""
        if HELPER_BASENAME_RE.match(token):
            names.add(token)
    return names


def referenced_local_helpers(ctx: Context, repo: Path) -> set[str]:
    names: set[str] = set()
    for path, within in helper_scan_paths(ctx, repo):
        data = read_bytes_bound(path, within=within)
        # Hook and plugin trees can contain large assets as well as scripts.
        if not data or not any(marker in data for marker in (b".local/bin/", b"o.bind(", b"o.rebind(")):
            continue
        names |= helper_names_from_text(data.decode("utf-8", errors="replace"))
    return names


def collect_bin_names(ctx: Context, repo: Path) -> set[str]:
    """Repo helpers plus local ~/.local/bin files the config actually names.

    ~/.local/bin is not a curated tree (pip/npm shims live there), so local-only
    files are offered only when bindings, hooks, or plugins reference them.
    """
    names: set[str] = set()
    repo_bin = repo / "bin"
    if repo_bin.is_dir():
        names.update(p.name for p in repo_bin.iterdir() if p.is_file() and not is_skipped_file(p.name))
    if ctx.local_bin.is_dir():
        for name in referenced_local_helpers(ctx, repo):
            if is_skipped_file(name) or not validate_safe_rel_path(f"bin/{name}"):
                continue
            path = ctx.local_bin / name
            if path.is_file() and not path.is_symlink() and not os.path.islink(path):
                names.add(name)
    return names


def valid_plugin_id(plugin_id: Any) -> bool:
    """Same shape omarchy-plugin-update accepts for an id."""
    return isinstance(plugin_id, str) and bool(PLUGIN_ID_RE.match(plugin_id)) and ".." not in plugin_id


def clean_plugin_source(raw: Any) -> str | None:
    """A git URL another machine may hand to `omarchy plugin add`, or None.

    Credentials are dropped from https URLs so a token in a local remote never
    reaches the shared repo. Only https, ssh:// and scp-style user@host:path
    remotes pass; local paths, file:// and transport helpers (ext::) do not.
    """
    if not isinstance(raw, str):
        return None
    url = raw.strip()
    if not url or len(url) > 512 or url.startswith("-"):
        return None
    scp = PLUGIN_SOURCE_SCP_RE.match(url)
    if scp:
        return url
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port
    except ValueError:
        return None
    if parsed.scheme not in {"https", "ssh"} or parsed.query or parsed.fragment:
        return None
    host = parsed.hostname or ""
    if not PLUGIN_SOURCE_HOST_RE.match(host) or not PLUGIN_SOURCE_PATH_RE.match(parsed.path or ""):
        return None
    netloc = host if port is None else f"{host}:{port}"
    if parsed.scheme == "ssh" and parsed.username and PLUGIN_SOURCE_HOST_RE.match(parsed.username):
        netloc = f"{parsed.username}@{netloc}"
    return f"{parsed.scheme}://{netloc}{parsed.path}"


def is_git_plugin_dir(plugin_dir: Path) -> bool:
    """True for a plugin checkout that `omarchy plugin update` manages."""
    return (plugin_dir / ".git").exists() or os.path.islink(plugin_dir / ".git")


def plugin_git_source(plugin_dir: Path) -> str | None:
    config = plugin_dir / ".git" / "config"
    if not config.is_file() or config.is_symlink():
        return None
    # --file reads only that file: no includes and no repo discovery, so
    # nothing in the plugin's own git config gets a chance to run.
    return clean_plugin_source(git_out(None, "config", "--file", str(config), "--get", "remote.origin.url"))


def plugin_git_commit(plugin_dir: Path) -> str:
    head = git_out(plugin_dir, "rev-parse", "--verify", "-q", "HEAD")
    return head if PLUGIN_COMMIT_RE.match(head) else ""


PLUGIN_BRANCH_RE = re.compile(r"^(?!-)(?!.*\.\.)[A-Za-z0-9._/-]{1,100}$")


def clean_plugin_branch(raw: Any) -> str:
    return raw if isinstance(raw, str) and PLUGIN_BRANCH_RE.match(raw) and raw != "HEAD" else ""


def plugin_git_branch(plugin_dir: Path) -> str:
    """The checked-out branch, or "" for a detached HEAD."""
    return clean_plugin_branch(git_out(plugin_dir, "rev-parse", "--abbrev-ref", "HEAD"))


# Plugin checkouts carry their own .git/config. These keep a diff or status in
# one from running a configured external program.
PLUGIN_GIT_SAFE = ["-c", "core.fsmonitor=", "-c", "diff.external="]


def plugin_has_commit(plugin_dir: Path, commit: str) -> bool:
    if not PLUGIN_COMMIT_RE.match(commit or ""):
        return False
    return run_git(plugin_dir, ["cat-file", "-e", f"{commit}^{{commit}}"], timeout=10).returncode == 0


def plugin_is_ancestor(plugin_dir: Path, older: str, newer: str) -> bool:
    return run_git(plugin_dir, ["merge-base", "--is-ancestor", older, newer], timeout=10).returncode == 0


def plugin_commit_remotes(plugin_dir: Path, commit: str) -> dict[str, bool] | None:
    """Which remotes have a branch that contains the commit, as of the last fetch.

    Reads remote-tracking refs only, with no fetch. Returns {remote: contains}
    for every remote that has tracking refs, or None when the commit is unknown
    or nothing has been fetched.
    """
    if not plugin_has_commit(plugin_dir, commit):
        return None
    every = run_git(plugin_dir, [*PLUGIN_GIT_SAFE, "for-each-ref", "--format=%(refname)", "refs/remotes/"], timeout=10)
    holding = run_git(
        plugin_dir,
        [*PLUGIN_GIT_SAFE, "for-each-ref", "--format=%(refname)", f"--contains={commit}", "refs/remotes/"],
        timeout=10,
    )
    if every.returncode != 0 or holding.returncode != 0:
        return None

    def remote_names(text: str) -> set[str]:
        names = set()
        for ref in text.splitlines():
            parts = ref.strip().split("/")
            # refs/remotes/<remote>/<branch>; refs/remotes/<remote>/HEAD is a pointer, not a branch.
            if len(parts) >= 4 and parts[-1] != "HEAD":
                names.add(parts[2])
        return names

    known = remote_names(every.stdout)
    if not known:
        return None
    have = remote_names(holding.stdout)
    return {name: name in have for name in sorted(known)}


def commit_not_on_origin_note(plugin_dir: Path, entry: dict[str, Any]) -> str:
    """A warning when the listed commit is on no origin branch, so another machine cannot check it out.

    plugins.json records origin's URL. A commit pushed only to another remote
    (a fork) installs from origin's default branch, and Check out then fails.
    """
    commit = entry.get("commit") or ""
    remotes = plugin_commit_remotes(plugin_dir, commit)
    if not remotes or "origin" not in remotes or remotes["origin"]:
        return ""
    others = [name for name, has in remotes.items() if has and name != "origin"]
    where = f"only {', '.join(others)} has it" if others else "no remote has it"
    return (
        f"Commit {commit[:7]} is on no origin branch as of the last fetch; {where} · "
        "the list would point other machines at origin, where Check out cannot find it"
    )


def plugin_commit_preview(plugin_dir: Path, here: str, there: str) -> str:
    """Commits on each side and the diff between them, capped like a file preview.

    `<` lines are commits only this machine has; `>` lines only the listed commit.
    """
    if not (plugin_has_commit(plugin_dir, here) and plugin_has_commit(plugin_dir, there)):
        return ""
    log = run_git(
        plugin_dir,
        [*PLUGIN_GIT_SAFE, "log", "--no-color", "--left-right", "--format=%m %h %s", "-n", "20", f"{here}...{there}"],
        timeout=10,
    )
    diff = run_git(
        plugin_dir,
        [*PLUGIN_GIT_SAFE, "diff", "--no-color", "--no-ext-diff", "--no-textconv", here, there],
        timeout=15,
    )
    lines = ["Commits (< this machine only, > listed commit only):"]
    lines += (log.stdout or "").splitlines()[:20] if log.returncode == 0 else []
    body = (diff.stdout or "").splitlines() if diff.returncode == 0 else []
    if body:
        lines.append("")
        lines.append("Diff from this machine to the listed commit:")
        lines += body[:MAX_DIFF_LINES]
        if len(body) > MAX_DIFF_LINES:
            lines.append(f"… {len(body) - MAX_DIFF_LINES} more lines")
    text = "\n".join(lines)
    if len(text) > MAX_DIFF_BYTES:
        text = text[: MAX_DIFF_BYTES - 20] + "\n… truncated"
    return text


def _short_text(value: Any, limit: int = 200) -> str:
    return value.strip()[:limit] if isinstance(value, str) else ""


def local_plugin_list(ctx: Context) -> dict[str, dict[str, Any]]:
    """Plugins installed here from git: the entries this machine publishes."""
    out: dict[str, dict[str, Any]] = {}
    root = ctx.config_plugins
    if not root.is_dir() or root.is_symlink():
        return out
    for child in sorted(root.iterdir()):
        pid = child.name
        if pid == PLUGIN_ID or not valid_plugin_id(pid):
            continue
        if child.is_symlink() or not child.is_dir() or not is_git_plugin_dir(child):
            continue
        manifest = load_json(child / "manifest.json", default={}, within=ctx.home)
        if not isinstance(manifest, dict):
            manifest = {}
        out[pid] = {
            "id": pid,
            "name": _short_text(manifest.get("name")) or pid,
            "version": _short_text(manifest.get("version"), 64),
            "commit": plugin_git_commit(child),
            "branch": plugin_git_branch(child),
            "source": plugin_git_source(child),
        }
    return out


def repo_plugin_list(repo: Path) -> dict[str, dict[str, Any]]:
    """Entries in the repo's plugins.json, validated field by field."""
    data = load_json(repo / PLUGIN_LIST_REL, default=None, within=repo)
    rows = data.get("plugins") if isinstance(data, dict) else data
    out: dict[str, dict[str, Any]] = {}
    if not isinstance(rows, list):
        return out
    for row in rows:
        if not isinstance(row, dict):
            continue
        pid = row.get("id")
        if not valid_plugin_id(pid) or pid == PLUGIN_ID:
            continue
        commit = _short_text(row.get("commit"), 64)
        out[pid] = {
            "id": pid,
            "name": _short_text(row.get("name")) or pid,
            "version": _short_text(row.get("version"), 64),
            "commit": commit if PLUGIN_COMMIT_RE.match(commit) else "",
            "branch": clean_plugin_branch(row.get("branch")),
            "source": clean_plugin_source(row.get("source")),
        }
    return out


def write_plugin_list(repo: Path, entries: dict[str, dict[str, Any]]) -> None:
    if not plugin_versions_tracked(repo):
        # Drop pins already in the file too, so none of them go stale.
        entries = {
            pid: {k: v for k, v in entry.items() if k not in {"version", "commit", "branch"}}
            for pid, entry in entries.items()
        }
    payload = {
        "format": PLUGIN_LIST_FORMAT,
        "version": 1,
        # An empty branch (detached HEAD, or a list from before branches) is left out.
        "plugins": [{k: v for k, v in entries[pid].items() if v or k != "branch"} for pid in sorted(entries)],
    }
    write_json(repo / PLUGIN_LIST_REL, payload, within=repo)


def _version_key(version: str) -> tuple[int, ...] | None:
    match = re.fullmatch(r"v?(\d+(?:\.\d+)*)", version.strip())
    if not match:
        return None
    parts = [int(p) for p in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def plugin_newer_side(plugin_dir: Path, here: dict[str, Any], there: dict[str, Any]) -> str:
    """Which copy of a git plugin is ahead.

    "local" or "repo" when one commit contains the other, "diverged" when
    neither does, "unseen" when this checkout has never fetched the listed
    commit, "same", or "unknown" when only the version strings differ.

    Commit ancestry wins over version strings: two branches can carry the same
    or a misleading version, and calling either of them newer is wrong.
    """
    if here["commit"] and there["commit"] and here["commit"] != there["commit"]:
        if not plugin_has_commit(plugin_dir, there["commit"]):
            return "unseen"
        if plugin_is_ancestor(plugin_dir, there["commit"], here["commit"]):
            return "local"
        if plugin_is_ancestor(plugin_dir, here["commit"], there["commit"]):
            return "repo"
        return "diverged"
    local_v, repo_v = _version_key(here["version"]), _version_key(there["version"])
    if local_v is not None and repo_v is not None and local_v != repo_v:
        return "local" if local_v > repo_v else "repo"
    if here["version"] != there["version"]:
        return "unknown"
    return "same"


def with_plugin_version(text: str, entry: dict[str, Any] | None, sep: str = " ") -> str:
    """Append the entry's version to text, or leave text alone when it has none."""
    if not entry or not (entry.get("version") or entry.get("commit")):
        return text
    return f"{text}{sep}{describe_plugin_version(entry)}"


def describe_plugin_version(entry: dict[str, Any] | None) -> str:
    if not entry:
        return ""
    version = entry.get("version") or ""
    commit = (entry.get("commit") or "")[:7]
    if commit and entry.get("branch"):
        commit = f"{commit} on {entry['branch']}"
    if version and commit:
        return f"{version} ({commit})"
    return version or commit or "unknown version"


def vendored_plugin_dir(repo: Path, plugin_id: str) -> bool:
    path = repo / "plugins" / plugin_id
    return path.is_dir() and not path.is_symlink()


def plugin_list_diff(ctx: Context, repo: Path, state: dict[str, Any]) -> list[dict[str, Any]]:
    """One row per git plugin that differs between this machine and plugins.json.

    Outgoing rows ("local"/"added-local") publish list entries. Incoming rows
    ("added-repo"/"repo") are never copied: they carry an Install or Update
    action that opens Omarchy's own plugin flow.

    The baseline is the set of listed plugins that were installed here at the
    last Apply/Publish. It tells "uninstalled here" apart from "never installed
    here", and "dropped from the list elsewhere" apart from "new here".
    """
    local = local_plugin_list(ctx)
    listed = repo_plugin_list(repo)
    baseline = set(state.get("plugin_list") or [])
    hidden_keys = set(state.get("hidden") or [])
    track_versions = plugin_versions_tracked(repo)
    rows: list[dict[str, Any]] = []
    for pid in sorted(set(local) | set(listed)):
        here = local.get(pid)
        there = listed.get(pid)
        vendored = vendored_plugin_dir(repo, pid)
        installed = (ctx.config_plugins / pid).is_dir()
        drop_note = " and drop its copied files from the repo" if vendored else ""
        status = ""
        action = ""
        summary = ""
        preview = ""
        diverged = False
        removal = False
        default_publish = False
        if here and not there:
            status = "added-local"
            if pid in baseline:
                summary = "Removed from the repo's plugin list elsewhere · still installed here"
            else:
                summary = f"Add {describe_plugin_version(here)} to the repo's plugin list{drop_note}"
                default_publish = True
            if vendored:
                preview, differing = vendored_plugin_preview(ctx, repo, pid)
                if differing:
                    summary += (
                        f" · the copied files differ from this checkout in {differing} "
                        f"file{'s' if differing != 1 else ''}, so another machine may run other code"
                    )
        elif there and not installed:
            if pid in baseline:
                status = "local"
                removal = True
                summary = "Uninstalled here · remove it from the repo's plugin list"
            elif there["source"]:
                status = "added-repo"
                action = "install"
                summary = with_plugin_version("Not installed here ·", there) + f" from {there['source']}"
            else:
                status = "added-repo"
                summary = "Not installed here · the list has no git source, so install it by hand"
        elif there and not here:
            # Listed, and a folder is here, but not a git checkout (an older
            # full-copy sync or a hand copy). The list covers it, so its files
            # are not offered either: without this row it would vanish from sync.
            if (ctx.config_plugins / pid).is_symlink():
                continue  # a deliberate dev link: leave it alone
            status = "repo"
            if there["source"]:
                action = "reinstall"
                summary = (
                    with_plugin_version("Installed here as plain files, not from git · reinstall", there)
                    + f" from {there['source']} to track updates"
                )
            else:
                summary = "Installed here as plain files · the list has no git source, so reinstall it by hand"
        elif here and there:
            if track_versions:
                side = plugin_newer_side(ctx.config_plugins / pid, here, there)
                preview = plugin_commit_preview(ctx.config_plugins / pid, here["commit"], there["commit"]) if side != "same" else ""
            else:
                side = "same"
            if side == "diverged":
                # Neither commit contains the other: no side is newer, and a
                # fast-forward is impossible. Publishing lists this machine's
                # commit; Check out puts the listed one on a new branch here.
                status = "both"
                action = "checkout"
                diverged = True
                summary = (
                    f"Histories diverged · this machine has {describe_plugin_version(here)}, "
                    f"the repo lists {describe_plugin_version(there)} · neither contains the other"
                )
            elif side == "unseen":
                status = "repo"
                action = "update"
                summary = (
                    f"Repo lists {describe_plugin_version(there)}, a commit this checkout has never fetched · "
                    f"this machine has {describe_plugin_version(here)} · Update fetches it; if the histories "
                    "diverged it will not fast-forward"
                )
            elif side == "repo":
                status = "repo"
                action = "update"
                summary = f"Repo lists {describe_plugin_version(there)} · this machine has {describe_plugin_version(here)}"
            elif side != "same" or here["source"] != there["source"] or here["name"] != there["name"]:
                status = "local"
                if track_versions:
                    summary = f"Update the repo's entry: {describe_plugin_version(there)} → {describe_plugin_version(here)}"
                else:
                    summary = "Update the repo's entry: name or source changed"
                summary += drop_note
                default_publish = side != "unknown"
            elif vendored:
                status = "local"
                summary = "Drop the copied plugin files from the repo; the plugin list already covers it"
                default_publish = True
        if not status:
            continue
        origin_note = ""
        lists_here = here and not removal and (status == "added-local" or status == "local" or diverged)
        if lists_here and track_versions and here.get("commit"):
            origin_note = commit_not_on_origin_note(ctx.config_plugins / pid, here)
        if origin_note:
            summary += " · " + origin_note
            default_publish = False
        hidden = is_hidden_item("l", pid, hidden_keys)
        rows.append(
            {
                "id": pid,
                "name": (here or there or {}).get("name") or pid,
                "status": status,
                "summary": summary,
                "action": action,
                "removal": removal,
                "vendored": vendored,
                "local_version": describe_plugin_version(here),
                "repo_version": describe_plugin_version(there),
                "source": (there or {}).get("source") or (here or {}).get("source") or "",
                "local_commit": (here or {}).get("commit") or "",
                "repo_commit": (there or {}).get("commit") or "",
                "local_branch": (here or {}).get("branch") or "",
                "repo_branch": (there or {}).get("branch") or "",
                "diverged": diverged,
                "preview": preview,
                "effect": " · ".join(
                    x for x in (plugin_list_effect(status, diverged, here, there, removal), origin_note) if x
                ),
                "commit_not_on_origin": bool(origin_note),
                "default_publish": default_publish and not hidden,
                "hidden": hidden,
            }
        )
    return rows


MAX_VENDORED_DIFF_FILES = 12


def vendored_plugin_preview(ctx: Context, repo: Path, plugin_id: str) -> tuple[str, int]:
    """Diff the repo's copied plugin files against this machine's git checkout.

    Before a plugin is in plugins.json, the copied files are the only record
    of what another machine runs. Returns the diff (repo → this machine) and
    the number of files that differ.
    """
    repo_dir, local_dir = repo / "plugins" / plugin_id, ctx.config_plugins / plugin_id
    rels = {rel_posix(p, repo_dir) for p in iter_files(repo_dir)} | {rel_posix(p, local_dir) for p in iter_files(local_dir)}
    parts: list[str] = []
    differing = 0
    for rel in sorted(rels):
        local_file, repo_file = local_dir / rel, repo_dir / rel
        local_hash = sha256_file(local_file, within=ctx.home) if local_file.is_file() else None
        repo_hash = sha256_file(repo_file, within=repo) if repo_file.is_file() else None
        if local_hash == repo_hash:
            continue
        differing += 1
        if differing > MAX_VENDORED_DIFF_FILES:
            continue
        text = unified_preview(local_file, repo_file, local_within=ctx.home, repo_within=repo, status="local")
        parts.append(f"── {rel}\n{text or '(binary or empty)'}")
    if differing > MAX_VENDORED_DIFF_FILES:
        parts.append(f"… {differing - MAX_VENDORED_DIFF_FILES} more files differ")
    text = "\n".join(parts)
    if len(text) > MAX_DIFF_BYTES * 2:
        text = text[: MAX_DIFF_BYTES * 2 - 20] + "\n… truncated"
    return text, differing


def plugin_list_effect(
    status: str, diverged: bool, here: dict[str, Any] | None, there: dict[str, Any] | None, removal: bool
) -> str:
    """One line on what each button changes and on which machine."""
    if diverged:
        return (
            f"Publish: the repo lists this machine's {describe_plugin_version(here)} · "
            f"Check out: this machine gets {describe_plugin_version(there)} on a new branch; its current branch stays"
        )
    if removal:
        return "Publish: the repo's plugin list loses this plugin"
    if status in {"local", "added-local"}:
        return f"Publish: the repo's plugin list gets {describe_plugin_version(here)}; no machine's checkout changes"
    if status in {"repo", "added-repo"} and there:
        return f"Install or Update: this machine moves to {describe_plugin_version(there)} through Omarchy's plugin flow"
    return ""


def plugin_list_baseline(ctx: Context, repo: Path, state: dict[str, Any]) -> list[str]:
    """Listed (or previously listed) plugins that are installed here now."""
    known = set(state.get("plugin_list") or []) | set(repo_plugin_list(repo))
    return sorted(pid for pid in known if valid_plugin_id(pid) and (ctx.config_plugins / pid).is_dir())


def remove_vendored_plugin(repo: Path, plugin_id: str) -> bool:
    """Delete plugins/<id>/ from the clone once plugins.json covers the plugin.

    Anchored like strip_plugin_git_dirs: the plugins/ descriptor is verified to
    sit in the clone and the entry is checked to be a real directory, so a
    symlinked plugins/<id> cannot steer the rmtree elsewhere.
    """
    if not valid_plugin_id(plugin_id):
        return False
    try:
        plugins_fd = _open_dir_bound(repo, Path("plugins"), create=False)
    except SyncError:
        return False
    try:
        try:
            st = os.stat(plugin_id, dir_fd=plugins_fd, follow_symlinks=False)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            return False
        shutil.rmtree(plugin_id, dir_fd=plugins_fd)
    finally:
        os.close(plugins_fd)
    _prune_empty_parents(repo, Path("plugins"))
    return True


def publish_plugin_list(ctx: Context, repo: Path, rows: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """Write the chosen rows into plugins.json and drop their vendored copies."""
    if not rows:
        return [], []
    entries = repo_plugin_list(repo)
    local = local_plugin_list(ctx)
    touched: list[str] = []
    removed_paths: list[str] = []
    for row in rows:
        pid = row["id"]
        if row.get("removal"):
            entries.pop(pid, None)
        elif pid in local:
            entry = dict(local[pid])
            previous = entries.get(pid) or {}
            if not entry.get("source") and previous.get("source"):
                # A checkout with an unusable origin must not erase the source
                # other machines install from.
                entry["source"] = previous["source"]
            entries[pid] = entry
        else:
            continue
        if remove_vendored_plugin(repo, pid):
            removed_paths.extend(tracked_paths_under(repo, f"plugins/{pid}/"))
        touched.append(pid)
    if touched:
        write_plugin_list(repo, entries)
    return touched, removed_paths


def launch_omarchy_terminal(command: str) -> bool:
    """Run a command in Omarchy's floating terminal, like its plugin menu does."""
    launcher = shutil.which(PLUGIN_TERMINAL_LAUNCHER)
    if not launcher:
        return False
    devnull = subprocess.DEVNULL
    try:
        subprocess.Popen(
            [launcher, command],
            start_new_session=True,
            stdin=devnull,
            stdout=devnull,
            stderr=devnull,
            close_fds=True,
        )
    except OSError:
        return False
    return True


def collect_inventory(
    ctx: Context, repo: Path, *, bin_names: set[str] | None = None,
) -> list[dict[str, Any]]:
    items: dict[str, dict[str, Any]] = {}
    if _tree_disk_usage(repo, MAX_REPO_DISK_BYTES) > MAX_REPO_DISK_BYTES:
        # The clone is budgeted while git writes it; this catches a tree that
        # grew past the budget by any other route before we walk or hash it.
        raise SyncError(
            f"Linked repo uses more than {format_byte_limit(MAX_REPO_DISK_BYTES)} on disk; "
            "refusing to inspect it. Remove large files from the config repo."
        )
    repo_resolved = repo.resolve()
    home_resolved = ctx.home.resolve()
    local_paths = machine_local_paths(repo)

    def add(rel: str, local: Path, repo_file: Path, group: str, extra: dict[str, Any] | None = None) -> None:
        if not validate_safe_rel_path(rel):
            return
        if is_local_overlay_rel(rel):
            return
        if rel in items:
            return
        if len(items) >= MAX_INVENTORY_FILES:
            # Bound memory during collection itself, not just the final JSON
            # size: a malicious/huge linked repo could otherwise balloon the
            # in-memory inventory long before any response-size check runs.
            raise SyncError(
                f"Linked repo has more than {MAX_INVENTORY_FILES} tracked files; "
                "refusing to build a diff to avoid unbounded memory use."
            )
        try:
            # An intermediate directory symlink could alias a tracked path to
            # somewhere outside the clone or the home tree; refuse the item.
            if not repo_file.resolve().is_relative_to(repo_resolved):
                return
            if not local.resolve().is_relative_to(home_resolved):
                return
        except OSError:
            return
        if file_too_large(local, MAX_SYNC_FILE_BYTES) or file_too_large(repo_file, MAX_SYNC_FILE_BYTES):
            # Not config material; skip rather than hash/copy something huge.
            return
        local_regular = local.is_file() and not local.is_symlink() and not os.path.islink(local)
        repo_regular = repo_file.is_file() and not repo_file.is_symlink() and not os.path.islink(repo_file)
        items[rel] = {
            "path": rel,
            "group": group,
            "summary": summary_for(rel),
            "portable": not is_machine_local(rel, local_paths),
            "local_path": str(local),
            "repo_path": str(repo_file),
            "local_exists": local_regular,
            "repo_exists": repo_regular,
            "local_hash": file_hash(local, rel, within=ctx.home) if local_regular else None,
            "repo_hash": file_hash(repo_file, rel, within=repo) if repo_regular else None,
            "git_managed": False,
        }
        if extra:
            items[rel].update(extra)

    hypr_names: set[str] = set()
    repo_hypr = repo / "hypr"
    if repo_hypr.is_dir():
        for p in repo_hypr.iterdir():
            if p.is_file() and p.suffix in {".lua", ".conf"} and not is_skipped_file(p.name) and not is_local_overlay_name(p.name):
                hypr_names.add(p.name)
    local_hypr = ctx.config_hypr
    if local_hypr.is_dir():
        for p in local_hypr.iterdir():
            if p.is_file() and p.suffix in {".lua", ".conf"} and not is_skipped_file(p.name) and not is_local_overlay_name(p.name):
                hypr_names.add(p.name)
    for name in sorted(hypr_names):
        add(f"hypr/{name}", local_hypr / name, repo_hypr / name, "hypr")

    omarchy_roots = ["branding", "extensions", "hooks", "agents"]
    for sub in omarchy_roots:
        repo_sub = repo / "omarchy" / sub
        local_sub = ctx.config_omarchy / sub
        rels: set[str] = set()
        for p in iter_files(repo_sub):
            rels.add(rel_posix(p, repo))
        for p in iter_files(local_sub):
            rels.add(f"omarchy/{sub}/" + rel_posix(p, local_sub))
        for rel in sorted(rels):
            add(rel, ctx.home / ".config" / rel, repo / rel, "omarchy")

    repo_shell = repo / "omarchy" / "shell.json"
    local_shell = ctx.config_omarchy / "shell.json"
    if repo_shell.is_file() or local_shell.is_file():
        add("omarchy/shell.json", local_shell, repo_shell, "omarchy")

    repo_shell_toml = repo / "omarchy" / "shell.toml"
    local_shell_toml = ctx.config_omarchy / "shell.toml"
    if repo_shell_toml.is_file() or local_shell_toml.is_file():
        add("omarchy/shell.toml", local_shell_toml, repo_shell_toml, "omarchy")

    plugin_ids: set[str] = set()
    repo_plugins = repo / "plugins"
    if repo_plugins.is_dir():
        plugin_ids.update(
            p.name
            for p in repo_plugins.iterdir()
            if p.is_dir() and not p.is_symlink() and not p.name.startswith(".") and p.name != PLUGIN_ID
        )
    if ctx.config_plugins.is_dir():
        plugin_ids.update(
            p.name
            for p in ctx.config_plugins.iterdir()
            if p.is_dir() and not p.name.startswith(".") and p.name != PLUGIN_ID
        )
    listed_plugins = repo_plugin_list(repo)
    for plugin_id in sorted(plugin_ids):
        if plugin_id == PLUGIN_ID:
            continue
        repo_plugin = repo_plugins / plugin_id
        local_plugin = ctx.config_plugins / plugin_id
        # Git-installed plugins sync as plugins.json entries and are installed
        # with `omarchy plugin add`. Copying files into a checkout downgrades it
        # and leaves `omarchy plugin update` refusing to fast-forward.
        if is_git_plugin_dir(local_plugin) or plugin_id in listed_plugins:
            continue
        rels = set()
        for p in iter_files(repo_plugin):
            rels.add(rel_posix(p, repo))
        for p in iter_files(local_plugin):
            rels.add(f"plugins/{plugin_id}/" + rel_posix(p, local_plugin))
        for rel in sorted(rels):
            add(rel, ctx.home / ".config" / "omarchy" / rel, repo / rel, "plugin")

    for rel, local in terminal_map(ctx).items():
        repo_file = repo / rel
        if local.is_file() or repo_file.is_file():
            add(rel, local, repo_file, "terminal")

    repo_bin = repo / "bin"
    if bin_names is None:
        bin_names = collect_bin_names(ctx, repo)
    for name in sorted(bin_names):
        add(f"bin/{name}", ctx.local_bin / name, repo_bin / name, "bin")

    local_theme = ctx.theme_name_path
    repo_theme = repo / THEME_REL
    if local_theme.is_file() or repo_theme.is_file():
        add(THEME_REL, local_theme, repo_theme, "theme")

    slugs: set[str] = set()
    for slug in (read_theme_slug(local_theme, within=ctx.home), read_theme_slug(repo_theme, within=repo)):
        if slug:
            slugs.add(slug)
    repo_themes = repo / "omarchy" / "themes"
    if repo_themes.is_dir():
        slugs.update(p.name for p in repo_themes.iterdir() if p.is_dir() and not p.is_symlink() and not p.name.startswith("."))
    for slug in sorted(slugs):
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]*", slug or ""):
            continue
        repo_overlay = repo_themes / slug
        local_overlay = ctx.user_themes / slug
        rels: set[str] = set()
        for p in iter_theme_files(repo_overlay):
            rels.add(rel_posix(p, repo))
        for p in iter_theme_files(local_overlay):
            rels.add(f"omarchy/themes/{slug}/" + rel_posix(p, local_overlay))
        for rel in sorted(rels):
            add(rel, ctx.home / ".config" / rel, repo / rel, "theme")

    return [items[k] for k in sorted(items)]


GENERATED_REPO_FILES = (MARKER_NAME, PLUGIN_LIST_REL)
GIT_PATHSPEC_CHUNK = 500


def _git_paths_nul(repo: Path, base_args: list[str], paths: list[str]) -> list[str]:
    """Run a NUL-delimited git path query in bounded chunks and return unique paths."""
    found: list[str] = []
    for i in range(0, len(paths), GIT_PATHSPEC_CHUNK):
        chunk = paths[i : i + GIT_PATHSPEC_CHUNK]
        result = run_git(repo, ["--literal-pathspecs", *base_args, "--", *chunk])
        if result.returncode != 0:
            continue
        for p in result.stdout.split("\0"):
            if p:
                found.append(p)
    return list(dict.fromkeys(found))


def tracked_paths_under(repo: Path, prefix: str) -> list[str]:
    """Return tracked index and HEAD paths under a directory prefix."""
    norm = prefix if prefix.endswith("/") else prefix + "/"
    indexed = _git_paths_nul(repo, ["ls-files", "-z"], [norm])
    committed = _git_paths_nul(repo, ["ls-tree", "-r", "--name-only", "-z", "HEAD"], [norm])
    return sorted(set(indexed) | set(committed))


def is_skipped_repo_path(rel: str) -> bool:
    """True when a repo-relative path is a backup, dotfile, local overlay, or unsafe."""
    if rel in GENERATED_REPO_FILES:
        return False
    if not validate_safe_rel_path(rel):
        return True
    parts = Path(rel).parts
    if not parts:
        return True
    for segment in parts[:-1]:
        if segment in SKIP_DIR_NAMES or segment.startswith("."):
            return True
    name = parts[-1]
    if name.startswith(".") or is_skipped_file(name):
        return True
    return is_local_overlay_rel(rel)


def publish_stage_paths(repo: Path, paths: Iterable[str]) -> list[str]:
    """Filter candidate Publish paths to exact non-directory, non-skipped paths."""
    out: list[str] = []
    for rel in sorted(set(paths)):
        if is_skipped_repo_path(rel):
            continue
        if (repo / rel).is_dir():
            continue
        out.append(rel)
    return out


def staged_changes_for_paths(repo: Path, paths: Iterable[str]) -> list[str]:
    """Return subset of given paths that currently have staged changes in the index."""
    checked = list(dict.fromkeys(paths))
    if not checked:
        return []
    return _git_paths_nul(repo, ["diff", "--cached", "--name-only", "-z"], checked)


def stage_publish_paths(repo: Path, paths: Iterable[str]) -> list[str]:
    """Stage only the exact eligible Publish paths and return those with staged diffs."""
    eligible = publish_stage_paths(repo, paths)
    if not eligible:
        return []
    tracked_in_index = set(_git_paths_nul(repo, ["ls-files", "-z"], eligible))
    tracked_in_head = set(_git_paths_nul(repo, ["ls-tree", "-r", "--name-only", "-z", "HEAD"], eligible))
    to_add = [
        p
        for p in eligible
        if ((repo / p).is_file() and not (repo / p).is_symlink()) or p in tracked_in_index
    ]
    if to_add:
        run_git(
            repo,
            ["--literal-pathspecs", "add", "-A", "--pathspec-from-file=-", "--pathspec-file-nul"],
            input="\0".join(to_add) + "\0",
            check=True,
        )
    to_add_set = set(to_add)
    to_check = [p for p in eligible if p in to_add_set or p in tracked_in_head]
    return staged_changes_for_paths(repo, to_check)


def commit_staged_paths(repo: Path, paths: list[str], message: str) -> None:
    """Commit only the specified paths via `--only`, preserving unrelated staged changes."""
    result = run_git(
        repo,
        [
            "--literal-pathspecs",
            "commit",
            "--only",
            "-m",
            message,
            "--pathspec-from-file=-",
            "--pathspec-file-nul",
        ],
        input="\0".join(paths) + "\0",
        timeout=30,
    )
    if result.returncode != 0:
        raise SyncError(git_error_message(["commit"], result))


def classify_file(item: dict[str, Any], stored_hash: str | None) -> str:
    local_hash = item.get("local_hash")
    repo_hash = item.get("repo_hash")
    local_exists = bool(item.get("local_exists"))
    repo_exists = bool(item.get("repo_exists"))
    if local_exists and repo_exists and local_hash == repo_hash:
        return "identical"
    if not item.get("portable", True):
        return "machine"
    if stored_hash:
        local_changed = local_exists and local_hash != stored_hash
        repo_changed = repo_exists and repo_hash != stored_hash
        local_deleted = (not local_exists) and stored_hash
        repo_deleted = (not repo_exists) and stored_hash
        if local_deleted and repo_changed:
            return "repo"
        if repo_deleted and local_changed:
            return "local"
        if local_deleted and repo_deleted:
            return "identical"
        if local_changed and repo_changed:
            return "both" if item.get("portable", True) else "machine"
        if local_changed or local_deleted:
            return "local" if item.get("portable", True) else "machine"
        if repo_changed or repo_deleted:
            return "repo" if item.get("portable", True) else "machine"
        if not local_exists and repo_exists:
            return "added-repo"
        if local_exists and not repo_exists:
            return "added-local"
    if not local_exists and not repo_exists:
        return "identical"
    if local_exists and not repo_exists:
        return "added-local"
    if repo_exists and not local_exists:
        return "added-repo"
    if not item.get("portable", True):
        # Display layout stays on this machine unless the user opts in.
        return "machine"
    return "differs"


def unified_preview(
    local_path: Path,
    repo_path: Path,
    local_within: Path | None = None,
    repo_within: Path | None = None,
    status: str = "",
) -> str:
    """The file diff, read in the direction the row acts.

    An outgoing row shows repo → this machine (what Publish writes into the
    repo); every other row shows this machine → repo (what Apply writes here).
    """
    try:
        import difflib
    except Exception:
        return ""
    if file_too_large(local_path) or file_too_large(repo_path):
        return "Binary or very large file — open the paths to compare."
    local_text = read_text(local_path, within=local_within) if local_path.is_file() else ""
    repo_text = read_text(repo_path, within=repo_within) if repo_path.is_file() else ""
    if len(local_text) + len(repo_text) > MAX_DIFF_BYTES * 4:
        return "Binary or very large file — open the paths to compare."
    old_text, new_text, old_name, new_name = local_text, repo_text, "this machine", "repo"
    if status in {"local", "added-local"}:
        old_text, new_text, old_name, new_name = repo_text, local_text, "repo", "this machine"
    diff = list(
        difflib.unified_diff(
            old_text.splitlines(),
            new_text.splitlines(),
            fromfile=old_name,
            tofile=new_name,
            lineterm="",
        )
    )
    if not diff:
        return ""
    clipped = diff[:MAX_DIFF_LINES]
    text = "\n".join(clipped)
    if len(diff) > MAX_DIFF_LINES:
        text += f"\n… {len(diff) - MAX_DIFF_LINES} more lines"
    if len(text) > MAX_DIFF_BYTES:
        text = text[: MAX_DIFF_BYTES - 20] + "\n… truncated"
    return text


def text_diff(old_text: str, new_text: str, old_name: str, new_name: str) -> str:
    """A unified diff between two texts, capped like unified_preview."""
    import difflib

    diff = list(difflib.unified_diff(old_text.splitlines(), new_text.splitlines(), fromfile=old_name, tofile=new_name, lineterm=""))
    if not diff:
        return ""
    text = "\n".join(diff[:MAX_DIFF_LINES])
    if len(diff) > MAX_DIFF_LINES:
        text += f"\n… {len(diff) - MAX_DIFF_LINES} more lines"
    if len(text) > MAX_DIFF_BYTES:
        text = text[: MAX_DIFF_BYTES - 20] + "\n… truncated"
    return text


def both_choice_results(
    local_text: str, repo_text: str, merged_text: str | None, overlaps: list[str]
) -> dict[str, dict[str, Any]]:
    """For a file both sides edited: what each choice changes, and where.

    Keep local acts on Publish (the repo takes this machine's file). Take repo
    acts on Apply (this machine takes the repo's file). Merge writes the
    combined file through whichever of the two runs.
    """
    choices: dict[str, dict[str, Any]] = {
        "local": {
            "label": "Keep local",
            "here": "",
            "repo": text_diff(repo_text, local_text, "repo now", "repo after Publish"),
        },
        "repo": {
            "label": "Take repo",
            "here": text_diff(local_text, repo_text, "this machine now", "this machine after Apply"),
            "repo": "",
        },
    }
    if merged_text is not None:
        choices["merge"] = {
            "label": "Merge",
            "here": text_diff(local_text, merged_text, "this machine now", "this machine after Apply"),
            "repo": text_diff(repo_text, merged_text, "repo now", "repo after Publish"),
            "overlaps": list(overlaps),
        }
    return choices


def format_change_duration(sec: Any) -> str:
    if sec is None:
        return "none"
    try:
        s = int(sec)
        if s <= 0:
            return "disabled"
        if s % 60 == 0:
            return f"{s // 60}m"
        return f"{s // 60}m{s % 60}s" if s > 60 else f"{s}s"
    except (ValueError, TypeError):
        return str(sec)


def format_setting_change(label: str, old_val: Any, new_val: Any, status: str) -> str:
    if old_val is None or old_val == "None":
        return f"{label}: {new_val}"
    if new_val is None or new_val == "None":
        return f"{label}: {old_val} (removed)"
    if status in {"repo", "added-repo"}:
        return f"{label}: {old_val} → {new_val}"
    elif status in {"local", "added-local"}:
        return f"{label}: {old_val} → {new_val}"
    else:
        return f"{label}: local {old_val} vs repo {new_val}"


def extract_shell_widgets(data: Any) -> set[str]:
    if not isinstance(data, dict):
        return set()
    bar = data.get("bar") or {}
    layout = bar.get("layout") or {}
    widgets: set[str] = set()
    for section in ("left", "center", "right"):
        for item in layout.get(section) or []:
            if isinstance(item, dict) and item.get("id"):
                widgets.add(item["id"])
            elif isinstance(item, str):
                widgets.add(item)
    return widgets


def shell_bar_background(data: Any) -> str:
    """The bar background the way `omarchy-bar background` reports it.

    `bar.background` is the current key: none, glassy, or opaque. A shell.json
    from before it existed carries the on/off `bar.transparent` instead, where
    true means none and false means opaque.
    """
    bar = data.get("bar") if isinstance(data, dict) else None
    bar = bar if isinstance(bar, dict) else {}
    background = bar.get("background")
    if isinstance(background, str) and background:
        return background
    return "none" if bar.get("transparent") is True else "opaque"


def shell_entries(data: Any) -> dict[str, str]:
    """The decisions inside shell.json that a person names: bar slots and plugin entries.

    Keyed by section so the same widget moved to another section is a change.
    """
    out: dict[str, str] = {}
    if not isinstance(data, dict):
        return out
    bar = data.get("bar") if isinstance(data.get("bar"), dict) else {}
    layout = bar.get("layout") if isinstance(bar.get("layout"), dict) else {}
    for section, items in layout.items():
        if not isinstance(items, list):
            continue
        for item in items:
            wid = item.get("id") if isinstance(item, dict) else item
            if isinstance(wid, str) and wid:
                out[f"slot:{section}:{wid}"] = f"{wid} bar slot ({section})"
    plugins = data.get("plugins")
    if isinstance(plugins, list):
        for item in plugins:
            pid = item.get("id") if isinstance(item, dict) else item
            if isinstance(pid, str) and pid:
                out[f"plugin:{pid}"] = f"{pid} plugin entry"
    return out


def _name_list(names: list[str], limit: int = 4) -> str:
    names = sorted(names)
    text = ", ".join(names[:limit])
    if len(names) > limit:
        text += f" and {len(names) - limit} more"
    return text


def _gain_loss(gains: list[str], losses: list[str]) -> str:
    bits = []
    if gains:
        bits.append(f"gains {_name_list(gains)}")
    if losses:
        bits.append(f"loses {_name_list(losses)}")
    return "; ".join(bits)


def direction_effect(
    status: str,
    only_repo: list[str],
    only_local: list[str],
    apply_changes: list[str] | None = None,
    publish_changes: list[str] | None = None,
) -> str:
    """Say who gains and loses what for Apply (repo → here) and Publish (here → repo).

    apply_changes and publish_changes are values that change rather than
    appear, already written in that direction ("bar background opaque → none").
    """
    apply_text = "; ".join(filter(None, [_gain_loss(only_repo, only_local), *(apply_changes or [])]))
    publish_text = "; ".join(filter(None, [_gain_loss(only_local, only_repo), *(publish_changes or [])]))
    if status in {"repo", "added-repo"}:
        return f"Apply: this machine {apply_text}" if apply_text else ""
    if status in {"local", "added-local"}:
        return f"Publish: the repo {publish_text}" if publish_text else ""
    parts = []
    if apply_text:
        parts.append(f"Take repo: this machine {apply_text}")
    if publish_text:
        parts.append(f"Keep local: the repo {publish_text}")
    return " · ".join(parts)


def shell_effect(local_data: Any, repo_data: Any, status: str) -> str:
    """One line: what each side gains or loses in shell.json, not what stayed put."""
    local_e, repo_e = shell_entries(local_data), shell_entries(repo_data)
    only_repo = [repo_e[k] for k in repo_e.keys() - local_e.keys()]
    only_local = [local_e[k] for k in local_e.keys() - repo_e.keys()]
    local_bg, repo_bg = shell_bar_background(local_data), shell_bar_background(repo_data)
    apply_changes, publish_changes = [], []
    if local_bg != repo_bg:
        apply_changes.append(f"bar background {local_bg} → {repo_bg}")
        publish_changes.append(f"bar background {repo_bg} → {local_bg}")
    return direction_effect(status, only_repo, only_local, apply_changes, publish_changes)


def diff_line_counts(local_text: str, repo_text: str) -> tuple[int, int, int]:
    """Lines only in the repo, lines only here, and lines that only moved.

    A line removed in one place and added in another (same text, ignoring
    indentation) counts as moved, not as a change on either side.
    """
    only_repo, only_local, moved = diff_only_lines(local_text, repo_text)
    return len(only_repo), len(only_local), moved


def diff_only_lines(local_text: str, repo_text: str) -> tuple[list[str], list[str], int]:
    """The stripped lines only in the repo, only here, and the count that moved."""
    import difflib
    from collections import Counter

    added: Counter[str] = Counter()
    removed: Counter[str] = Counter()
    in_hunk = False
    for line in difflib.unified_diff(local_text.splitlines(), repo_text.splitlines(), lineterm="", n=0):
        # "---"/"+++" are headers only before the first hunk; after it, a
        # removed "-- comment" line also starts with "---".
        if line.startswith("@@"):
            in_hunk = True
            continue
        if not in_hunk:
            continue
        body = line[1:].strip()
        if not body:
            continue
        if line.startswith("+"):
            added[body] += 1
        elif line.startswith("-"):
            removed[body] += 1
    both = added & removed
    return list((added - both).elements()), list((removed - both).elements()), sum(both.values())


def line_effect(local_text: str, repo_text: str, status: str) -> str:
    """Fallback effect for a file with no semantic reader: lines each side gains."""
    if not local_text and repo_text:
        return "Apply: this machine gains this file" if status in {"repo", "added-repo"} else "Publish: the repo loses this file"
    if local_text and not repo_text:
        return "Publish: the repo gains this file" if status in {"local", "added-local"} else "Apply: this machine loses this file"
    only_repo, only_local, moved = diff_line_counts(local_text, repo_text)

    def lines(n: int) -> list[str]:
        return [f"{n} line{'s' if n != 1 else ''}"] if n else []

    moved_note = [f"{moved} line{'s' if moved != 1 else ''} only moved"] if moved else []
    effect = direction_effect(status, lines(only_repo), lines(only_local), moved_note, moved_note)
    return effect or (f"Only the order differs: {moved_note[0]}" if moved_note else "")


def file_effect(
    rel: str,
    local_path: Path,
    repo_path: Path,
    status: str,
    local_within: Path | None = None,
    repo_within: Path | None = None,
) -> str:
    """The row's one-line effect: what Apply or Publish changes, and on which side."""
    if file_too_large(local_path) or file_too_large(repo_path):
        return ""
    local_text = read_text(local_path, within=local_within) if local_path.is_file() else ""
    repo_text = read_text(repo_path, within=repo_within) if repo_path.is_file() else ""
    if rel == "omarchy/shell.json" and local_text.strip() and repo_text.strip():
        try:
            local_data, repo_data = json.loads(local_text), json.loads(repo_text)
        except ValueError:
            return line_effect(local_text, repo_text, status)
        return shell_effect(local_data, repo_data, status) or "Only settings inside existing entries differ · see the diff"
    return line_effect(local_text, repo_text, status)


def extra_shell_changes(before: dict[str, Any], after: dict[str, Any], status: str) -> list[str]:
    """Describe settings beyond the shell fields with dedicated summaries."""
    handled = {
        ("bar", "position"),
        ("bar", "background"),
        ("bar", "transparent"),
        ("idle", "lock"),
        ("idle", "screensaver"),
    }
    missing = object()
    changes: list[str] = []

    def value_text(value: Any) -> str | None:
        if value is missing:
            return None
        text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
        return text if len(text) <= 240 else text[:237] + "…"

    def label_for(path: tuple[str, ...]) -> str:
        if path[:2] == ("bar", "layout") and len(path) >= 3:
            return " · ".join((f"Bar {path[2]}", *path[3:]))
        return " · ".join(path)

    def walk(old: Any, new: Any, path: tuple[str, ...]) -> None:
        if old == new or path in handled:
            return
        if isinstance(old, dict) and isinstance(new, dict):
            for key in sorted(old.keys() | new.keys()):
                walk(old.get(key, missing), new.get(key, missing), (*path, key))
            return
        # Match widgets by ID so reordering does not look like settings edits.
        if path[:2] == ("bar", "layout") and len(path) == 3 and isinstance(old, list) and isinstance(new, list):
            old_widgets = [{"id": w} if isinstance(w, str) else w for w in old]
            new_widgets = [{"id": w} if isinstance(w, str) else w for w in new]
            if all(isinstance(w, dict) and isinstance(w.get("id"), str) for w in old_widgets + new_widgets):
                old_ids = [w["id"] for w in old_widgets]
                new_ids = [w["id"] for w in new_widgets]
                if len(set(old_ids)) == len(old_ids) and len(set(new_ids)) == len(new_ids):
                    # Slots that appear or disappear are the row's effect line.
                    # Listing every id that stayed put buries them, so only a
                    # pure reorder is described here.
                    if old_ids != new_ids and set(old_ids) == set(new_ids):
                        changes.append(f"{label_for(path)}: order changed")
                    old_by_id = {w["id"]: w for w in old_widgets}
                    for widget in new_widgets:
                        widget_id = widget["id"]
                        if widget_id in old_by_id:
                            walk(old_by_id[widget_id], widget, (*path, widget_id))
                    return
        changes.append(format_setting_change(label_for(path), value_text(old), value_text(new), status))

    walk(before, after, ())
    return changes


def parse_lua_simple_vars(text: str) -> dict[str, str]:
    vals: dict[str, str] = {}
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("--"):
            continue
        if " --" in line:
            line = line.split(" --", 1)[0]
        for m in re.finditer(r'(\w+)\s*=\s*("[^"]*"|\'[^\']*\'|[^\s,;{}]+)', line):
            vals[m.group(1)] = m.group(2).strip("\"'")
    return vals


def parse_terminal_font_settings(rel: str, text: str) -> tuple[str | None, str | None]:
    font_size: str | None = None
    font_family: str | None = None
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("#"):
            continue
        if "ghostty" in rel:
            m_sz = re.search(r"font-size\s*=\s*([0-9.]+)", line)
            m_fam = re.search(r"font-family\s*=\s*[\"']?([^\"'\n#]+)[\"']?", line)
            if m_sz:
                font_size = m_sz.group(1)
            if m_fam:
                font_family = m_fam.group(1).strip()
        elif "alacritty" in rel:
            m_sz = re.search(r"size\s*=\s*([0-9.]+)", line)
            m_fam = re.search(r"family\s*=\s*[\"']?([^\"'\n#]+)[\"']?", line)
            if m_sz:
                font_size = m_sz.group(1)
            if m_fam:
                font_family = m_fam.group(1).strip()
        elif "kitty" in rel:
            m_sz = re.search(r"^font_size\s+([0-9.]+)", line)
            m_fam = re.search(r"^font_family\s+([^\n#]+)", line)
            if m_sz:
                font_size = m_sz.group(1)
            if m_fam:
                font_family = m_fam.group(1).strip()
        elif "foot" in rel:
            m = re.search(r"^font\s*=\s*([^:\n#]+)(?::size=([0-9.]+))?", line)
            if m:
                font_family = m.group(1).strip()
                if m.group(2):
                    font_size = m.group(2)
    return font_size, font_family


def summarize_file_diff(
    rel: str,
    local_path: Path,
    repo_path: Path,
    status: str,
    local_within: Path | None = None,
    repo_within: Path | None = None,
) -> tuple[str, list[str]]:
    """Generate human-readable semantic summary and change pills for config diffs."""
    try:
        import difflib
    except Exception:
        return ("", [])

    if file_too_large(local_path) or file_too_large(repo_path):
        return ("", [])

    local_text = read_text(local_path, within=local_within) if local_path.is_file() else ""
    repo_text = read_text(repo_path, within=repo_within) if repo_path.is_file() else ""

    if not local_text and not repo_text:
        return ("", [])

    changes: list[str] = []

    # 1. omarchy/shell.json
    if rel == "omarchy/shell.json":
        try:
            loc = json.loads(local_text) if local_text.strip() else {}
        except Exception:
            loc = {}
        try:
            rep = json.loads(repo_text) if repo_text.strip() else {}
        except Exception:
            rep = {}

        loc = loc if isinstance(loc, dict) else {}
        rep = rep if isinstance(rep, dict) else {}
        before, after = (rep, loc) if status in {"local", "added-local"} else (loc, rep)

        # Bar position
        b_pos = (before.get("bar") or {}).get("position")
        a_pos = (after.get("bar") or {}).get("position")
        if b_pos != a_pos and (b_pos or a_pos):
            changes.append(format_setting_change("Dock Bar", b_pos or "top", a_pos or "top", status))

        # Bar background: none, glassy, or opaque. Older files say transparent
        # true/false instead, so compare the resolved value rather than the key.
        b_bg = shell_bar_background(before)
        a_bg = shell_bar_background(after)
        if b_bg != a_bg:
            changes.append(format_setting_change("Bar background", b_bg, a_bg, status))

        # Idle lock
        b_lock = (before.get("idle") or {}).get("lock")
        a_lock = (after.get("idle") or {}).get("lock")
        if b_lock != a_lock and (b_lock is not None or a_lock is not None):
            changes.append(format_setting_change("Idle Lock", format_change_duration(b_lock), format_change_duration(a_lock), status))

        # Screensaver
        b_ss = (before.get("idle") or {}).get("screensaver")
        a_ss = (after.get("idle") or {}).get("screensaver")
        if b_ss != a_ss and (b_ss is not None or a_ss is not None):
            changes.append(format_setting_change("Screensaver", format_change_duration(b_ss), format_change_duration(a_ss), status))

        # Widgets
        b_w = extract_shell_widgets(before)
        a_w = extract_shell_widgets(after)
        added = a_w - b_w
        removed = b_w - a_w
        if added:
            top_added = sorted(added)[:2]
            s = ", ".join("+" + w.split(".")[-1] for w in top_added)
            if len(added) > 2:
                s += f" (+{len(added)-2} more)"
            changes.append(s)
        if removed:
            top_removed = sorted(removed)[:2]
            s = ", ".join("-" + w.split(".")[-1] for w in top_removed)
            if len(removed) > 2:
                s += f" (-{len(removed)-2} more)"
            changes.append(s)

        changes.extend(extra_shell_changes(before, after, status))

    elif rel == THEME_REL:
        local_name = theme_display_name(read_theme_slug(local_path, within=local_within)) or None
        repo_name = theme_display_name(read_theme_slug(repo_path, within=repo_within)) or None
        if local_name != repo_name:
            old_name, new_name = (repo_name, local_name) if status in {"local", "added-local"} else (local_name, repo_name)
            changes.append(format_setting_change("Theme", old_name, new_name, status))

    # 2. omarchy/shell.toml
    elif rel == "omarchy/shell.toml":
        m_loc = re.search(r"base-size\s*=\s*([0-9.]+)", local_text)
        m_rep = re.search(r"base-size\s*=\s*([0-9.]+)", repo_text)
        loc_sz = m_loc.group(1) if m_loc else None
        rep_sz = m_rep.group(1) if m_rep else None
        if loc_sz != rep_sz:
            b_sz, a_sz = (rep_sz, loc_sz) if status in {"local", "added-local"} else (loc_sz, rep_sz)
            old_str = f"{b_sz}px" if b_sz else None
            new_str = f"{a_sz}px" if a_sz else None
            changes.append(format_setting_change("Font base-size", old_str, new_str, status))

    # 3. Terminal configs
    elif rel.startswith("terminals/"):
        loc_sz, loc_fam = parse_terminal_font_settings(rel, local_text)
        rep_sz, rep_fam = parse_terminal_font_settings(rel, repo_text)
        if loc_sz != rep_sz and (loc_sz or rep_sz):
            b_sz, a_sz = (rep_sz, loc_sz) if status in {"local", "added-local"} else (loc_sz, rep_sz)
            changes.append(format_setting_change("Font size", b_sz, a_sz, status))
        if loc_fam != rep_fam and (loc_fam or rep_fam):
            b_f, a_f = (rep_fam, loc_fam) if status in {"local", "added-local"} else (loc_fam, rep_fam)
            changes.append(format_setting_change("Font", b_f, a_f, status))

    # 4. hypr/looknfeel.lua
    elif rel == "hypr/looknfeel.lua":
        loc_v = parse_lua_simple_vars(local_text)
        rep_v = parse_lua_simple_vars(repo_text)
        before_v, after_v = (rep_v, loc_v) if status in {"local", "added-local"} else (loc_v, rep_v)

        b_in = before_v.get("gaps_in")
        a_in = after_v.get("gaps_in")
        b_out = before_v.get("gaps_out")
        a_out = after_v.get("gaps_out")
        if (b_in != a_in or b_out != a_out) and (b_in or a_in or b_out or a_out):
            changes.append(format_setting_change("Gaps", f"{b_in or 0}/{b_out or 0}", f"{a_in or 0}/{a_out or 0}", status))

        b_b = before_v.get("border_size")
        a_b = after_v.get("border_size")
        if b_b != a_b and (b_b or a_b):
            changes.append(format_setting_change("Border", f"{b_b or 0}px", f"{a_b or 0}px", status))

        b_r = before_v.get("rounding")
        a_r = after_v.get("rounding")
        if b_r != a_r and (b_r or a_r):
            changes.append(format_setting_change("Corners", f"{b_r or 0}px", f"{a_r or 0}px", status))

        b_l = before_v.get("layout")
        a_l = after_v.get("layout")
        if b_l != a_l and (b_l or a_l):
            changes.append(format_setting_change("Layout", b_l or "default", a_l or "default", status))

    # 5. hypr/input.lua
    elif rel == "hypr/input.lua":
        loc_v = parse_lua_simple_vars(local_text)
        rep_v = parse_lua_simple_vars(repo_text)
        before_v, after_v = (rep_v, loc_v) if status in {"local", "added-local"} else (loc_v, rep_v)

        b_kb = before_v.get("kb_layout")
        a_kb = after_v.get("kb_layout")
        if b_kb != a_kb and (b_kb or a_kb):
            changes.append(format_setting_change("Keyboard", b_kb or "us", a_kb or "us", status))

        b_tap = before_v.get("tap_to_click")
        a_tap = after_v.get("tap_to_click")
        if b_tap != a_tap and (b_tap or a_tap):
            changes.append(format_setting_change("Tap-to-click", "on" if b_tap == "true" else "off", "on" if a_tap == "true" else "off", status))

        b_nat = before_v.get("natural_scroll")
        a_nat = after_v.get("natural_scroll")
        if b_nat != a_nat and (b_nat or a_nat):
            changes.append(format_setting_change("Natural scroll", "on" if b_nat == "true" else "off", "on" if a_nat == "true" else "off", status))

        b_sens = before_v.get("sensitivity")
        a_sens = after_v.get("sensitivity")
        if b_sens != a_sens and (b_sens or a_sens):
            changes.append(format_setting_change("Sensitivity", b_sens or "0", a_sens or "0", status))

    # 6. hypr/hyprsunset.conf
    elif rel == "hypr/hyprsunset.conf":
        m_loc = re.search(r"temperature\s*=\s*(\d+)", local_text)
        m_rep = re.search(r"temperature\s*=\s*(\d+)", repo_text)
        loc_t = m_loc.group(1) if m_loc else None
        rep_t = m_rep.group(1) if m_rep else None
        if loc_t != rep_t and (loc_t or rep_t):
            b_t, a_t = (rep_t, loc_t) if status in {"local", "added-local"} else (loc_t, rep_t)
            changes.append(format_setting_change("Night light", f"{b_t}K" if b_t else "off", f"{a_t}K" if a_t else "off", status))

    # 7. hypr/autostart.lua
    elif rel == "hypr/autostart.lua":
        loc_cmds = set(re.findall(r'o\.launch_on_start\(\s*"([^"]+)"\s*\)', local_text))
        rep_cmds = set(re.findall(r'o\.launch_on_start\(\s*"([^"]+)"\s*\)', repo_text))
        before_c, after_c = (rep_cmds, loc_cmds) if status in {"local", "added-local"} else (loc_cmds, rep_cmds)
        added_c = [c.split()[0] for c in sorted(after_c - before_c)]
        removed_c = [c.split()[0] for c in sorted(before_c - after_c)]
        if added_c:
            changes.append("+" + ", +".join(added_c[:2]))
        if removed_c:
            changes.append("-" + ", -".join(removed_c[:2]))

    before_text, after_text = (repo_text, local_text) if status in {"local", "added-local"} else (local_text, repo_text)
    line_diff = difflib.SequenceMatcher(None, before_text.splitlines(), after_text.splitlines()).get_opcodes()
    added_n = sum(j2 - j1 for tag, i1, i2, j1, j2 in line_diff if tag in {"insert", "replace"})
    removed_n = sum(i2 - i1 for tag, i1, i2, j1, j2 in line_diff if tag in {"delete", "replace"})
    line_summary = f"+{added_n}, -{removed_n} lines" if added_n or removed_n else ""

    # Fallback diff if no specific keys matched
    if not changes:
        if status in {"added-repo", "added-local"}:
            lines = (local_text if status == "added-local" else repo_text).splitlines()
            changes.append(f"New file ({len(lines)} lines)")
        else:
            if line_summary:
                changes.append(line_summary)

    summary_text = " · ".join(changes) if changes else summary_for(rel)
    if rel in {THEME_REL, "omarchy/shell.json"} and line_summary and line_summary not in changes:
        summary_text += " · " + line_summary
    return (summary_text, changes)


def strip_lua_comments(text: str) -> str:
    lines = []
    for line in text.splitlines():
        if line.strip().startswith("--"):
            continue
        lines.append(line)
    return "\n".join(lines)


def _erase_lua_strings(expr: str) -> str:
    out: list[str] = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch in "\"'":
            quote = ch
            j = i + 1
            while j < n:
                if expr[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if expr[j] == quote:
                    j += 1
                    break
                j += 1
            out.append(" " * (j - i))
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _erase_lua_tables(expr: str) -> str:
    chars = list(_erase_lua_strings(expr))
    depth = 0
    start = -1
    for i, ch in enumerate(chars):
        if ch == "{":
            if depth == 0:
                start = i
            depth += 1
        elif ch == "}" and depth:
            depth -= 1
            if depth == 0 and start >= 0:
                for k in range(start, i + 1):
                    chars[k] = " "
                start = -1
    return "".join(chars)


def _strip_trailing_lua_comment(expr: str) -> str:
    masked = _erase_lua_strings(expr)
    idx = masked.find("--")
    if idx >= 0:
        return expr[:idx].rstrip()
    return expr.rstrip()


def _lua_ident_chains(expr: str) -> list[str]:
    return [m.group(1) for m in LUA_CHAIN_RE.finditer(_erase_lua_tables(expr))]


def lua_expr_is_portable(expr: str) -> bool:
    if not expr.strip():
        return False
    for chain in _lua_ident_chains(expr):
        if chain.split(".", 1)[0] not in SAFE_LUA_ROOTS:
            return False
    return True


def _replace_lua_idents(expr: str, mapping: dict[str, str]) -> str:
    if not mapping:
        return expr
    out: list[str] = []
    i = 0
    n = len(expr)
    while i < n:
        ch = expr[i]
        if ch in "\"'":
            quote = ch
            j = i + 1
            while j < n:
                if expr[j] == "\\" and j + 1 < n:
                    j += 2
                    continue
                if expr[j] == quote:
                    j += 1
                    break
                j += 1
            out.append(expr[i:j])
            i = j
            continue
        match = LUA_IDENT_RE.match(expr, i)
        if match:
            name = match.group(0)
            out.append(f"({mapping[name]})" if name in mapping else name)
            i = match.end()
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def extract_portable_locals(text: str) -> tuple[dict[str, str], set[str]]:
    """One-line `local name = <portable expr>` bindings, in definition order."""
    portable: dict[str, str] = {}
    names: set[str] = set()
    for line in text.splitlines():
        if line.strip().startswith("--"):
            continue
        fn = LUA_LOCAL_FUNCTION_RE.match(line)
        if fn:
            names.add(fn.group(1))
            continue
        assign = LUA_LOCAL_ASSIGN_RE.match(line)
        if assign:
            name = assign.group(1)
            names.add(name)
            expr = _strip_trailing_lua_comment(assign.group(2).strip())
            rewritten = _replace_lua_idents(expr, portable)
            if lua_expr_is_portable(rewritten):
                portable[name] = rewritten
            continue
        named = LUA_LOCAL_NAME_RE.match(line)
        if named:
            names.add(named.group(1))
    return portable, names


def _extract_lua_arg(text: str, start: int) -> tuple[str, int, int] | None:
    i = start
    n = len(text)
    while i < n and text[i] in " \t":
        i += 1
    if i >= n:
        return None
    begin = i
    depth = 0
    quote: str | None = None
    escape = False
    while i < n:
        ch = text[i]
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = None
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            i += 1
            continue
        if ch in "([{":
            depth += 1
            i += 1
            continue
        if ch in ")]}":
            if depth == 0:
                break
            depth -= 1
            i += 1
            continue
        if ch == "," and depth == 0:
            break
        i += 1
    expr = text[begin:i].rstrip()
    if not expr:
        return None
    return expr, begin, begin + len(expr)


def bind_command_span(line: str, bind: re.Match[str]) -> tuple[str, int, int] | None:
    i = bind.end()
    n = len(line)
    while i < n and line[i] in " \t":
        i += 1
    if i >= n or line[i] != ",":
        return None
    return _extract_lua_arg(line, i + 1)


def bind_command_text(line: str) -> str:
    bind = BIND_RE.search(line)
    if not bind:
        return ""
    span = bind_command_span(line, bind)
    return span[0] if span else ""


def bind_portability(
    command: str, portable_locals: dict[str, str], local_names: set[str]
) -> tuple[bool, str, str, list[str], list[str]]:
    rewritten = _replace_lua_idents(command, portable_locals)
    leftover = {
        chain.split(".", 1)[0]
        for chain in _lua_ident_chains(rewritten)
        if chain.split(".", 1)[0] not in SAFE_LUA_ROOTS
    }
    if not leftover:
        return True, rewritten, "", [], []
    local_dependencies = sorted(leftover & local_names)
    undefined_dependencies = sorted(leftover - local_names)
    if undefined_dependencies:
        return False, command, "command is not self-contained", local_dependencies, undefined_dependencies
    return False, command, "references a local defined elsewhere in the file", local_dependencies, []


def shortcut_entry_portable_to(entry: dict[str, Any], destination_local_names: set[str]) -> bool:
    """Whether a bind can load after being cherry-picked into a destination.

    A command that calls a file-local helper is not standalone, but it is safe
    to copy when the destination already declares every helper it references.
    """
    if entry.get("portable", True):
        return True
    if entry.get("undefined_dependencies"):
        return False
    dependencies = set(entry.get("local_dependencies") or [])
    return bool(dependencies) and dependencies <= destination_local_names


def parse_shortcuts(text: str) -> list[dict[str, str]]:
    return [
        {"keys": e["keys"], "label": e["label"], "kind": e["kind"]}
        for e in extract_bind_statements(text)
    ]


def extract_bind_statements(text: str) -> list[dict[str, Any]]:
    """One-line o.bind / o.rebind / hl.unbind entries. Last key occurrence wins.

    Omarchy rebinds a default with `hl.unbind` then `o.bind` for the same key.
    Hyprland executes in order, so the later statement is the effective shortcut.
    """
    portable_locals, local_names = extract_portable_locals(text)
    by_key: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    for index, line in enumerate(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("--"):
            continue
        bind = BIND_RE.search(line)
        unbind = UNBIND_RE.search(line) if not bind else None
        if bind:
            keys = bind.group(1).strip()
            label = (bind.group(2) or "").strip() or "Custom binding"
            kind = "bind"
        elif unbind:
            keys = unbind.group(1).strip()
            label = "Unbound default"
            kind = "unbind"
        else:
            continue
        raw = line.rstrip("\n")
        sync_raw = raw
        portable = True
        skip_reason = ""
        if bind:
            span = bind_command_span(line, bind)
            if span:
                command, start, end = span
                portable, rewritten, skip_reason, local_dependencies, undefined_dependencies = bind_portability(
                    command, portable_locals, local_names
                )
                if portable and rewritten != command:
                    sync_raw = (line[:start] + rewritten + line[end:]).rstrip("\n")
            else:
                local_dependencies = []
                undefined_dependencies = []
        else:
            local_dependencies = []
            undefined_dependencies = []
        previous = by_key.get(keys)
        if previous is None:
            order.append(keys)
        by_key[keys] = {
            "keys": keys,
            "label": label,
            "kind": kind,
            "line": index,
            # Every statement for this key (an unbind before its bind), so a
            # removal takes the whole pair out.
            "lines": (previous["lines"] if previous else []) + [index],
            "raw": raw,
            "sync_raw": sync_raw,
            "portable": portable,
            "skip_reason": skip_reason,
            "local_dependencies": local_dependencies,
            "undefined_dependencies": undefined_dependencies,
        }
    return [by_key[key] for key in order]


BINDINGS_REL = "hypr/bindings.lua"
# How far back the clone's history is searched for the bindings.lua this
# machine last synced, for state saved before shortcut baselines existed.
SHORTCUT_BASELINE_SEARCH = 50
# Hyprland's `code:N` is the X keycode (evdev + 8), named here by the key it
# types on a US layout. Omarchy resolves binds against the first, Latin layout,
# so `SUPER + code:54` and `SUPER + C` are one press, and Hyprland runs both.
KEYCODE_KEYS = {
    **{10 + i: key for i, key in enumerate("1234567890")},
    **{24 + i: key for i, key in enumerate("QWERTYUIOP")},
    **{38 + i: key for i, key in enumerate("ASDFGHJKL")},
    **{52 + i: key for i, key in enumerate("ZXCVBNM")},
}
MODIFIER_ALIASES = {"CONTROL": "CTRL", "MOD1": "ALT", "MOD4": "SUPER", "WIN": "SUPER", "LOGO": "SUPER"}
KEYCODE_RE = re.compile(r"code:(\d+)", re.IGNORECASE)


def shortcut_forms(entry: dict[str, Any]) -> list[str]:
    """The texts a statement matches by: as written, and with path locals inlined."""
    raw = str(entry.get("raw") or "").strip()
    sync = str(entry.get("sync_raw") or raw).strip()
    return [raw] if sync == raw else [raw, sync]


def shortcut_sides_match(a: dict[str, Any] | None, b: dict[str, Any] | None) -> bool:
    if a is None or b is None:
        return a is None and b is None
    return bool(set(shortcut_forms(a)) & set(shortcut_forms(b)))


def shortcut_base(baseline: dict[str, Any] | None, keys: str) -> tuple[bool, list[str] | None]:
    """(known, forms) for one key. forms is None when the key was on neither side.

    A key missing from a saved baseline was absent on both sides. A key stored
    as null had the two sides disagree when the baseline was taken, so its base
    is unknown, as is every key when there is no baseline at all.
    """
    if baseline is None:
        return False, None
    if keys not in baseline:
        return True, None
    forms = baseline[keys]
    if not isinstance(forms, list):
        return False, None
    return True, [str(f) for f in forms]


def shortcut_at_base(entry: dict[str, Any] | None, forms: list[str] | None) -> bool:
    if entry is None or forms is None:
        return entry is None and forms is None
    return bool(set(shortcut_forms(entry)) & set(forms))


def shortcut_baseline_from_text(text: str) -> dict[str, list[str] | None]:
    return {e["keys"]: shortcut_forms(e) for e in extract_bind_statements(text)}


def next_shortcut_baseline(
    local_text: str, repo_text: str, previous: dict[str, Any] | None
) -> dict[str, list[str] | None]:
    """Where both sides agree on a shortcut, that is its new merge base.

    Everywhere else the old base stands, so a row left unticked keeps its
    direction: a bind deleted here stays an outgoing removal instead of
    turning into an incoming addition.
    """
    local_map = {e["keys"]: e for e in extract_bind_statements(local_text)}
    repo_map = {e["keys"]: e for e in extract_bind_statements(repo_text)}
    out: dict[str, list[str] | None] = {}
    for keys in set(local_map) | set(repo_map) | set(previous or {}):
        local_e = local_map.get(keys)
        repo_e = repo_map.get(keys)
        if shortcut_sides_match(local_e, repo_e):
            if local_e is not None and repo_e is not None:
                out[keys] = sorted(set(shortcut_forms(local_e)) | set(shortcut_forms(repo_e)))
            continue
        known, forms = shortcut_base(previous, keys)
        if not known:
            out[keys] = None
        elif forms is not None:
            out[keys] = forms
    return out


def synced_version(repo: Path, rel: str, stored_hash: str | None) -> bytes | None:
    """The file as this machine last synced it: the merge base for its edits.

    The stored hash names that version. Every sync either took the repo's
    file or published this one, so the clone's history has it.
    """
    if not stored_hash or not (repo / ".git").exists():
        return None
    commits = git_out(repo, "rev-list", "-n", str(SHORTCUT_BASELINE_SEARCH), "HEAD", "--", rel).split()
    if not commits:
        return None
    result = run_git(repo, ["cat-file", "--batch"], input="".join(f"{c}:{rel}\n" for c in commits))
    if result.returncode != 0:
        return None
    # Blob sizes are bytes. git's output was UTF-8, so re-encoding is lossless
    # for every file that could ever have matched the stored hash.
    data = (result.stdout or "").encode("utf-8")
    pos = 0
    while pos < len(data):
        end = data.find(b"\n", pos)
        if end < 0:
            break
        header = data[pos:end].split()
        pos = end + 1
        if len(header) != 3 or header[1] != b"blob":
            continue
        try:
            size = int(header[2])
        except ValueError:
            return None
        blob = data[pos : pos + size]
        pos += size + 1
        if file_hash_bytes(rel, blob) == stored_hash:
            return blob
    return None


def recover_shortcut_baseline(repo: Path, stored_hash: str | None) -> dict[str, list[str] | None] | None:
    """Rebuild the shortcut merge base for state saved before it was tracked."""
    base = synced_version(repo, BINDINGS_REL, stored_hash)
    if base is None:
        return None
    return shortcut_baseline_from_text(base.decode("utf-8", errors="replace"))


_MISSING = object()


def merge_json_values(base: Any, local: Any, repo: Any, path: str, overlaps: list[str]) -> Any:
    """Three-way merge of parsed JSON, key by key.

    Where both sides changed the same value differently, keep this machine's
    and record the key path in overlaps.
    """
    if local == repo:
        return local
    if local == base:
        return repo
    if repo == base:
        return local
    if isinstance(local, dict) and isinstance(repo, dict):
        base_dict = base if isinstance(base, dict) else {}
        out: dict[str, Any] = {}
        for key in list(local) + [k for k in repo if k not in local]:
            value = merge_json_values(
                base_dict.get(key, _MISSING),
                local.get(key, _MISSING),
                repo.get(key, _MISSING),
                f"{path}.{key}" if path else key,
                overlaps,
            )
            if value is not _MISSING:
                out[key] = value
        return out
    overlaps.append(path or "(whole file)")
    return local


def merge_text(ctx: Context, base: bytes, local: bytes, repo: bytes) -> tuple[bytes, int] | None:
    """Line merge with git. Overlapping hunks keep this machine's lines."""
    if any(b"\0" in data or len(data) > MAX_TEXT_FILE_BYTES for data in (base, local, repo)):
        return None
    ctx.state_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=ctx.state_dir, prefix=".merge-") as tmp:
        names = []
        for name, data in (("local", local), ("base", base), ("repo", repo)):
            path = Path(tmp) / name
            path.write_bytes(data)
            names.append(str(path))
        plain = run_git(None, ["merge-file", "-p", *names])
        # Exit status is the number of overlapping hunks; above 127 is an error.
        if not 0 <= plain.returncode <= 127:
            return None
        if plain.returncode == 0:
            return plain.stdout.encode("utf-8"), 0
        ours = run_git(None, ["merge-file", "-p", "--ours", *names])
        if ours.returncode != 0:
            return None
        return ours.stdout.encode("utf-8"), plain.returncode


def merge_versions(ctx: Context, rel: str, base: bytes, local: bytes, repo: bytes) -> tuple[bytes, list[str]] | None:
    """(merged, overlaps), or None when the file cannot be merged."""
    if rel == SHELL_REL:
        try:
            parsed = [json.loads(data.decode("utf-8")) for data in (base, local, repo)]
        except (UnicodeDecodeError, ValueError):
            return None
        if not all(isinstance(p, dict) for p in parsed):
            return None
        base_data, local_data, repo_data = (canonical_shell_data(p) for p in parsed)
        overlaps: list[str] = []
        merged = merge_json_values(base_data, local_data, repo_data, "", overlaps)
        return (json.dumps(merged, indent=2, ensure_ascii=False) + "\n").encode("utf-8"), overlaps
    result = merge_text(ctx, base, local, repo)
    if result is None:
        return None
    merged_text, hunks = result
    return merged_text, [f"{hunks} overlapping edit{'s' if hunks != 1 else ''}"] if hunks else []


def is_mergeable_path(item: dict[str, Any]) -> bool:
    """Plain config files. Shortcuts, themes, and code bundles merge their own way."""
    rel = item["path"]
    return (
        bool(item.get("portable", True))
        and rel != BINDINGS_REL
        and item.get("group") != "theme"
        and not is_bundled_path(rel)
        and not is_executable_payload(rel)
        and bool(item.get("local_exists"))
        and bool(item.get("repo_exists"))
    )


def plan_merge(ctx: Context, repo: Path, item: dict[str, Any], stored_hash: str | None) -> dict[str, Any] | None:
    """How a file both sides edited combines, measured against the last sync."""
    rel = item["path"]
    base = synced_version(repo, rel, stored_hash)
    if base is None:
        return None
    local = read_bytes_bound(Path(item["local_path"]), within=ctx.home)
    remote = read_bytes_bound(Path(item["repo_path"]), within=repo)
    if local is None or remote is None:
        return None
    result = merge_versions(ctx, rel, base, local, remote)
    if result is None:
        return None
    merged, overlaps = result
    merged_hash = file_hash_bytes(rel, merged)
    return {
        "merged": merged,
        "overlaps": overlaps,
        "same_as_local": merged_hash == item.get("local_hash"),
        "same_as_repo": merged_hash == item.get("repo_hash"),
    }


def current_shortcut_baseline(repo: Path, state: dict[str, Any]) -> dict[str, list[str] | None] | None:
    saved = state.get("shortcut_baseline")
    if isinstance(saved, dict):
        return {
            str(keys): [str(f) for f in forms] if isinstance(forms, list) else None
            for keys, forms in saved.items()
        }
    return recover_shortcut_baseline(repo, (state.get("file_hashes") or {}).get(BINDINGS_REL))


def omarchy_default_bindings_text(ctx: Context) -> str:
    """Omarchy's own bindings, which run before hypr/bindings.lua."""
    if ctx.omarchy_root is None:
        return ""
    folder = ctx.omarchy_root / "default" / "hypr" / "bindings"
    try:
        paths = sorted(p for p in folder.glob("*.lua") if p.is_file())
    except OSError:
        return ""
    return "\n".join(read_text(p, within=ctx.omarchy_root) for p in paths)


def bind_chord(keys: str) -> tuple[frozenset[str], str]:
    parts = [p.strip().upper() for p in keys.split("+") if p.strip()]
    if not parts:
        return frozenset(), ""
    return frozenset(MODIFIER_ALIASES.get(p, p) for p in parts[:-1]), parts[-1]


def keycode_alias(keys: str) -> str | None:
    """`SUPER + code:54` -> `SUPER + C`: the bind it fires alongside."""
    head, _, last = keys.rpartition("+")
    match = KEYCODE_RE.fullmatch(last.strip())
    name = KEYCODE_KEYS.get(int(match.group(1))) if match else None
    if not name:
        return None
    return f"{head.strip()} + {name}" if head.strip() else name


def keycode_twins(entries: dict[str, dict[str, Any]]) -> dict[tuple[frozenset[str], str], str]:
    """Chord a keycode bind stands in for -> that bind's keys."""
    twins: dict[tuple[frozenset[str], str], str] = {}
    for keys, entry in entries.items():
        alias = keycode_alias(keys) if entry["kind"] == "bind" else None
        if alias:
            twins[bind_chord(alias)] = keys
    return twins


def bound_chords(*texts: str) -> set[tuple[frozenset[str], str]]:
    """Chords still bound after running each file in order."""
    bound: set[tuple[frozenset[str], str]] = set()
    for text in texts:
        for entry in extract_bind_statements(text):
            chord = bind_chord(entry["keys"])
            if entry["kind"] == "unbind":
                bound.discard(chord)
            else:
                bound.add(chord)
    return bound


def _lua_line_balanced(line: str) -> bool:
    """True when a statement closes every bracket it opens on this one line."""
    depth = 0
    quote: str | None = None
    escape = False
    for i, ch in enumerate(line):
        if quote:
            if escape:
                escape = False
            elif ch == "\\":
                escape = True
            elif ch == quote:
                quote = None
        elif ch in "\"'":
            quote = ch
        elif line.startswith("--", i):
            break
        elif ch in "([{":
            depth += 1
        elif ch in ")]}":
            depth -= 1
            if depth < 0:
                return False
    return depth == 0 and quote is None


def shortcut_lines_removable(lines: list[str], entry: dict[str, Any]) -> bool:
    """A bind whose body continues on later lines is never deleted line by line."""
    indexes = entry.get("lines") or [entry["line"]]
    return all(0 <= i < len(lines) and _lua_line_balanced(lines[i]) for i in indexes)


def shortcut_diff(
    local_path: Path,
    repo_path: Path,
    stored_hash: str | None = None,
    local_within: Path | None = None,
    repo_within: Path | None = None,
    baseline: dict[str, Any] | None = None,
    defaults_text: str = "",
) -> list[dict[str, Any]]:
    """Per-shortcut drift between this machine and the repo.

    With a baseline (the shortcuts both sides last agreed on) this is a
    three-way merge: a bind deleted here is an outgoing removal, not an
    incoming addition, and a bind deleted in the repo is an incoming removal.
    Keys with no known base fall back to the two-way comparison.
    """
    local_text = read_text(local_path, within=local_within) if local_path.is_file() else ""
    repo_text = read_text(repo_path, within=repo_within) if repo_path.is_file() else ""
    local_map = {e["keys"]: e for e in extract_bind_statements(local_text)}
    repo_map = {e["keys"]: e for e in extract_bind_statements(repo_text)}
    _, local_names = extract_portable_locals(local_text)
    _, repo_names = extract_portable_locals(repo_text)
    local_file_hash = file_hash(local_path, BINDINGS_REL, within=local_within) if local_path.is_file() else None
    repo_file_hash = file_hash(repo_path, BINDINGS_REL, within=repo_within) if repo_path.is_file() else None
    local_at_baseline = bool(stored_hash) and local_file_hash == stored_hash
    repo_at_baseline = bool(stored_hash) and repo_file_hash == stored_hash
    bound = bound_chords(defaults_text, local_text) | bound_chords(defaults_text, repo_text)
    local_twins = keycode_twins(local_map)
    repo_twins = keycode_twins(repo_map)
    rows = []
    for keys in sorted(set(local_map) | set(repo_map)):
        local_e = local_map.get(keys)
        repo_e = repo_map.get(keys)
        if shortcut_sides_match(local_e, repo_e):
            continue
        local_raw = local_e["raw"] if local_e else ""
        repo_raw = repo_e["raw"] if repo_e else ""
        known, base_forms = shortcut_base(baseline, keys)
        if known:
            local_at_base = shortcut_at_base(local_e, base_forms)
            repo_at_base = shortcut_at_base(repo_e, base_forms)
            if local_at_base and not repo_at_base:
                status = "added-repo" if base_forms is None else "repo"
            elif repo_at_base and not local_at_base:
                status = "added-local" if base_forms is None else "local"
            else:
                status = "both"
            change = "added" if base_forms is None and status != "both" else "changed"
        elif local_e and not repo_e:
            status = "added-local"
            change = "added"
        elif repo_e and not local_e:
            status = "added-repo"
            change = "added"
        elif local_at_baseline and not repo_at_baseline:
            status = "repo"
            change = "changed"
        elif repo_at_baseline and not local_at_baseline:
            status = "local"
            change = "changed"
        elif stored_hash:
            status = "both"
            change = "changed"
        else:
            # No sync baseline yet: treat as incoming so Apply can cherry-pick
            # which repo binds land locally. Uncheck to keep the local bind.
            status = "repo"
            change = "changed"
        # The side being copied no longer has the bind: syncing deletes it.
        removal = (status == "repo" and repo_e is None) or (status == "local" and local_e is None)
        if removal:
            change = "removed"
        local_label = (local_e or {}).get("label") or ""
        repo_label = (repo_e or {}).get("label") or ""
        local_portable = shortcut_entry_portable_to(local_e, repo_names) if local_e else True
        repo_portable = shortcut_entry_portable_to(repo_e, local_names) if repo_e else True
        skip_reason = ""
        duplicate_of = ""
        moved_to = ""
        incoming = status in {"added-repo", "repo"}
        outgoing = status in {"added-local", "local"}
        source_e, dest_e = (repo_e, local_e) if incoming else (local_e, repo_e) if outgoing else (None, None)
        if source_e and source_e["kind"] == "bind":
            alias = keycode_alias(keys)
            if alias and bind_chord(alias) in bound:
                duplicate_of = alias
        if (incoming or outgoing) and dest_e and dest_e["kind"] == "bind" and (source_e is None or source_e["kind"] == "unbind"):
            # The other side dropped this key only because a keycode copy
            # (`code:N`) now does the job there. Taking the drop alone, without
            # that copy, leaves the destination with nothing on the key.
            twin = (repo_twins if incoming else local_twins).get(bind_chord(keys), "")
            dest_map = local_map if incoming else repo_map
            if twin and (dest_map.get(twin) or {}).get("kind") != "bind":
                moved_to = twin
        if status in {"added-repo", "repo"}:
            label = repo_label or local_label or keys
            skip_reason = str((repo_e or {}).get("skip_reason") or "") if not repo_portable else ""
            if skip_reason:
                detail = f"skipped — {skip_reason}"
            elif removal:
                detail = label
            else:
                detail = f"was: {local_label}" if change == "changed" and local_label else "new in repo"
        elif status in {"added-local", "local"}:
            label = local_label or repo_label or keys
            skip_reason = str((local_e or {}).get("skip_reason") or "") if not local_portable else ""
            if skip_reason:
                detail = f"skipped — {skip_reason}"
            elif removal:
                detail = label
            else:
                detail = f"repo has: {repo_label}" if change == "changed" and repo_label else "new on this machine"
        else:
            label = local_label or repo_label or keys
            skip_reason = str((local_e or {}).get("skip_reason") or (repo_e or {}).get("skip_reason") or "")
            detail = f"this machine: {local_label or 'removed'} · repo: {repo_label or 'removed'}"
            if skip_reason:
                detail += f" · skipped — {skip_reason}"
        if skip_reason:
            pass
        elif duplicate_of:
            detail = f"{label} · same key as {duplicate_of}, so one press runs both"
        elif moved_to:
            where = "the repo" if incoming else "this machine"
            verb = "drops" if removal else "unbinds"
            detail = f"{verb} {dest_e['label']} · {where} runs it from {moved_to} instead"
        elif not removal and source_e and dest_e and source_e["kind"] == "unbind" and dest_e["kind"] == "bind":
            detail = f"unbinds {dest_e['label']}"
        source_portable = (
            repo_portable if status in {"added-repo", "repo"} else local_portable if status in {"added-local", "local"} else (local_portable and repo_portable)
        )
        # Deletions and keycode copies that double-fire or strand a key are
        # never ticked for you.
        opt_in = removal or bool(duplicate_of) or bool(moved_to)
        rows.append(
            {
                "keys": keys,
                "label": label,
                "detail": detail,
                "change": change,
                "kind": (local_e or repo_e or {}).get("kind") or "bind",
                "status": status,
                "local_label": local_label,
                "repo_label": repo_label,
                "local_raw": local_raw,
                "repo_raw": repo_raw,
                "portable": source_portable,
                "local_portable": local_portable,
                "repo_portable": repo_portable,
                "skip_reason": skip_reason,
                "removal": removal,
                "duplicate_of": duplicate_of,
                "moved_to": moved_to,
                "default_apply": status in {"added-repo", "repo"} and repo_portable and not opt_in,
                "default_publish": status in {"added-local", "local"} and local_portable and not opt_in,
            }
        )
    return rows


def upsert_shortcut_lines(dest_text: str, source_entries: dict[str, dict[str, Any]], selected_keys: list[str]) -> str:
    dest_entries = {e["keys"]: e for e in extract_bind_statements(dest_text)}
    _, dest_local_names = extract_portable_locals(dest_text)
    lines = dest_text.splitlines(keepends=True)
    replacements: dict[int, str] = {}
    dropped: set[int] = set()
    append: list[str] = []
    for key in selected_keys:
        src = source_entries.get(key)
        dest = dest_entries.get(key)
        if src is None:
            # Gone from the source: take every statement for it out here too.
            if dest is not None and shortcut_lines_removable(lines, dest):
                dropped.update(dest.get("lines") or [dest["line"]])
            continue
        if not shortcut_entry_portable_to(src, dest_local_names):
            continue
        raw = str(src.get("sync_raw") or src["raw"]).rstrip("\n") + "\n"
        if dest is not None and 0 <= dest["line"] < len(lines):
            replacements[dest["line"]] = raw
        else:
            append.append(raw)
    out: list[str] = []
    for i, line in enumerate(lines):
        if i in dropped:
            continue
        out.append(replacements[i] if i in replacements else line)
    if append:
        body = "".join(out)
        if body and not body.endswith("\n"):
            out.append("\n")
        if "-- config-sync cherry-pick" not in body:
            out.append("\n-- config-sync cherry-pick\n")
        out.extend(append)
    return "".join(out)


def merge_shortcuts_file(
    dest: Path,
    source: Path,
    selected_keys: list[str],
    dest_within: Path | None = None,
    source_within: Path | None = None,
) -> bool:
    if not selected_keys:
        return False
    if file_too_large(source) or file_too_large(dest):
        # read_text() degrades oversized files to ""; merging on top of that
        # would silently replace the user's bindings. Refuse instead.
        raise SyncError("bindings.lua is too large to merge safely.")
    source_text = read_text(source, within=source_within) if (source.is_file() and not source.is_symlink() and not os.path.islink(source)) else ""
    source_entries = {e["keys"]: e for e in extract_bind_statements(source_text)}
    dest_text = read_text(dest, within=dest_within) if (dest.is_file() and not dest.is_symlink() and not os.path.islink(dest)) else ""
    merged = upsert_shortcut_lines(dest_text, source_entries, selected_keys)
    if merged == dest_text:
        return False
    atomic_write_text(dest, merged, mode=0o600, within=dest_within)
    return True


def filter_portable_shortcuts(
    source_text: str, keys: list[str], destination_text: str = ""
) -> tuple[list[str], list[dict[str, str]]]:
    entries = {e["keys"]: e for e in extract_bind_statements(source_text)}
    destination_entries = {e["keys"]: e for e in extract_bind_statements(destination_text)}
    destination_lines = destination_text.splitlines(keepends=True)
    _, destination_local_names = extract_portable_locals(destination_text)
    kept: list[str] = []
    skipped: list[dict[str, str]] = []
    for key in keys:
        entry = entries.get(key)
        removing = destination_entries.get(key) if entry is None else None
        if removing is not None:
            if shortcut_lines_removable(destination_lines, removing):
                kept.append(key)
            else:
                skipped.append({"keys": key, "reason": "spans several lines, so it is not removed automatically"})
            continue
        if entry and shortcut_entry_portable_to(entry, destination_local_names):
            kept.append(key)
        else:
            skipped.append(
                {
                    "keys": key,
                    "reason": str((entry or {}).get("skip_reason") or "not a portable binding"),
                }
            )
    return kept, skipped


def skipped_shortcut_note(skipped: list[dict[str, str]]) -> str:
    if not skipped:
        return ""
    n = len(skipped)
    reason = skipped[0].get("reason") or "not a portable binding"
    return f" Skipped {n} shortcut{'s' if n != 1 else ''} ({reason})."


def portable_shortcut_selection(
    source: Path,
    keys: list[str],
    source_within: Path | None = None,
    destination: Path | None = None,
    destination_within: Path | None = None,
) -> tuple[list[str], list[dict[str, str]]]:
    if not keys:
        return [], []
    text = read_text(source, within=source_within) if source.is_file() else ""
    destination_text = (
        read_text(destination, within=destination_within)
        if destination is not None and destination.is_file()
        else ""
    )
    return filter_portable_shortcuts(text, keys, destination_text)


def unloadable_bind_entries(text: str) -> list[dict[str, Any]]:
    """Binds that would abort Hyprland if the file is copied as a whole.

    A helper function defined in the same file is not cherry-pick portable, but
    the file still loads. An identifier with no definition does not.
    """
    return [
        e
        for e in extract_bind_statements(text)
        if not e.get("portable", True) and e.get("skip_reason") == "command is not self-contained"
    ]


def drop_unloadable_bindings_file(
    chosen: list[dict[str, Any]],
    source: Path,
    source_within: Path | None,
    shortcut_keys: list[str],
    skipped_shortcuts: list[dict[str, str]],
    diff_shortcuts: list[dict[str, Any]],
    incoming_statuses: set[str],
    portable_flag: str,
) -> tuple[list[dict[str, Any]], list[str], list[dict[str, str]]]:
    """Refuse a whole-file bindings.lua copy that contains undefined names."""
    if not any(item.get("path") == "hypr/bindings.lua" for item in chosen):
        return chosen, shortcut_keys, skipped_shortcuts
    text = read_text(source, within=source_within) if source.is_file() else ""
    unloadable = unloadable_bind_entries(text)
    if not unloadable:
        return chosen, shortcut_keys, skipped_shortcuts
    chosen = [item for item in chosen if item.get("path") != "hypr/bindings.lua"]
    seen = {s["keys"] for s in skipped_shortcuts}
    for entry in unloadable:
        if entry["keys"] not in seen:
            skipped_shortcuts.append({"keys": entry["keys"], "reason": str(entry.get("skip_reason") or "not a portable binding")})
            seen.add(entry["keys"])
    if not shortcut_keys:
        shortcut_keys = [
            row["keys"]
            for row in diff_shortcuts
            if not row.get("hidden")
            and not row.get("removal")
            and row.get(portable_flag, True)
            and row.get("status") in incoming_statuses
        ]
    return chosen, shortcut_keys, skipped_shortcuts


def _rollup_statuses(statuses: list[str]) -> str | None:
    unique = set(s for s in statuses if s not in {"identical", "machine"})
    if not unique:
        return None
    if "both" in unique or ("local" in unique and "repo" in unique) or ("added-local" in unique and "added-repo" in unique):
        return "both"
    if unique <= {"local", "added-local"}:
        return "added-local" if "added-local" in unique else "local"
    if unique <= {"repo", "added-repo"}:
        return "added-repo" if "added-repo" in unique else "repo"
    return "differs"


def plugin_groups(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    groups: dict[str, dict[str, Any]] = {}
    for item in files:
        path = str(item.get("path") or "")
        if item.get("group") != "plugin" and not path.startswith("plugins/"):
            continue
        pid = plugin_id_from_path(item["path"])
        if not pid:
            continue
        g = groups.setdefault(
            pid,
            {
                "id": pid,
                "name": pid,
                "files": [],
                "statuses": [],
                "all_removals": True,
                "git_managed": bool(item.get("git_managed")),
            },
        )
        g["files"].append(item["path"])
        g["statuses"].append(item.get("status") or "identical")
        if item.get("status") not in {"identical", "machine"} and not item.get("removal"):
            g["all_removals"] = False
        if item.get("git_managed"):
            g["git_managed"] = True
    out = []
    for pid, g in sorted(groups.items()):
        if pid == PLUGIN_ID:
            continue
        statuses = [s for s in g["statuses"] if s not in {"identical", "machine"}]
        status = _rollup_statuses(g["statuses"])
        if not status:
            continue
        removal = bool(g["all_removals"])
        out.append(
            {
                "id": pid,
                "name": pid,
                "status": status,
                "removal": removal,
                "files": g["files"],
                "file_count": len(g["files"]),
                "changed_count": len(statuses),
                "git_managed": g["git_managed"],
                # Plugins carry executable code; incoming ones require explicit opt-in, never a default-checked Apply.
                "default_apply": False,
                "default_publish": status in {"local", "added-local", "differs", "both"} and not removal,
            }
        )
    return out


def file_bundles(files: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Group plugin trees, hook dirs, and similar folders into one checkbox each."""
    buckets: dict[str, dict[str, Any]] = {}

    def bucket_for(path: str) -> tuple[str, str, str] | None:
        parts = path.split("/")
        if path.startswith("plugins/") and len(parts) >= 2 and parts[1]:
            pid = parts[1]
            if pid == PLUGIN_ID:
                return None
            return "plugin:" + pid, "plugin", pid
        if path.startswith("omarchy/hooks/") and len(parts) >= 3:
            event = parts[2]
            return "hooks:" + event, "hooks", event.replace(".d", "")
        if path.startswith("omarchy/agents/"):
            return "agents", "agents", "Agent helpers"
        if path.startswith("omarchy/branding/"):
            return "branding", "branding", "Branding"
        if path.startswith("omarchy/extensions/"):
            return "extensions", "extensions", "Menu extensions"
        if path.startswith("bin/") and len(parts) >= 2:
            return "bin", "bin", "Helper scripts"
        return None

    for item in files:
        spec = bucket_for(item.get("path") or "")
        if not spec:
            continue
        bid, kind, title = spec
        b = buckets.setdefault(
            bid,
            {
                "id": bid,
                "kind": kind,
                "plugin_id": title if kind == "plugin" else "",
                "name": title,
                "files": [],
                "statuses": [],
                "all_removals": True,
            },
        )
        b["files"].append(item["path"])
        b["statuses"].append(item.get("status") or "identical")
        if item.get("status") not in {"identical", "machine"} and not item.get("removal"):
            b["all_removals"] = False

    out = []
    for bid, b in sorted(buckets.items()):
        status = _rollup_statuses(b["statuses"])
        if not status:
            continue
        changed = [s for s in b["statuses"] if s not in {"identical", "machine"}]
        n = len(changed)
        removal = bool(b["all_removals"])
        plural = "s" if n != 1 else ""
        if removal:
            where = "here" if status in {"local", "added-local"} else "in the repo"
            summary = f"Removed {where} · {n} file{plural}"
        elif b["kind"] == "plugin":
            if status == "added-repo":
                summary = f"New plugin · {n} file{'s' if n != 1 else ''}"
            elif status == "added-local":
                summary = f"New on this machine · {n} file{'s' if n != 1 else ''}"
            else:
                summary = f"Plugin updates · {n} file{'s' if n != 1 else ''}"
        elif b["kind"] == "hooks":
            summary = f"{n} hook file{'s' if n != 1 else ''}"
        else:
            summary = f"{n} file{'s' if n != 1 else ''}"
        out.append(
            {
                "id": b["id"],
                "kind": b["kind"],
                "plugin_id": b["plugin_id"],
                "name": b["name"],
                "summary": summary,
                "status": status,
                "removal": removal,
                "files": [p for p, s in zip(b["files"], b["statuses"]) if s not in {"identical", "machine"}],
                "changed_count": n,
                # Hooks/agents/branding/extensions/bin run code or steer an agent;
                # incoming bundles require explicit opt-in, never a default-checked Apply.
                "default_apply": False,
                "default_publish": status in {"local", "added-local", "differs"} and not removal,
            }
        )
    return out


def plugin_id_from_path(rel: str) -> str:
    if not rel.startswith("plugins/"):
        return ""
    parts = rel.split("/")
    return parts[1] if len(parts) > 1 else ""


def expand_plugin_paths(files: list[dict[str, Any]], plugin_ids: list[str], direction: str) -> set[str]:
    wanted = set(plugin_ids)
    out: set[str] = set()
    for item in files:
        pid = plugin_id_from_path(item["path"])
        if pid not in wanted:
            continue
        removal = bool(item.get("removal"))
        if direction == "apply" and (item.get("repo_exists") or (removal and item.get("status") == "repo")):
            out.add(item["path"])
        elif direction == "publish" and (item.get("local_exists") or (removal and item.get("status") == "local")):
            out.add(item["path"])
    return out


def expand_theme_paths(files: list[dict[str, Any]], direction: str) -> set[str]:
    out: set[str] = set()
    for item in files:
        if item.get("group") != "theme":
            continue
        if direction == "apply" and item.get("repo_exists"):
            # The theme checkbox must not smuggle runnable code onto the
            # machine; scripts inside a theme overlay need their own opt-in.
            if is_executable_payload(item["path"]):
                continue
            out.add(item["path"])
        elif direction == "publish" and item.get("local_exists"):
            out.add(item["path"])
    return out


def apply_omarchy_theme(slug: str, dry_run: bool) -> str:
    slug = (slug or "").strip()
    if dry_run or not slug:
        return ""
    if not re.match(r"^[a-zA-Z0-9_][a-zA-Z0-9._-]*$", slug) or slug.startswith("-"):
        return "Invalid theme slug"
    binary = shutil.which("omarchy")
    if not binary:
        return "omarchy CLI not found; theme name was copied but not applied"
    try:
        result = run_bounded([binary, "theme", "set", "--", slug], timeout=90)
    except subprocess.TimeoutExpired:
        return f"omarchy theme set {slug} timed out"
    if result.returncode != 0:
        err = (result.stderr or result.stdout or "failed").strip()
        return err or f"omarchy theme set {slug} failed"
    return "ok"


def inspect_repo(
    ctx: Context, repo: Path, prefer_local: bool = False, *,
    bin_names: set[str] | None = None, inventory: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    validation = validate_repo(repo)
    tree_root = ctx.home if prefer_local else repo
    hypr_root = ctx.config_hypr if prefer_local else repo / "hypr"
    omarchy_root = ctx.config_omarchy if prefer_local else repo / "omarchy"
    plugins_dir = ctx.config_plugins if prefer_local else repo / "plugins"
    shortcuts: list[dict[str, str]] = []
    bindings = hypr_root / "bindings.lua"
    if bindings.is_file():
        shortcuts = parse_shortcuts(read_text(bindings, within=tree_root))

    listed = {} if prefer_local else repo_plugin_list(repo)
    plugins = []
    seen_plugins: set[str] = set()
    if plugins_dir.is_dir():
        for child in sorted(plugins_dir.iterdir()):
            manifest_path = child / "manifest.json"
            if not child.is_dir() or not manifest_path.is_file():
                continue
            manifest = load_json(manifest_path, default={}, within=tree_root) or {}
            entry = listed.get(child.name) or {}
            seen_plugins.add(child.name)
            plugins.append(
                {
                    "id": manifest.get("id") or child.name,
                    "name": manifest.get("name") or child.name,
                    "version": entry.get("version") or manifest.get("version") or "",
                    "description": manifest.get("description") or "",
                    "kinds": manifest.get("kinds") or [],
                    "git": bool(entry) or is_git_plugin_dir(ctx.config_plugins / child.name),
                    "source": entry.get("source") or "",
                    "installed": (ctx.config_plugins / child.name).is_dir(),
                }
            )
    for pid, entry in sorted(listed.items()):
        if pid in seen_plugins:
            continue
        plugins.append(
            {
                "id": pid,
                "name": entry["name"],
                "version": entry["version"],
                "description": "",
                "kinds": [],
                "git": True,
                "source": entry["source"] or "",
                "installed": (ctx.config_plugins / pid).is_dir(),
            }
        )

    bar = {"position": "", "widgets": {"left": [], "center": [], "right": []}}
    idle = {}
    shell = load_json(omarchy_root / "shell.json", default={}, within=tree_root) or {}
    if isinstance(shell, dict):
        idle = shell.get("idle") or {}
        bar_cfg = shell.get("bar") or {}
        bar["position"] = bar_cfg.get("position") or ""
        layout = bar_cfg.get("layout") or {}
        for section in ("left", "center", "right"):
            ids = []
            for entry in layout.get(section) or []:
                if isinstance(entry, dict) and entry.get("id"):
                    ids.append(entry["id"])
                elif isinstance(entry, str):
                    ids.append(entry)
            bar["widgets"][section] = ids

    hooks = []
    hooks_root = omarchy_root / "hooks"
    if hooks_root.is_dir():
        for event_dir in sorted(hooks_root.iterdir()):
            if not event_dir.is_dir():
                continue
            event = event_dir.name[:-2] if event_dir.name.endswith(".d") else event_dir.name
            for hook in sorted(event_dir.iterdir()):
                if hook.is_file() and not hook.name.startswith("."):
                    hooks.append(
                        {
                            "event": event,
                            "name": hook.name,
                            "sample": hook.name.endswith(".sample"),
                        }
                    )

    if bin_names is None:
        bin_names = collect_bin_names(ctx, repo)
    bins = sorted(bin_names)

    terminals = []
    for rel, local in terminal_map(ctx).items():
        present = local.is_file() if prefer_local else (repo / rel).is_file()
        if present:
            terminals.append(Path(rel).stem.replace("ghostty.config", "ghostty"))

    configs = []
    if inventory is None:
        inventory = collect_inventory(ctx, repo, bin_names=bin_names)
    for item in inventory:
        wanted = item["local_exists"] if prefer_local else item["repo_exists"]
        if item["group"] in {"hypr", "omarchy", "terminal"} and wanted:
            configs.append(
                {
                    "path": item["path"],
                    "summary": item["summary"],
                    "portable": item["portable"],
                    "group": item["group"],
                }
            )

    return {
        "valid": validation["valid"],
        "score": validation["score"],
        "reasons": validation["reasons"],
        "empty": is_seedable_empty(repo),
        "source": "local" if prefer_local else "repo",
        "shortcuts": shortcuts,
        "plugins": plugins,
        "bar": bar,
        "idle": idle,
        "hooks": hooks,
        "bins": bins,
        "terminals": terminals,
        "configs": configs,
        "theme": inspect_theme(ctx, repo, prefer_local=prefer_local),
    }


def inspect_theme(ctx: Context, repo: Path, prefer_local: bool = False) -> dict[str, Any]:
    local_slug = read_theme_slug(ctx.theme_name_path, within=ctx.home)
    repo_slug = read_theme_slug(repo / THEME_REL, within=repo)
    slug = local_slug if prefer_local else (repo_slug or local_slug)
    custom = bool(slug) and (
        (ctx.user_themes / slug).is_dir() or (repo / "omarchy" / "themes" / slug).is_dir()
    )
    return {
        "slug": slug,
        "display": theme_display_name(slug) or "—",
        "local_slug": local_slug,
        "repo_slug": repo_slug,
        "custom": custom,
    }


def git_status_fields(repo: Path, fetch_error: str | None = None) -> dict[str, Any]:
    branch = git_out(repo, "rev-parse", "--abbrev-ref", "HEAD") or "HEAD"
    head = git_out(repo, "rev-parse", "--short", "HEAD")
    head_full = git_out(repo, "rev-parse", "HEAD")
    subject = git_out(repo, "log", "-1", "--pretty=%s")
    dirty = bool(git_out(repo, "status", "--porcelain"))
    ahead = 0
    behind = 0
    remote_head = ""
    upstream = git_out(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    if upstream:
        counts = git_out(repo, "rev-list", "--left-right", "--count", f"HEAD...{upstream}")
        if counts:
            parts = counts.split()
            if len(parts) == 2:
                ahead = int(parts[0])
                behind = int(parts[1])
        remote_head = git_out(repo, "rev-parse", "--short", upstream)
    conflicts = []
    merge_head = repo / ".git" / "MERGE_HEAD"
    if merge_head.exists() or (repo / ".git" / "rebase-merge").exists() or (repo / ".git" / "rebase-apply").exists():
        unmerged = git_out(repo, "diff", "--name-only", "--diff-filter=U")
        conflicts = [line for line in unmerged.splitlines() if line.strip()]
    remotes = git_out(repo, "remote", "get-url", "origin")
    return {
        "branch": branch,
        "head": head,
        "head_full": head_full,
        "head_subject": subject,
        "dirty": dirty,
        "ahead": ahead,
        "behind": behind,
        "remote_head": remote_head,
        "upstream": upstream,
        "conflicts": conflicts,
        "origin_url": remotes,
        "fetch_error": fetch_error,
        "merge_error": None,
    }


def integrate_remote(repo: Path, git_fields: dict[str, Any]) -> dict[str, Any]:
    """Pull origin into the clone whenever git can do it without a decision.

    Two machines publishing in turn leaves the clone both ahead and behind, but
    they almost never touch the same lines, so the merge is mechanical. Only a
    real content conflict is worth asking the user about; anything git can settle
    on its own is settled here so Apply and Publish keep working.
    """
    if not git_fields["behind"] or git_fields["dirty"] or git_fields["conflicts"]:
        return git_fields
    target = git_fields["upstream"] or "FETCH_HEAD"
    if git_fields["ahead"]:
        ensure_git_identity(repo)
        args = ["merge", "--no-edit", target]
    else:
        args = ["merge", "--ff-only", target]
    result = run_git(repo, args, timeout=40, disk_root=repo)
    if result.returncode == 0:
        return git_status_fields(repo, git_fields.get("fetch_error"))
    fresh = git_status_fields(repo, git_fields.get("fetch_error"))
    if fresh["conflicts"]:
        # Leave the merge in progress: the per-file resolve UI finishes it.
        return fresh
    run_git(repo, ["merge", "--abort"], timeout=20)
    git_fields = git_status_fields(repo, git_fields.get("fetch_error"))
    git_fields["merge_error"] = git_error_message(args, result)
    return git_fields


def fetch_repo(repo: Path) -> str | None:
    result = run_git(repo, ["fetch", "--prune", "origin"], timeout=FETCH_TIMEOUT, disk_root=repo)
    if result.returncode != 0:
        return git_error_message(["fetch"], result)
    return None


def default_apply_status(status: str) -> bool:
    return status in {"repo", "added-repo", "differs"}


def default_publish_status(status: str) -> bool:
    return status in {"local", "added-local", "differs"}


def stale_upstream(repo: Path) -> str:
    """The upstream ref when the clone is behind it and was not moved forward.

    integrate_remote refuses to merge into a dirty clone. Comparing live files
    to that stale clone makes every file the other machine already pushed look
    like an edit made here.
    """
    if not (repo / ".git").exists():
        return ""
    upstream = git_out(repo, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{upstream}")
    if not upstream:
        return ""
    counts = git_out(repo, "rev-list", "--left-right", "--count", f"HEAD...{upstream}").split()
    if len(counts) != 2 or counts[1] == "0":
        return ""
    return upstream


def upstream_file_hash(repo: Path, ref: str, rel: str) -> str | None:
    result = run_git(repo, ["cat-file", "blob", f"{ref}:{rel}"], timeout=10)
    if result.returncode != 0:
        return None
    return file_hash_bytes(rel, (result.stdout or "").encode("utf-8"))


def stale_clone_fields(repo: Path, git_fields: dict[str, Any]) -> dict[str, Any] | None:
    """Why the clone is still behind origin after the snapshot tried to catch up."""
    if not git_fields.get("behind") or git_fields.get("conflicts"):
        return None
    dirty_files = []
    if git_fields.get("dirty"):
        # git_out strips the output, which eats the leading space of the first
        # " M path" line, so split on whitespace instead of slicing columns.
        for line in git_out(repo, "status", "--porcelain").splitlines()[:20]:
            parts = line.strip().split(maxsplit=1)
            if len(parts) == 2:
                dirty_files.append(parts[1])
    if dirty_files:
        reason = "The clone has uncommitted changes, so it was not moved forward."
    elif git_fields.get("merge_error"):
        reason = "Git could not merge origin into the clone."
    else:
        reason = "The clone has not caught up with origin yet."
    return {
        "behind": int(git_fields.get("behind") or 0),
        "upstream": git_fields.get("upstream") or "",
        "remote_head": git_fields.get("remote_head") or "",
        "dirty_files": dirty_files,
        "reason": reason,
    }


def annotate_diff(
    ctx: Context, repo: Path, state: dict[str, Any], *,
    inventory: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    stored = state.get("file_hashes") or {}
    stale_ref = stale_upstream(repo)
    hidden_keys = set(state.get("hidden") or [])
    files = []
    counts = {
        "identical": 0,
        "local": 0,
        "repo": 0,
        "both": 0,
        "added-local": 0,
        "added-repo": 0,
        "differs": 0,
        "machine": 0,
        "changed": 0,
        "hidden": 0,
        "already_pushed": 0,
    }
    if inventory is None:
        inventory = collect_inventory(ctx, repo)
    for item in inventory:
        status = classify_file(item, stored.get(item["path"]))
        if (
            stale_ref
            and status in {"local", "added-local", "both"}
            and item["local_exists"]
            and upstream_file_hash(repo, stale_ref, item["path"]) == item["local_hash"]
        ):
            # Origin already has this exact file; only the clone is behind.
            status = "identical"
            item["already_pushed"] = True
            counts["already_pushed"] += 1
        merge = plan_merge(ctx, repo, item, stored.get(item["path"])) if status == "both" and is_mergeable_path(item) else None
        merge_note = ""
        if merge and not merge["overlaps"] and merge["same_as_local"]:
            # The repo's edits are already in this file: only this side is ahead.
            status = "local"
            merge_note = "Already has the repo's edits"
        elif merge and not merge["overlaps"] and merge["same_as_repo"]:
            status = "repo"
            merge_note = "Already has this machine's edits"
        item["mergeable"] = bool(merge) and status == "both" and not merge["same_as_local"] and not merge["same_as_repo"]
        item["merge_overlaps"] = list(merge["overlaps"]) if item["mergeable"] else []
        if item["mergeable"]:
            merge_note = "Merge keeps both sides' edits"
            if item["merge_overlaps"]:
                merge_note += f"; both changed {', '.join(item['merge_overlaps'])}, so Merge keeps this machine's there"
        item["status"] = status
        item["hidden"] = is_hidden_item("f", item["path"], hidden_keys)
        plugin_id = plugin_id_from_path(item["path"])
        item["default_apply"] = (
            default_apply_status(status)
            and item["portable"]
            and item["repo_exists"]
            and not item.get("git_managed")
            and not item["hidden"]
            and not is_bundled_path(item["path"])
            and not is_executable_payload(item["path"])
        )
        item["default_publish"] = default_publish_status(status) and item["local_exists"] and not item["hidden"]
        # A merge that touches no line both sides edited loses nothing: pick it.
        item["default_side"] = "merge" if item["mergeable"] and not item["merge_overlaps"] else ""
        if item["default_side"] and not item["hidden"]:
            item["default_apply"] = item["default_publish"] = True
        # A tracked file gone from one side is a removal, not a one-sided edit:
        # publishing it deletes it from the repo, applying it deletes it here.
        # Never default-checked above — a delete is always an explicit tick.
        item["removal"] = (status == "local" and not item["local_exists"]) or (
            status == "repo" and not item["repo_exists"]
        )
        if status not in {"identical", "machine"}:
            # Plugin/hook/bin trees are one checkbox each in the panel. Building
            # a unified preview per file on a machine with dozens of plugins
            # blows the 5 MiB JSON cap and makes Connect look like it failed.
            if is_bundled_path(item["path"]):
                # The bundle row fetches these on demand: `bundle-diff <id>`.
                item["preview"] = ""
                item["effect"] = ""
                item["semantic_summary"] = ""
                item["changes"] = []
            else:
                item["effect"] = file_effect(
                    item["path"],
                    Path(item["local_path"]),
                    Path(item["repo_path"]),
                    status,
                    local_within=ctx.home,
                    repo_within=repo,
                )
                if merge_note:
                    item["effect"] = f"{item['effect']} · {merge_note}" if item["effect"] else merge_note
                item["preview"] = unified_preview(
                    Path(item["local_path"]),
                    Path(item["repo_path"]),
                    local_within=ctx.home,
                    repo_within=repo,
                    status=status,
                )
                sem_summary, changes = summarize_file_diff(
                    item["path"],
                    Path(item["local_path"]),
                    Path(item["repo_path"]),
                    status,
                    local_within=ctx.home,
                    repo_within=repo,
                )
                if changes and item["path"] != SHELL_REL and status in {"repo", "added-repo", "local", "added-local"}:
                    # A named setting ("Font size: 12 → 14") says more than a line count.
                    side = "Apply: this machine gets" if status in {"repo", "added-repo"} else "Publish: the repo gets"
                    item["effect"] = f"{side} {'; '.join(changes[:4])}" + (f" and {len(changes) - 4} more" if len(changes) > 4 else "")
                    if merge_note:
                        item["effect"] += f" · {merge_note}"
                if merge_note:
                    sem_summary = f"{merge_note} · {sem_summary}" if sem_summary else merge_note
                item["semantic_summary"] = sem_summary
                item["changes"] = changes
                if status == "both":
                    local_text = read_text(Path(item["local_path"]), within=ctx.home) if item["local_exists"] else ""
                    repo_text = read_text(Path(item["repo_path"]), within=repo) if item["repo_exists"] else ""
                    merged_text = None
                    if item["mergeable"] and merge is not None:
                        try:
                            merged_text = merge["merged"].decode("utf-8")
                        except UnicodeDecodeError:
                            merged_text = None
                    item["choices"] = both_choice_results(local_text, repo_text, merged_text, item["merge_overlaps"])
                if sem_summary:
                    item["summary"] = sem_summary
            if not item["hidden"]:
                counts["changed"] += 1
        else:
            item["preview"] = ""
            item["effect"] = ""
            item["semantic_summary"] = ""
            item["changes"] = []
        if not item["hidden"]:
            counts[status] = counts.get(status, 0) + 1
        elif status not in {"identical", "machine"}:
            counts["hidden"] = counts.get("hidden", 0) + 1
        files.append(item)
    shortcuts = shortcut_diff(
        ctx.config_hypr / "bindings.lua",
        repo / "hypr" / "bindings.lua",
        stored.get(BINDINGS_REL),
        local_within=ctx.home,
        repo_within=repo,
        baseline=current_shortcut_baseline(repo, state),
        defaults_text=omarchy_default_bindings_text(ctx),
    )
    for s in shortcuts:
        s["hidden"] = is_hidden_item("s", s["keys"], hidden_keys)
    drop_bindings_file_without_shortcut_diffs(files, counts, shortcuts, ctx, repo)
    plugins = plugin_groups(files)
    for plugin in plugins:
        manifest = load_json(repo / "plugins" / plugin["id"] / "manifest.json", default=None, within=repo) or load_json(
            ctx.config_plugins / plugin["id"] / "manifest.json", default=None, within=ctx.home
        )
        if isinstance(manifest, dict) and manifest.get("name"):
            plugin["name"] = str(manifest.get("name"))
        plugin["hidden"] = is_hidden_item("p", plugin["id"], hidden_keys)
    bundles = file_bundles(files)
    names = {p["id"]: p["name"] for p in plugins}
    for bundle in bundles:
        if bundle["kind"] == "plugin" and bundle["plugin_id"] in names:
            bundle["name"] = names[bundle["plugin_id"]]
        bundle["hidden"] = is_hidden_item("g", bundle["id"], hidden_keys)
    theme_files = [f for f in files if f.get("group") == "theme"]
    theme_diff = None
    if any(f.get("status") not in {"identical", "machine"} for f in theme_files):
        name_item = next((f for f in theme_files if f["path"] == THEME_REL), None)
        statuses = [f.get("status") for f in theme_files if f.get("status") not in {"identical", "machine"}]
        unique = set(statuses)
        if "both" in unique or ("local" in unique and "repo" in unique) or ("added-local" in unique and "added-repo" in unique):
            status = "both"
        elif unique <= {"local", "added-local"}:
            status = "added-local" if "added-local" in unique else "local"
        elif unique <= {"repo", "added-repo"}:
            status = "added-repo" if "added-repo" in unique else "repo"
        else:
            status = "differs"
        local_slug = read_theme_slug(ctx.theme_name_path, within=ctx.home)
        repo_slug = read_theme_slug(repo / THEME_REL, within=repo)
        # Outgoing changes publish the local selection; the repo still has
        # the previous theme until publish completes.
        slug = (local_slug or repo_slug) if status in {"local", "added-local"} else (repo_slug or local_slug)
        theme_diff = {
            "id": "selected",
            "slug": slug,
            "display": theme_display_name(slug) or slug,
            "local_slug": local_slug,
            "repo_slug": repo_slug,
            "status": status,
            "semantic_summary": (name_item or {}).get("semantic_summary", ""),
            "changes": (name_item or {}).get("changes", []),
            "effect": (name_item or {}).get("effect", ""),
            "preview": (name_item or {}).get("preview", ""),
            "files": [f["path"] for f in theme_files],
            "custom": any(f["path"].startswith("omarchy/themes/") for f in theme_files),
            "default_apply": (status in {"repo", "added-repo", "differs"} or (name_item or {}).get("default_apply")) and not is_hidden_item("t", "selected", hidden_keys),
            "default_publish": (status in {"local", "added-local", "differs"} or (name_item or {}).get("default_publish")) and not is_hidden_item("t", "selected", hidden_keys),
            "hidden": is_hidden_item("t", "selected", hidden_keys),
        }
    plugin_list = plugin_list_diff(ctx, repo, state)
    for row in plugin_list:
        if row["hidden"]:
            counts["hidden"] = counts.get("hidden", 0) + 1
            continue
        counts[row["status"]] = counts.get(row["status"], 0) + 1
        counts["changed"] += 1
    return {
        "files": files,
        "counts": counts,
        "shortcuts": shortcuts,
        "plugins": plugins,
        "bundles": bundles,
        "plugin_list": plugin_list,
        "theme": theme_diff,
        "hidden": list(hidden_keys),
    }


# Lines in bindings.lua that parse_shortcuts does not model.
UNREAD_BIND_PATTERNS = (
    (r"\bbind_hold\s*\(", "o.bind_hold"),
    (r"^(if|elseif)\b|^else$|^end$", "an if block"),
    (r"^(local\s+)?function\b", "a function"),
)


def drop_bindings_file_without_shortcut_diffs(
    files: list[dict[str, Any]],
    counts: dict[str, int],
    shortcuts: list[dict[str, Any]],
    ctx: Context | None = None,
    repo: Path | None = None,
) -> None:
    """Keep hypr/bindings.lua as an unticked row, not pending, when every keybind matches.

    Comment, order, and guard drift (an `if o.dictation_installed()` block, a
    hold bind the parser does not model) still differ on disk. The file stays a
    row with its diff and its Keep local / Take repo choices, so that drift can
    be seen and settled, but nothing is ticked by default. It leaves the status
    counts, so the badge does not read "Incoming updates" over a file whose
    shortcuts already match.
    """
    if any(not s.get("hidden") for s in shortcuts):
        return
    for item in files:
        if item.get("path") != "hypr/bindings.lua":
            continue
        status = str(item.get("status") or "identical")
        if status in {"identical", "machine"}:
            return
        hidden = bool(item.get("hidden"))
        item["shortcuts_match"] = True
        effect = "Shortcuts already match, so this row starts unticked; Keep local or Take repo copies the whole file"
        if ctx is not None and repo is not None:
            local_text = read_text(Path(item["local_path"]), within=ctx.home) if item.get("local_exists") else ""
            repo_text = read_text(Path(item["repo_path"]), within=repo) if item.get("repo_exists") else ""
            repo_lines, local_lines, moved = diff_only_lines(local_text, repo_text)
            only_repo, only_local = len(repo_lines), len(local_lines)
            # The shortcut reader skips bind_hold and cannot see a bind's if
            # block, so "match" is only as good as the lines it reads.
            unread = sorted({
                label
                for line in repo_lines + local_lines
                for pattern, label in UNREAD_BIND_PATTERNS
                if re.search(pattern, line)
            })
            if unread:
                effect = (
                    "The shortcuts the reader understands already match, so this row starts unticked. "
                    f"Some differing lines are ones it does not read ({', '.join(unread)}), so check the diff"
                )
            bits = []
            if only_local:
                bits.append(f"{only_local} line{'s' if only_local != 1 else ''} only on this machine")
            if only_repo:
                bits.append(f"{only_repo} line{'s' if only_repo != 1 else ''} only in the repo")
            if moved:
                bits.append(f"{moved} line{'s' if moved != 1 else ''} only moved")
            if bits:
                effect += f". The text still differs: {', '.join(bits)}"
        item["effect"] = effect
        item["default_apply"] = False
        item["default_publish"] = False
        item["default_side"] = ""
        if hidden:
            counts["hidden"] = max(0, int(counts.get("hidden") or 0) - 1)
        else:
            counts["changed"] = max(0, int(counts.get("changed") or 0) - 1)
            counts[status] = max(0, int(counts.get(status) or 0) - 1)
        counts["text_only"] = int(counts.get("text_only") or 0) + 1
        return


def rollup_sync_state(git_fields: dict[str, Any], counts: dict[str, int], has_baseline: bool) -> str:
    if git_fields.get("conflicts"):
        return "conflicts"
    if git_fields.get("stale_clone"):
        return "stale"
    both = counts.get("both", 0)
    local_n = counts.get("local", 0) + counts.get("added-local", 0)
    repo_n = counts.get("repo", 0) + counts.get("added-repo", 0)
    differs = counts.get("differs", 0)
    if not has_baseline:
        if differs or local_n or repo_n or both:
            return "ready"
        if git_fields.get("behind"):
            return "remote-ahead"
        if git_fields.get("ahead") or git_fields.get("dirty"):
            return "local-ahead"
        return "in-sync"
    if both or (local_n and repo_n):
        return "diverged"
    if git_fields.get("behind") or repo_n:
        return "remote-ahead" if not local_n else "diverged"
    if local_n or git_fields.get("ahead") or git_fields.get("dirty"):
        return "local-ahead"
    if differs:
        return "ready"
    return "in-sync"


def build_snapshot(ctx: Context, fetch: bool = False) -> dict[str, Any]:
    state = load_state(ctx)
    if not state.get("clone_path"):
        return ok(
            {
                "configured": False,
                "sync_state": "not-configured",
                "status": {
                    "configured": False,
                    "sync_state": "not-configured",
                    "repo_url": "",
                    "clone_path": "",
                    "plugin_version": PLUGIN_VERSION,
                },
                "inspect": None,
                "diff": {"files": [], "counts": {}, "hidden": []},
                "hidden": [],
            }
        )
    repo = configured_repo(ctx, state)
    fetch_error = None
    if fetch and state.get("repo_url") and not Path(state.get("repo_url", "")).exists():
        fetch_error = fetch_repo(repo)
    git_fields = git_status_fields(repo, fetch_error)
    git_fields = integrate_remote(repo, git_fields)
    git_fields["stale_clone"] = stale_clone_fields(repo, git_fields)
    validation = validate_repo(repo)
    empty = is_seedable_empty(repo)
    bin_names = collect_bin_names(ctx, repo)
    inventory = collect_inventory(ctx, repo, bin_names=bin_names)
    inspect = inspect_repo(ctx, repo, prefer_local=empty, bin_names=bin_names, inventory=inventory)
    diff = annotate_diff(ctx, repo, state, inventory=inventory)
    sync_state = rollup_sync_state(git_fields, diff["counts"], has_baseline=bool(state.get("file_hashes")))
    if empty:
        sync_state = "empty"
    elif not validation["valid"]:
        sync_state = "invalid"
    status = {
        "configured": True,
        "sync_state": sync_state,
        "empty": empty,
        "repo_url": state.get("repo_url") or git_fields.get("origin_url") or "",
        "clone_path": str(repo),
        "using_existing_clone": bool(state.get("using_existing_clone")),
        "connected_at": state.get("connected_at"),
        "last_apply_at": state.get("last_apply_at"),
        "last_publish_at": state.get("last_publish_at"),
        "last_applied_commit": (state.get("last_applied_commit") or "")[:7],
        "hostname": socket.gethostname(),
        **git_fields,
        "valid": validation["valid"],
        "reasons": validation["reasons"],
        "counts": diff["counts"],
        "local_changes": diff["counts"].get("local", 0) + diff["counts"].get("added-local", 0),
        "repo_changes": diff["counts"].get("repo", 0) + diff["counts"].get("added-repo", 0),
        "both_changed": diff["counts"].get("both", 0),
        "unknown_differs": diff["counts"].get("differs", 0),
        "shortcut_changes": len([s for s in (diff.get("shortcuts") or []) if not s.get("hidden")]),
        "plugin_changes": len([p for p in (diff.get("plugins") or []) if not p.get("hidden")]),
        "plugin_list_changes": len([p for p in (diff.get("plugin_list") or []) if not p.get("hidden")]),
        "hidden": state.get("hidden") or [],
        "hidden_count": len(state.get("hidden") or []),
        "plugin_version": PLUGIN_VERSION,
    }
    return ok(
        {
            "configured": True,
            "sync_state": sync_state,
            "status": status,
            "inspect": inspect,
            "diff": diff,
            "hidden": state.get("hidden") or [],
        }
    )


def cmd_snapshot(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    return build_snapshot(ctx, fetch=bool(args.fetch))


def cmd_connect(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    source_raw = read_source_argument(args)
    kind, value = normalize_source(source_raw)
    ctx.state_dir.mkdir(parents=True, exist_ok=True)

    if kind == "path":
        repo = Path(value)
        if not (repo / ".git").exists() and not (repo / ".git").is_file():
            # allow worktrees / git files
            probe = run_git(repo, ["rev-parse", "--is-inside-work-tree"])
            if probe.returncode != 0:
                raise SyncError(f"{repo} is not a git repository.")
        return finish_connect(ctx, repo, git_out(repo, "remote", "get-url", "origin") or str(repo), using_existing=True, fetch=True)

    clean_url, cred_file = prepare_git_credentials(ctx, value)
    clone_path = ctx.default_clone
    existing_state = load_state(ctx)
    previous_clone: Path | None = None
    if clone_path.exists() and (clone_path / ".git").exists():
        current_origin = git_out(clone_path, "remote", "get-url", "origin")
        same = (
            current_origin.rstrip("/") == clean_url.rstrip("/")
            or current_origin.rstrip("/").removesuffix(".git") == clean_url.rstrip("/").removesuffix(".git")
        )
        if same:
            persist_git_credential_helper(clone_path, cred_file)
            fetch_error = fetch_repo(clone_path)
            if fetch_error:
                raise SyncError(fetch_error)
            result = run_git(clone_path, ["pull", "--ff-only"], timeout=40, disk_root=clone_path)
            if result.returncode != 0 and "on-disk budget" in (result.stderr or ""):
                raise SyncError(git_error_message(["pull", "--ff-only"], result))
        else:
            # Different remote: move the old clone aside rather than deleting blindly.
            previous_clone = ctx.state_dir / f"repo.bak.{int(time.time())}"
            clone_path.rename(previous_clone)
            clone_path = ctx.default_clone
            result = run_git(
                None,
                [*git_cred_config_args(cred_file), "clone", "--", clean_url, str(clone_path)],
                timeout=CLONE_TIMEOUT,
                cwd=ctx.state_dir,
                disk_root=clone_path,
            )
            if result.returncode != 0:
                _remove_managed_clone(ctx, clone_path)
                if previous_clone.exists():
                    previous_clone.rename(ctx.default_clone)
                raise SyncError(git_error_message(["clone", clean_url], result))
            persist_git_credential_helper(clone_path, cred_file)
    else:
        _remove_managed_clone(ctx, clone_path)
        result = run_git(
            None,
            [*git_cred_config_args(cred_file), "clone", "--", clean_url, str(clone_path)],
            timeout=CLONE_TIMEOUT,
            cwd=ctx.state_dir,
            disk_root=clone_path,
        )
        if result.returncode != 0:
            _remove_managed_clone(ctx, clone_path)
            raise SyncError(git_error_message(["clone", clean_url], result))
        persist_git_credential_helper(clone_path, cred_file)

    try:
        snap = finish_connect(ctx, clone_path, clean_url, using_existing=False, fetch=False)
        snap["message"] = snap.get("message") or f"Linked {clean_url}"
        return snap
    except SyncError:
        if not existing_state.get("using_existing_clone"):
            _remove_managed_clone(ctx, clone_path)
        if previous_clone is not None and previous_clone.exists() and not ctx.default_clone.exists():
            previous_clone.rename(ctx.default_clone)
        raise


def finish_connect(ctx: Context, repo: Path, repo_url: str, using_existing: bool, fetch: bool) -> dict[str, Any]:
    validation = validate_repo(repo)
    empty = is_seedable_empty(repo)
    if not validation["valid"] and not empty:
        raise SyncError(
            "That git repo is not an Omarchy config repo, and it is not empty either. "
            "Use a private repo that is empty (to seed from this machine) or one that already "
            "has hypr/ configs plus shell.json, plugins/, or apply.sh.",
            extra={"validation": validation},
        )
    state = {
        "repo_url": repo_url,
        "clone_path": str(repo),
        "using_existing_clone": using_existing,
        "connected_at": now_iso(),
        "file_hashes": {},
        "hostname": socket.gethostname(),
        "empty_seed": empty,
    }
    save_state(ctx, state)
    snap = build_snapshot(ctx, fetch=fetch)
    snap["connected"] = True
    snap["validation"] = validation
    snap["empty"] = empty
    if empty:
        snap["message"] = (
            "Linked an empty private repo. Review the Configs tab "
            "(this machine), then Publish to seed the repo. Keep it private."
        )
    return snap


def cmd_disconnect(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    deleted = purge_saved_settings(ctx)
    return ok({"disconnected": True, "deleted_clone": deleted})


def copy_mapped_file(
    item: dict[str, Any],
    direction: str,
    src_root: Path | None = None,
    dst_root: Path | None = None,
    budget: ByteBudget | None = None,
) -> None:
    src = Path(item["repo_path"] if direction == "apply" else item["local_path"])
    dst = Path(item["local_path"] if direction == "apply" else item["repo_path"])
    # Every check is bound to the inode actually touched: the source is opened
    # O_NOFOLLOW, S_ISREG/size run via fstat on that descriptor, containment
    # is rechecked through /proc/self/fd, and the bytes are read from the same
    # descriptor with a running budget. The destination side mirrors it: the
    # parent directory is reached by a descriptor-relative walk with
    # containment verified at every hop, and the temp file plus the final
    # rename are dir_fd-relative to that descriptor, so a symlinked parent
    # swapped in concurrently cannot redirect the write.
    flags = (
        os.O_RDONLY
        | getattr(os, "O_CLOEXEC", 0)
        | getattr(os, "O_NOFOLLOW", 0)
        | getattr(os, "O_NONBLOCK", 0)
    )
    try:
        src_fd = os.open(str(src), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise SyncError(f"Refusing to copy symlink: {src}") from exc
        raise SyncError(f"Missing source file: {src}") from exc
    dir_fd: int | None = None
    try:
        st = os.fstat(src_fd)
        if not stat.S_ISREG(st.st_mode):
            raise SyncError(f"Refusing to copy non-regular file: {src}")
        if st.st_size > MAX_SYNC_FILE_BYTES:
            raise SyncError(f"Refusing to copy oversized file: {src}")
        if src_root is not None:
            proc_link = f"/proc/self/fd/{src_fd}"
            if not os.path.lexists(proc_link):
                raise SyncError("Cannot verify copy containment without /proc; refusing to copy.")
            actual = Path(os.path.realpath(proc_link))
            if not actual.is_relative_to(src_root.resolve()):
                raise SyncError(f"Refusing to copy {src}: it resolves outside {src_root}")
        # Plugin helpers, bin/, and hooks keep the execute bit. A script
        # smuggled anywhere else (themes, hypr, …) lands non-executable.
        target_mode = copy_destination_mode(item["path"], st.st_mode, src_fd)
        if dst_root is not None:
            try:
                rel = dst.relative_to(dst_root)
            except ValueError as exc:
                raise SyncError(f"Refusing to write {dst}: outside {dst_root}") from exc
            dir_fd = _open_dir_bound(dst_root, rel.parent)
            dst_name = rel.name
        else:
            ensure_parent(dst)
            dir_fd = os.open(str(dst.parent), os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_CLOEXEC", 0))
            dst_name = dst.name

        def body(tmp_fd: int) -> None:
            remaining = MAX_SYNC_FILE_BYTES + 1
            while True:
                chunk = os.read(src_fd, min(1024 * 1024, remaining))
                if not chunk:
                    break
                written = _write_all(tmp_fd, chunk)
                remaining -= written
                if budget is not None:
                    budget.consume(written)
                if remaining <= 0:
                    raise SyncError(f"Refusing to copy {src}: it grew past the size limit during the copy.")

        _replace_at(dir_fd, dst_name, target_mode, body)
    finally:
        os.close(src_fd)
        if dir_fd is not None:
            os.close(dir_fd)


def _prune_empty_parents(root: Path, rel_parent: Path) -> None:
    """Drop directories left empty by a removal, up to but never including root,
    so a removed plugin does not leave an empty plugins/<id>/ behind. Each rmdir
    is dir_fd-relative to a containment-verified parent, and a non-empty or
    vanished directory simply stops the walk."""
    parts = list(rel_parent.parts)
    while parts:
        try:
            dir_fd = _open_dir_bound(root, Path(*parts[:-1]), create=False)
        except SyncError:
            return
        try:
            os.rmdir(parts[-1], dir_fd=dir_fd)
        except OSError:
            return
        finally:
            os.close(dir_fd)
        parts.pop()


def remove_mapped_file(item: dict[str, Any], direction: str, dst_root: Path) -> bool:
    """Delete the file this item stands for on the receiving side.

    Anchored exactly like copy_mapped_file's destination: the parent is reached
    by a descriptor-relative walk with containment verified at every hop and the
    unlink is dir_fd-relative, so a symlinked parent swapped in concurrently
    cannot redirect the delete. Returns False when there was nothing to remove.
    """
    dst = Path(item["local_path"] if direction == "apply" else item["repo_path"])
    try:
        rel = dst.relative_to(dst_root)
    except ValueError as exc:
        raise SyncError(f"Refusing to delete {dst}: outside {dst_root}") from exc
    if not rel.parts:
        raise SyncError(f"Refusing to delete {dst}")
    try:
        dir_fd = _open_dir_bound(dst_root, rel.parent, create=False)
    except SyncError:
        return False
    try:
        try:
            st = os.lstat(rel.name, dir_fd=dir_fd)
        except FileNotFoundError:
            return False
        if not stat.S_ISREG(st.st_mode):
            raise SyncError(f"Refusing to delete non-regular file: {dst}")
        os.unlink(rel.name, dir_fd=dir_fd)
    finally:
        os.close(dir_fd)
    _prune_empty_parents(dst_root, rel.parent)
    return True


def backup_local(ctx: Context, files: list[dict[str, Any]], budget: ByteBudget | None = None) -> Path:
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup_dir = ctx.home / ".config" / f"omarchy-backup.{stamp}"
    copied = 0
    for item in files:
        src = Path(item["local_path"])
        # The open is bound to $HOME: O_NOFOLLOW covers the leaf, and the
        # /proc/self/fd containment recheck covers symlinked parents, so a
        # path that resolves outside the home tree is skipped instead of
        # copying unrelated local data into the backup.
        src_fd = _open_bound(src, MAX_SYNC_FILE_BYTES, within=ctx.home)
        if src_fd is None:
            continue
        try:
            rel = Path(item["path"])
            # Map back into a backup tree that mirrors ~/.config and ~/.local/bin
            if item["path"].startswith("bin/"):
                dest = backup_dir / "local-bin" / rel.name
            elif item["path"].startswith("terminals/"):
                dest = backup_dir / "terminals" / rel.name
            elif item["path"].startswith("plugins/"):
                dest = backup_dir / "omarchy" / rel
            else:
                dest = backup_dir / rel

            def body(tmp_fd: int) -> None:
                # Hard byte budget during the copy itself: the fstat size
                # check bounds what the file was at open time, this bounds
                # what it becomes if it grows while being copied.
                remaining = MAX_SYNC_FILE_BYTES + 1
                while True:
                    chunk = os.read(src_fd, min(1024 * 1024, remaining))
                    if not chunk:
                        break
                    written = _write_all(tmp_fd, chunk)
                    remaining -= written
                    if budget is not None:
                        budget.consume(written)
                    if remaining <= 0:
                        raise SyncError(
                            f"Backup aborted: {src} grew past the size limit while it was being copied."
                        )

            _write_within(ctx.home, dest, 0o600, body)
        finally:
            os.close(src_fd)
        copied += 1
    backup_dir.mkdir(parents=True, exist_ok=True)
    atomic_write_text(
        backup_dir / "README.txt",
        f"Omarchy config-sync backup of {copied} files at {now_iso()}\n",
        mode=0o600,
        within=ctx.home,
    )
    return backup_dir


def _check_operation_size(paths: list[str], what: str) -> None:
    """Upfront pathname estimate of an apply/publish selection so an oversized
    selection fails before any file is backed up or replaced. Only a
    pre-filter: the ByteBudget on the copies is the enforcement."""
    total = 0
    for raw in paths:
        try:
            st = os.lstat(raw)
        except OSError:
            continue
        if stat.S_ISREG(st.st_mode):
            total += st.st_size
    if total > MAX_SYNC_TOTAL_BYTES:
        raise SyncError(
            f"{what} selection totals {format_byte_limit(total)}, above the "
            f"{format_byte_limit(MAX_SYNC_TOTAL_BYTES)} per-operation size limit; select fewer files at a time."
        )


def strip_plugin_git_dirs(repo: Path) -> None:
    """Drop accidental .git dirs copied along with plugins before committing.

    Deletion is anchored to a verified descriptor for the clone's plugins/
    tree and every plugin dir is opened O_NOFOLLOW, so a repo that commits
    plugins/<x> as a symlink cannot steer the rmtree at a .git directory
    elsewhere on the machine; the rmtree itself descends dir_fd-relative."""
    plugins_dir = repo / "plugins"
    if not plugins_dir.is_dir() or plugins_dir.is_symlink():
        return
    try:
        plugins_fd = _open_dir_bound(repo, Path("plugins"), create=False)
    except SyncError:
        return
    try:
        for name in os.listdir(plugins_fd):
            try:
                child_fd = os.open(
                    name,
                    os.O_RDONLY | os.O_DIRECTORY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_CLOEXEC", 0),
                    dir_fd=plugins_fd,
                )
            except OSError:
                continue  # symlinked or non-directory entry: leave it alone
            try:
                st = os.stat(".git", dir_fd=child_fd, follow_symlinks=False)
                if stat.S_ISDIR(st.st_mode):
                    shutil.rmtree(".git", ignore_errors=True, dir_fd=child_fd)
            except OSError:
                pass
            finally:
                os.close(child_fd)
    finally:
        os.close(plugins_fd)


def selected_items(diff_files: list[dict[str, Any]], wanted: set[str] | None, include_machine: bool, direction: str) -> list[dict[str, Any]]:
    chosen = []
    for item in diff_files:
        rel = item["path"]
        if wanted is not None:
            if rel not in wanted:
                continue
        else:
            if item.get("hidden"):
                continue
            if direction == "apply" and not item.get("default_apply"):
                continue
            if direction == "publish" and not item.get("default_publish"):
                continue
        if not include_machine and not item["portable"]:
            continue
        if direction == "apply" and not item["repo_exists"] and wanted is None:
            continue
        if direction == "publish" and not item["local_exists"] and wanted is None:
            continue
        chosen.append(item)
    return chosen


def parse_files_arg(raw: str | None, explicit: bool = False) -> set[str] | None:
    if raw is None or raw == "":
        return set() if explicit else None
    parts = [p.strip() for p in raw.split(",") if p.strip() and validate_safe_rel_path(p.strip())]
    return set(parts)


def extract_widget_entry(shell_data: Any) -> tuple[str | None, dict[str, Any] | None, int]:
    if not isinstance(shell_data, dict):
        return None, None, -1
    bar = shell_data.get("bar") or {}
    layout = bar.get("layout") or {}
    for section in ("left", "center", "right"):
        entries = layout.get(section) or []
        for idx, entry in enumerate(entries):
            entry_id = entry.get("id") if isinstance(entry, dict) else entry
            if entry_id == PLUGIN_ID:
                saved = dict(entry) if isinstance(entry, dict) else {"id": PLUGIN_ID}
                return section, saved, idx
    return None, None, -1


def restore_widget_entry(
    shell_path: Path,
    section: str | None,
    entry: dict[str, Any] | None,
    index: int,
    within: Path | None = None,
) -> None:
    if not entry or not shell_path.is_file():
        return
    data = load_json(shell_path, default=None, within=within)
    if not isinstance(data, dict):
        return
    current_section, _, _ = extract_widget_entry(data)
    if current_section:
        return
    bar = data.setdefault("bar", {})
    layout = bar.setdefault("layout", {})
    target = section or "right"
    entries = list(layout.get(target) or [])
    insert_at = index if 0 <= index <= len(entries) else len(entries)
    # Prefer sitting next to the tray if we lost the original index.
    if index < 0:
        for i, existing in enumerate(entries):
            eid = existing.get("id") if isinstance(existing, dict) else existing
            if eid in {"gladimdim.tray", "omarchy.tray"}:
                insert_at = i + 1
                break
    entries.insert(insert_at, entry)
    layout[target] = entries
    write_json(shell_path, data, within=within)


def reload_desktop() -> dict[str, str]:
    notes = {}
    hypr = shutil.which("hyprctl")
    if hypr:
        result = run_bounded([hypr, "reload"], timeout=20)
        notes["hyprctl"] = "ok" if result.returncode == 0 else (result.stderr or result.stdout or "failed").strip()
    shell = shutil.which("omarchy-shell")
    if shell:
        for cmd in (["shell", "reloadConfig"], ["shell", "rescanPlugins"]):
            result = run_bounded([shell, *cmd], timeout=20)
            notes[" ".join(cmd)] = "ok" if result.returncode == 0 else (result.stderr or result.stdout or "failed").strip()
    return notes


def merge_selection(files: list[dict[str, Any]], requested: list[str] | None) -> list[dict[str, Any]]:
    wanted = {p for p in (requested or []) if p}
    return [i for i in files if i["path"] in wanted and i.get("mergeable") and not i.get("hidden")]


def write_merged_files(
    ctx: Context, repo: Path, items: list[dict[str, Any]], stored: dict[str, Any], direction: str
) -> list[str]:
    """Write each file's three-way merge here (apply) or into the repo (publish).

    The other side still has only its own edits, so the row turns into an
    outgoing (or incoming) one until the next Publish (or Apply) carries the
    merge across.
    """
    done = []
    for item in items:
        plan = plan_merge(ctx, repo, item, stored.get(item["path"]))
        if plan is None:
            continue
        dest, root = (Path(item["local_path"]), ctx.home) if direction == "apply" else (Path(item["repo_path"]), repo)
        try:
            st = os.lstat(dest)
            mode = stat.S_IMODE(st.st_mode) if stat.S_ISREG(st.st_mode) else 0o644
        except OSError:
            mode = 0o644
        atomic_write_text(dest, plan["merged"].decode("utf-8"), mode=mode, within=root)
        done.append(item["path"])
    return done


def save_shortcut_baseline(
    ctx: Context, repo: Path, state: dict[str, Any], previous: dict[str, Any] | None
) -> None:
    local = ctx.config_hypr / "bindings.lua"
    remote = repo / "hypr" / "bindings.lua"
    local_text = read_text(local, within=ctx.home) if local.is_file() else ""
    repo_text = read_text(remote, within=repo) if remote.is_file() else ""
    state["shortcut_baseline"] = next_shortcut_baseline(local_text, repo_text, previous)


def cmd_apply(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    state = load_state(ctx)
    repo = configured_repo(ctx, state)
    fetch_error = fetch_repo(repo)
    git_fields = git_status_fields(repo, fetch_error)
    git_fields = integrate_remote(repo, git_fields)
    return apply_changes(ctx, args, repo, state, git_fields)


def apply_changes(
    ctx: Context, args: argparse.Namespace, repo: Path, state: dict[str, Any],
    git_fields: dict[str, Any], diff: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if git_fields["conflicts"]:
        raise SyncError(
            "The git clone has merge conflicts. Resolve them before applying.",
            extra={"conflicts": git_fields["conflicts"]},
        )
    if git_fields["behind"]:
        raise SyncError(
            git_fields.get("merge_error")
            or "The clone has uncommitted changes, so origin could not be merged in. Open the clone and clean it up, then Apply.",
            extra={"ahead": git_fields["ahead"], "behind": git_fields["behind"]},
        )
    if diff is None:
        diff = annotate_diff(ctx, repo, state)
    shortcut_base_before = current_shortcut_baseline(repo, state)
    explicit = bool(getattr(args, "explicit", False))
    shortcut_keys = [s for s in (getattr(args, "shortcut", None) or []) if s]
    plugin_ids = [p for p in (getattr(args, "plugin", None) or []) if p]
    wanted = parse_files_arg(args.files, explicit=explicit)
    if plugin_ids:
        extra = expand_plugin_paths(diff["files"], plugin_ids, "apply")
        wanted = set() if wanted is None else set(wanted)
        wanted |= extra
    if getattr(args, "theme", False) or (wanted is not None and THEME_REL in wanted):
        extra_theme = expand_theme_paths(diff["files"], "apply")
        wanted = set() if wanted is None else set(wanted)
        wanted |= extra_theme
    requested_shortcuts = list(shortcut_keys)
    skipped_shortcuts: list[dict[str, str]] = []
    if shortcut_keys:
        shortcut_keys, skipped_shortcuts = portable_shortcut_selection(
            repo / "hypr" / "bindings.lua",
            shortcut_keys,
            source_within=repo,
            destination=ctx.config_hypr / "bindings.lua",
            destination_within=ctx.home,
        )
    if requested_shortcuts and wanted is not None:
        wanted.discard("hypr/bindings.lua")
    merges = merge_selection(diff["files"], getattr(args, "merge", None))
    merging = {i["path"] for i in merges}
    unresolved_both = [
        i
        for i in diff["files"]
        if not i.get("hidden")
        and i["status"] == "both"
        and i["path"] not in merging
        and (i["portable"] or args.include_machine)
        and (wanted is None or i["path"] in wanted)
    ]
    if unresolved_both and wanted is None:
        raise SyncError(
            "Some files changed on both this machine and the repo. Pick Keep local, Take repo, or Merge for each, then Apply.",
            extra={"both": [i["path"] for i in unresolved_both]},
        )
    chosen = [i for i in selected_items(diff["files"], wanted, bool(args.include_machine), "apply") if i["path"] not in merging]
    if requested_shortcuts:
        chosen = [i for i in chosen if i["path"] != "hypr/bindings.lua"]
    chosen, shortcut_keys, skipped_shortcuts = drop_unloadable_bindings_file(
        chosen,
        repo / "hypr" / "bindings.lua",
        repo,
        shortcut_keys,
        skipped_shortcuts,
        diff.get("shortcuts") or [],
        {"added-repo", "repo", "differs"},
        "repo_portable",
    )
    if not chosen and not shortcut_keys and not merges:
        snap = build_snapshot(ctx, fetch=False)
        snap["applied"] = []
        snap["removed"] = []
        snap["skipped_shortcuts"] = skipped_shortcuts
        snap["message"] = "Nothing to apply." + skipped_shortcut_note(skipped_shortcuts)
        return snap

    if getattr(args, "dry_run", False):
        applied = []
        removed = []
        for item in chosen:
            if item.get("removal"):
                removed.append(item["path"])
                applied.append(item["path"])
            elif Path(item["repo_path"]).is_file():
                applied.append(item["path"])
        if shortcut_keys:
            applied.append("hypr/bindings.lua")
        applied.extend(i["path"] for i in merges)
        snap = build_snapshot(ctx, fetch=False)
        snap["applied"] = applied
        snap["removed"] = removed
        snap["skipped_shortcuts"] = skipped_shortcuts
        snap["dry_run"] = True
        snap["message"] = (
            f"Dry run: would apply {len(applied)} file{'s' if len(applied) != 1 else ''}"
            + (f" ({len(removed)} removed from this machine)" if removed else "")
            + "."
            + skipped_shortcut_note(skipped_shortcuts)
        )
        return snap

    shell_path = ctx.config_omarchy / "shell.json"
    section, widget_entry, widget_index = extract_widget_entry(load_json(shell_path, default={}, within=ctx.home))
    backup_targets = [i for i in chosen if i["local_exists"]] + merges
    bindings_local = ctx.config_hypr / "bindings.lua"
    if shortcut_keys and bindings_local.is_file():
        backup_targets.append(
            {
                "path": "hypr/bindings.lua",
                "local_path": str(bindings_local),
                "local_exists": True,
            }
        )
    # Aggregate budget for the whole operation (backup + installed files), so
    # the per-file cap cannot be multiplied by the inventory cap. The upfront
    # estimate fails before anything is touched; the running budget is the
    # enforcement, decremented by bytes actually written.
    _check_operation_size(
        [i["repo_path"] for i in chosen if not i.get("removal")] + [i["local_path"] for i in backup_targets],
        "Apply",
    )
    budget = ByteBudget(MAX_SYNC_TOTAL_BYTES, "Apply")
    backup_dir = backup_local(ctx, backup_targets, budget=budget)
    applied = []
    removed = []
    for item in chosen:
        if item.get("removal"):
            # Backed up just above with the rest of the selection.
            if remove_mapped_file(item, "apply", ctx.home):
                removed.append(item["path"])
                applied.append(item["path"])
            continue
        if not Path(item["repo_path"]).is_file():
            continue
        copy_mapped_file(item, "apply", src_root=repo, dst_root=ctx.home, budget=budget)
        applied.append(item["path"])
    if shortcut_keys:
        if merge_shortcuts_file(
            bindings_local,
            repo / "hypr" / "bindings.lua",
            shortcut_keys,
            dest_within=ctx.home,
            source_within=repo,
        ):
            applied.append("hypr/bindings.lua")
    merged_here = write_merged_files(ctx, repo, merges, state.get("file_hashes") or {}, "apply")
    applied.extend(merged_here)
    restore_widget_entry(shell_path, section, widget_entry, widget_index, within=ctx.home)

    # Refresh hashes for every tracked file after apply.
    post = collect_inventory(ctx, repo)
    hashes = dict(state.get("file_hashes") or {})
    applied_set = set(applied)
    for item in post:
        live = file_hash(Path(item["local_path"]), item["path"], within=ctx.home) if Path(item["local_path"]).is_file() else None
        if item["path"] in applied_set and live:
            hashes[item["path"]] = live
        elif not item["portable"]:
            # Machine-specific files were left alone; freeze the local copy
            # as the baseline so they stop looking like incoming diffs.
            if item["local_hash"]:
                hashes[item["path"]] = item["local_hash"]
        elif item["local_exists"] and item["repo_exists"] and item["local_hash"] == item["repo_hash"] and item["local_hash"]:
            hashes[item["path"]] = item["local_hash"]
        if item["path"] in merged_here and item["repo_hash"]:
            # This machine now holds the repo's edits plus its own: measured
            # against the repo's file, the merge is an outgoing change.
            hashes[item["path"]] = item["repo_hash"]
    for rel in removed:
        hashes.pop(rel, None)
    state["file_hashes"] = hashes
    save_shortcut_baseline(ctx, repo, state, shortcut_base_before)
    state["plugin_list"] = plugin_list_baseline(ctx, repo, state)
    state["last_apply_at"] = now_iso()
    state["last_applied_commit"] = git_fields.get("head_full") or git_out(repo, "rev-parse", "HEAD")
    save_state(ctx, state)
    notes = {}
    if not args.dry_run:
        notes = reload_desktop()
        if THEME_REL in applied:
            slug = read_theme_slug(ctx.theme_name_path, within=ctx.home)
            theme_note = apply_omarchy_theme(slug, dry_run=False)
            if theme_note:
                notes["theme"] = theme_note
    snap = build_snapshot(ctx, fetch=False)
    snap["applied"] = applied
    snap["backup_dir"] = str(backup_dir)
    snap["reload"] = notes
    theme_msg = ""
    if THEME_REL in applied:
        slug = read_theme_slug(ctx.theme_name_path, within=ctx.home)
        if slug:
            theme_msg = f" Theme set to {theme_display_name(slug)}."
    snap["message"] = (
        f"Applied {len(applied)} file{'s' if len(applied) != 1 else ''} from the repo"
        + (f" ({len(removed)} removed from this machine)" if removed else "")
        + f".{theme_msg}"
        + skipped_shortcut_note(skipped_shortcuts)
    )
    snap["skipped_shortcuts"] = skipped_shortcuts
    snap["removed"] = removed
    return snap


def ensure_git_identity(repo: Path) -> None:
    name = git_out(repo, "config", "user.name") or git_out(None, "config", "--global", "user.name")
    email = git_out(repo, "config", "user.email") or git_out(None, "config", "--global", "user.email")
    if not name:
        run_git(repo, ["config", "user.name", os.environ.get("USER") or "omarchy"], check=True)
    if not email:
        host = socket.gethostname()
        user = os.environ.get("USER") or "omarchy"
        run_git(repo, ["config", "user.email", f"{user}@{host}"], check=True)


def publish_count_text(published: list[str], plugin_list_ids: list[str]) -> str:
    parts = []
    if published or not plugin_list_ids:
        parts.append(f"{len(published)} file{'s' if len(published) != 1 else ''}")
    if plugin_list_ids:
        n = len(plugin_list_ids)
        parts.append(f"{n} plugin list entr{'ies' if n != 1 else 'y'}")
    return " and ".join(parts)


def cmd_publish(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    state = load_state(ctx)
    repo = configured_repo(ctx, state)
    fetch_error = fetch_repo(repo)
    git_fields = git_status_fields(repo, fetch_error)
    git_fields = integrate_remote(repo, git_fields)
    return publish_changes(ctx, args, repo, state, git_fields)


def publish_changes(
    ctx: Context, args: argparse.Namespace, repo: Path, state: dict[str, Any],
    git_fields: dict[str, Any], diff: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if git_fields["conflicts"]:
        raise SyncError(
            "The git clone has merge conflicts. Resolve them before publishing.",
            extra={"conflicts": git_fields["conflicts"]},
        )
    if git_fields["behind"]:
        raise SyncError(
            git_fields.get("merge_error")
            or "The clone has uncommitted changes, so origin could not be merged in. Open the clone and clean it up, then Publish.",
            extra={"ahead": git_fields["ahead"], "behind": git_fields["behind"]},
        )
    if diff is None:
        diff = annotate_diff(ctx, repo, state)
    shortcut_base_before = current_shortcut_baseline(repo, state)
    explicit = bool(getattr(args, "explicit", False))
    shortcut_keys = [s for s in (getattr(args, "shortcut", None) or []) if s]
    plugin_ids = [p for p in (getattr(args, "plugin", None) or []) if p]
    list_ids = {p for p in (getattr(args, "list_plugin", None) or []) if p}
    list_rows = [
        row
        for row in diff.get("plugin_list") or []
        # A diverged row is only ever published by an explicit tick.
        if row["id"] in list_ids and (row["status"] in {"local", "added-local"} or row.get("diverged"))
    ]
    wanted = parse_files_arg(args.files, explicit=explicit)
    if plugin_ids:
        extra = expand_plugin_paths(diff["files"], plugin_ids, "publish")
        wanted = set() if wanted is None else set(wanted)
        wanted |= extra
    if getattr(args, "theme", False) or (wanted is not None and THEME_REL in wanted):
        extra_theme = expand_theme_paths(diff["files"], "publish")
        wanted = set() if wanted is None else set(wanted)
        wanted |= extra_theme
    requested_shortcuts = list(shortcut_keys)
    skipped_shortcuts: list[dict[str, str]] = []
    if shortcut_keys:
        shortcut_keys, skipped_shortcuts = portable_shortcut_selection(
            ctx.config_hypr / "bindings.lua",
            shortcut_keys,
            source_within=ctx.home,
            destination=repo / "hypr" / "bindings.lua",
            destination_within=repo,
        )
    if requested_shortcuts and wanted is not None:
        wanted.discard("hypr/bindings.lua")
    merges = merge_selection(diff["files"], getattr(args, "merge", None))
    merging = {i["path"] for i in merges}
    unresolved_both = [
        i
        for i in diff["files"]
        if not i.get("hidden")
        and i["status"] == "both"
        and i["path"] not in merging
        and (i["portable"] or args.include_machine)
        and (wanted is None or i["path"] in wanted)
    ]
    if unresolved_both and wanted is None:
        raise SyncError(
            "Some files changed on both this machine and the repo. Pick Keep local, Take repo, or Merge for each, then Publish.",
            extra={"both": [i["path"] for i in unresolved_both]},
        )
    chosen = [i for i in selected_items(diff["files"], wanted, bool(args.include_machine), "publish") if i["path"] not in merging]
    if requested_shortcuts:
        chosen = [i for i in chosen if i["path"] != "hypr/bindings.lua"]
    chosen, shortcut_keys, skipped_shortcuts = drop_unloadable_bindings_file(
        chosen,
        ctx.config_hypr / "bindings.lua",
        ctx.home,
        shortcut_keys,
        skipped_shortcuts,
        diff.get("shortcuts") or [],
        {"added-local", "local", "differs"},
        "local_portable",
    )
    if not chosen and not shortcut_keys and not list_rows and not merges:
        if getattr(args, "dry_run", False):
            snap = build_snapshot(ctx, fetch=False)
            snap["published"] = []
            snap["removed"] = []
            snap["skipped_shortcuts"] = skipped_shortcuts
            snap["dry_run"] = True
            snap["message"] = "Dry run: nothing to publish." + skipped_shortcut_note(skipped_shortcuts)
            return snap
        if args.push and git_fields["ahead"] and not git_fields["behind"]:
            result = run_git(repo, ["push", "-u", "origin", "HEAD"], timeout=PUSH_TIMEOUT)
            snap = build_snapshot(ctx, fetch=False)
            if result.returncode != 0:
                snap["push_error"] = git_error_message(["push"], result)
                snap["message"] = "Nothing new to commit, and push failed: " + snap["push_error"]
            else:
                snap["pushed"] = True
                snap["published"] = []
                snap["message"] = "Pushed existing local commits to origin."
            snap["removed"] = []
            snap["skipped_shortcuts"] = skipped_shortcuts
            return snap
        snap = build_snapshot(ctx, fetch=False)
        snap["published"] = []
        snap["removed"] = []
        snap["skipped_shortcuts"] = skipped_shortcuts
        snap["message"] = "Nothing to publish." + skipped_shortcut_note(skipped_shortcuts)
        return snap

    if getattr(args, "dry_run", False):
        published = []
        removed = []
        for item in chosen:
            if item.get("removal"):
                removed.append(item["path"])
                published.append(item["path"])
            elif Path(item["local_path"]).is_file():
                published.append(item["path"])
        if shortcut_keys:
            published.append("hypr/bindings.lua")
        published.extend(i["path"] for i in merges)
        plugin_list_ids = [row["id"] for row in list_rows]
        snap = build_snapshot(ctx, fetch=False)
        snap["published"] = published
        snap["removed"] = removed
        snap["plugin_list"] = plugin_list_ids
        snap["skipped_shortcuts"] = skipped_shortcuts
        snap["committed"] = False
        snap["pushed"] = False
        snap["dry_run"] = True
        snap["message"] = (
            f"Dry run: would publish {publish_count_text(published, plugin_list_ids)}"
            + (f" ({len(removed)} removed)" if removed else "")
            + "."
            + skipped_shortcut_note(skipped_shortcuts)
        )
        return snap

    _check_operation_size([i["local_path"] for i in chosen if not i.get("removal")], "Publish")
    budget = ByteBudget(MAX_SYNC_TOTAL_BYTES, "Publish")
    write_marker(repo)
    published = []
    removed = []
    for item in chosen:
        if item.get("removal"):
            # The scoped `git add` below stages the deletion; history is the
            # backup here.
            if remove_mapped_file(item, "publish", repo):
                removed.append(item["path"])
                published.append(item["path"])
            continue
        if not Path(item["local_path"]).is_file():
            continue
        copy_mapped_file(item, "publish", src_root=ctx.home, dst_root=repo, budget=budget)
        published.append(item["path"])
    if shortcut_keys:
        if merge_shortcuts_file(
            repo / "hypr" / "bindings.lua",
            ctx.config_hypr / "bindings.lua",
            shortcut_keys,
            dest_within=repo,
            source_within=ctx.home,
        ):
            published.append("hypr/bindings.lua")
    merged_there = write_merged_files(ctx, repo, merges, state.get("file_hashes") or {}, "publish")
    published.extend(merged_there)
    plugin_list_ids, removed_vendored_paths = publish_plugin_list(ctx, repo, list_rows)

    strip_plugin_git_dirs(repo)

    ensure_git_identity(repo)
    candidate_paths = [MARKER_NAME, *published]
    if plugin_list_ids:
        candidate_paths.append(PLUGIN_LIST_REL)
        candidate_paths.extend(removed_vendored_paths)
    to_commit = stage_publish_paths(repo, candidate_paths)
    committed = False
    if to_commit:
        host = socket.gethostname()
        removed_set = set(removed)
        listed = "\n".join(f"- {'removed ' if p in removed_set else ''}{p}" for p in published[:30])
        if len(published) > 30:
            listed += f"\n- … {len(published) - 30} more"
        if plugin_list_ids:
            listed = "\n".join(filter(None, [listed] + [f"- {PLUGIN_LIST_REL}: {pid}" for pid in plugin_list_ids]))
        message = args.message or f"Sync config from {host}\n\n{listed}\n"
        commit_staged_paths(repo, to_commit, message)
        committed = True

    pushed = False
    push_error = None
    if args.push:
        result = run_git(repo, ["push", "-u", "origin", "HEAD"], timeout=PUSH_TIMEOUT)
        if result.returncode != 0:
            push_error = git_error_message(["push"], result)
        else:
            pushed = True

    post = collect_inventory(ctx, repo)
    hashes = dict(state.get("file_hashes") or {})
    for item in post:
        if item["local_exists"] and item["repo_exists"] and item["local_hash"] == item["repo_hash"] and item["local_hash"]:
            hashes[item["path"]] = item["local_hash"]
        elif item["path"] in published:
            live = file_hash(Path(item["repo_path"]), item["path"], within=repo)
            if live:
                hashes[item["path"]] = live
        if item["path"] in merged_there and item["local_hash"]:
            # The repo now holds both sides' edits; this machine still has
            # only its own, so the merge comes back here as incoming.
            hashes[item["path"]] = item["local_hash"]
    for rel in removed:
        hashes.pop(rel, None)
    state["file_hashes"] = hashes
    save_shortcut_baseline(ctx, repo, state, shortcut_base_before)
    state["plugin_list"] = plugin_list_baseline(ctx, repo, state)
    state["last_publish_at"] = now_iso()
    save_state(ctx, state)
    snap = build_snapshot(ctx, fetch=False)
    snap["published"] = published
    snap["plugin_list"] = plugin_list_ids
    snap["committed"] = committed
    snap["pushed"] = pushed
    if push_error:
        snap["push_error"] = push_error
        snap["ok"] = True
        snap["message"] = (
            f"Saved {publish_count_text(published, plugin_list_ids)} in the repo, but push failed: {push_error}"
            + skipped_shortcut_note(skipped_shortcuts)
        )
    else:
        snap["message"] = (
            f"Published {publish_count_text(published, plugin_list_ids)} to the repo"
            + (f" ({len(removed)} removed)" if removed else "")
            + (" and pushed." if pushed else ". Commit is local until you push.")
            + skipped_shortcut_note(skipped_shortcuts)
        )
    snap["skipped_shortcuts"] = skipped_shortcuts
    snap["removed"] = removed
    return snap


def cmd_resync(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    """Make this machine match the repo, or publish this machine over the repo."""
    side = (args.side or "repo").strip().lower()
    if side in {"local", "ours", "this"}:
        side = "local"
    else:
        side = "repo"

    repo = configured_repo(ctx)
    fetch_error = fetch_repo(repo)
    git_fields = git_status_fields(repo, fetch_error)
    git_fields = integrate_remote(repo, git_fields)
    if git_fields["behind"] and side == "repo":
        ensure_git_identity(repo)
        merge = run_git(repo, ["merge", "--no-edit", git_fields["upstream"] or "origin/" + (git_fields["branch"] or "main")], timeout=40, disk_root=repo)
        if merge.returncode != 0:
            conflicts = git_status_fields(repo).get("conflicts") or []
            if conflicts:
                raise SyncError(
                    "Git merge conflicts. Resolve them, then Resync from repo again.",
                    extra={"conflicts": conflicts},
                )
            raise SyncError(git_error_message(["merge"], merge))
        git_fields = git_status_fields(repo, fetch_error)

    state = load_state(ctx)
    diff = annotate_diff(ctx, repo, state)
    incoming = {"repo", "added-repo", "differs", "both"}
    outgoing = {"local", "added-local", "differs", "both"}
    wanted_status = incoming if side == "repo" else outgoing

    files = [
        item["path"]
        for item in diff["files"]
        if not item.get("hidden")
        and item.get("status") in wanted_status
        and (item.get("portable") or args.include_machine)
        and (item.get("repo_exists") if side == "repo" else item.get("local_exists"))
    ]
    shortcuts = [
        item["keys"]
        for item in (diff.get("shortcuts") or [])
        if not item.get("hidden") and item.get("status") in wanted_status
    ]
    plugins = [
        item["plugin_id"]
        for item in (diff.get("bundles") or [])
        if not item.get("hidden") and item.get("kind") == "plugin" and item.get("status") in wanted_status and item.get("plugin_id")
    ]
    theme = any(item["path"] == THEME_REL and not item.get("hidden") and item.get("status") in wanted_status for item in diff["files"])
    # Listed plugins are installed through Omarchy, never copied, so only the
    # publishing side has plugin list rows to act on. A diverged checkout or a
    # commit only a fork has stays an explicit per-row choice (--list-plugin),
    # as in the panel, where those rows start unticked.
    opted_in = {p for p in (getattr(args, "list_plugin", None) or []) if p}
    list_plugins = [
        row["id"]
        for row in (diff.get("plugin_list") or [])
        if side == "local"
        and not row.get("hidden")
        and (row.get("status") in {"local", "added-local"} or row.get("diverged"))
        and (row["id"] in opted_in or not (row.get("diverged") or row.get("commit_not_on_origin")))
    ]

    nested = argparse.Namespace(
        explicit=True,
        files=",".join(files),
        shortcut=shortcuts,
        plugin=plugins,
        list_plugin=list_plugins,
        theme=theme,
        fetch=False,
        push=side == "local" or bool(getattr(args, "push", False)),
        include_machine=bool(getattr(args, "include_machine", False)),
        dry_run=bool(getattr(args, "dry_run", False)),
        message=getattr(args, "message", None),
        delete_clone=False,
        side=side,
        args=[],
        command="apply",
        url=None,
    )

    if side == "repo":
        if not files and not shortcuts and not plugins and not theme:
            snap = build_snapshot(ctx, fetch=False)
            snap["message"] = "Nothing from the repo to apply. This machine may already match."
            return snap
        result = apply_changes(ctx, nested, repo, state, git_fields, diff)
        result["message"] = "Resynced this machine from the repo. " + str(result.get("message") or "")
        result["resync"] = "repo"
        return result

    nested.push = True
    if not files and not shortcuts and not plugins and not list_plugins and not theme and not git_fields.get("ahead"):
        snap = build_snapshot(ctx, fetch=False)
        snap["message"] = "Nothing local to publish."
        return snap
    result = publish_changes(ctx, nested, repo, state, git_fields, diff)
    result["message"] = "Published this machine as the source of truth. " + str(result.get("message") or "")
    result["resync"] = "local"
    return result


def cmd_pull(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    repo = configured_repo(ctx)
    fetch_error = fetch_repo(repo)
    if fetch_error:
        raise SyncError(fetch_error)
    git_fields = git_status_fields(repo)
    if not git_fields["behind"] and not git_fields["conflicts"]:
        snap = build_snapshot(ctx, fetch=False)
        snap["message"] = "Already up to date with origin."
        snap["pulled"] = False
        return snap
    ensure_git_identity(repo)
    result = run_git(repo, ["merge", "--no-edit", git_fields["upstream"] or "origin/" + git_fields["branch"]], timeout=40, disk_root=repo)
    if result.returncode != 0:
        conflicts = git_status_fields(repo).get("conflicts") or []
        if conflicts:
            return fail(
                "Merge conflicts. Keep local (ours) or take incoming (theirs) for each file.",
                conflicts=conflicts,
                sync_state="conflicts",
            )
        raise SyncError(git_error_message(["merge"], result))
    snap = build_snapshot(ctx, fetch=False)
    snap["pulled"] = True
    snap["message"] = "Pulled the latest commits from origin."
    return snap


def cmd_resolve(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    repo = configured_repo(ctx)
    if not args.args:
        raise SyncError("Pass the conflicted path to resolve.")
    rel = args.args[0]
    side = (args.side or (args.args[1] if len(args.args) > 1 else "") or "").strip().lower()
    if side in {"local", "ours"}:
        checkout = "--ours"
        label = "local (ours)"
        stage = "2"
    elif side in {"repo", "theirs", "incoming"}:
        checkout = "--theirs"
        label = "incoming (theirs)"
        stage = "3"
    else:
        raise SyncError("Side must be ours/local or theirs/repo.")

    unmerged = run_git(repo, ["--literal-pathspecs", "ls-files", "--unmerged", "-z", "--", rel], check=True)
    stages = set()
    for entry in unmerged.stdout.split("\0"):
        metadata, separator, path = entry.partition("\t")
        if separator and path == rel:
            stages.add(metadata.split()[-1])
    if not stages:
        raise SyncError(f"No unmerged versions found for {rel}.")
    if stage in stages:
        run_git(repo, ["--literal-pathspecs", "checkout", checkout, "--", rel], check=True, disk_root=repo)
        run_git(repo, ["--literal-pathspecs", "add", "--", rel], check=True)
    else:
        # Git omits the index stage for the side that deleted the file.
        run_git(repo, ["--literal-pathspecs", "rm", "--", rel], check=True)

    remaining = git_status_fields(repo).get("conflicts") or []
    if not remaining:
        # Finish the merge if one is in progress and everything is staged.
        if (repo / ".git" / "MERGE_HEAD").exists():
            ensure_git_identity(repo)
            run_git(repo, ["commit", "--no-edit"], timeout=20)
    snap = build_snapshot(ctx, fetch=False)
    snap["resolved"] = rel
    snap["side"] = label
    snap["remaining_conflicts"] = remaining
    snap["message"] = f"Resolved {rel} using {label}."
    return snap


def cmd_set_url(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    repo = configured_repo(ctx)
    source_raw = read_source_argument(args)
    kind, value = normalize_source(source_raw)
    if kind != "url":
        raise SyncError("set-url expects a git remote URL.")
    clean_url, cred_file = prepare_git_credentials(ctx, value)
    result = run_git(repo, ["remote", "get-url", "origin"])
    if result.returncode != 0:
        run_git(repo, ["remote", "add", "origin", clean_url], check=True)
    else:
        run_git(repo, ["remote", "set-url", "origin", clean_url], check=True)
    persist_git_credential_helper(repo, cred_file)
    state = load_state(ctx)
    state["repo_url"] = clean_url
    save_state(ctx, state)
    snap = build_snapshot(ctx, fetch=True)
    snap["message"] = f"Origin set to {clean_url}"
    return snap


def open_in_file_manager(target_path: str | Path) -> bool:
    target = Path(target_path).expanduser().resolve()
    if not target.exists() and target.parent.exists():
        target = target.parent
    if not target.exists():
        return False

    uri = target.as_uri()
    devnull = subprocess.DEVNULL
    dbus = shutil.which("dbus-send")
    if dbus:
        try:
            res = subprocess.run(
                [
                    dbus,
                    "--session",
                    "--type=method_call",
                    "--dest=org.freedesktop.FileManager1",
                    "/org/freedesktop/FileManager1",
                    "org.freedesktop.FileManager1.ShowItems",
                    f"array:string:{uri}",
                    "string:",
                ],
                capture_output=True,
                timeout=3,
            )
            if res.returncode == 0:
                return True
        except (subprocess.TimeoutExpired, OSError):
            pass

    for fm, flag in [("nautilus", "--select"), ("dolphin", "--select"), ("nemo", "--no-desktop")]:
        binary = shutil.which(fm)
        if binary:
            try:
                subprocess.Popen(
                    [binary, flag, str(target)],
                    start_new_session=True,
                    stdin=devnull,
                    stdout=devnull,
                    stderr=devnull,
                    close_fds=True,
                )
                return True
            except OSError:
                pass

    xdg_open = shutil.which("xdg-open")
    if xdg_open:
        open_target = target if target.is_dir() else target.parent
        try:
            subprocess.Popen(
                [xdg_open, str(open_target)],
                start_new_session=True,
                stdin=devnull,
                stdout=devnull,
                stderr=devnull,
                close_fds=True,
            )
            return True
        except OSError:
            pass

    return False


def cmd_open(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    raw_path = args.args[0] if args.args else getattr(args, "files", None) or ""
    if not raw_path:
        raise SyncError("No path provided to open.")
    target = Path(raw_path).expanduser()
    if not target.is_absolute():
        try:
            repo = configured_repo(ctx)
        except Exception:
            repo = ctx.default_clone
        inv = collect_inventory(ctx, repo)
        mapped = next((i for i in inv if i["path"] == raw_path), None)
        if mapped and Path(mapped["local_path"]).exists():
            target = Path(mapped["local_path"])
        elif mapped and Path(mapped["repo_path"]).exists():
            target = Path(mapped["repo_path"])
        elif (ctx.home / ".config" / raw_path).exists():
            target = ctx.home / ".config" / raw_path
        elif (ctx.local_bin / raw_path.removeprefix("bin/")).exists():
            target = ctx.local_bin / raw_path.removeprefix("bin/")
        elif (repo / raw_path).exists():
            target = repo / raw_path

    success = open_in_file_manager(target)
    return ok({"opened": str(target), "success": success})


def open_in_terminal(target_path: str | Path) -> bool:
    target = Path(target_path).expanduser().resolve()
    directory = target if target.is_dir() else target.parent
    if not directory.exists() and directory.parent.exists():
        directory = directory.parent
    if not directory.exists():
        return False

    devnull = subprocess.DEVNULL

    # 1. Try omarchy / uwsm-app + xdg-terminal-exec
    if shutil.which("uwsm-app") and shutil.which("xdg-terminal-exec"):
        try:
            subprocess.Popen(
                ["uwsm-app", "--", "xdg-terminal-exec", f"--dir={directory}"],
                start_new_session=True,
                stdin=devnull,
                stdout=devnull,
                stderr=devnull,
                close_fds=True,
            )
            return True
        except OSError:
            pass

    if shutil.which("xdg-terminal-exec"):
        try:
            subprocess.Popen(
                ["xdg-terminal-exec", f"--dir={directory}"],
                start_new_session=True,
                stdin=devnull,
                stdout=devnull,
                stderr=devnull,
                close_fds=True,
            )
            return True
        except OSError:
            pass

    # 2. Try specific terminals
    for term, flag in [("foot", "-D"), ("ghostty", "--working-directory="), ("alacritty", "--working-directory"), ("kitty", "--directory")]:
        binary = shutil.which(term)
        if binary:
            try:
                cmd = [binary, f"{flag}{directory}"] if flag.endswith("=") else [binary, flag, str(directory)]
                subprocess.Popen(
                    cmd,
                    start_new_session=True,
                    stdin=devnull,
                    stdout=devnull,
                    stderr=devnull,
                    close_fds=True,
                )
                return True
            except OSError:
                pass

    return False


def cmd_terminal(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    raw_path = args.args[0] if args.args else getattr(args, "files", None) or ""
    if not raw_path:
        raise SyncError("No path provided to open in terminal.")
    target = Path(raw_path).expanduser()
    if not target.is_absolute():
        try:
            repo = configured_repo(ctx)
        except Exception:
            repo = ctx.default_clone
        inv = collect_inventory(ctx, repo)
        mapped = next((i for i in inv if i["path"] == raw_path), None)
        if mapped and Path(mapped["local_path"]).exists():
            target = Path(mapped["local_path"])
        elif mapped and Path(mapped["repo_path"]).exists():
            target = Path(mapped["repo_path"])
        elif (ctx.home / ".config" / raw_path).exists():
            target = ctx.home / ".config" / raw_path
        elif (ctx.local_bin / raw_path.removeprefix("bin/")).exists():
            target = ctx.local_bin / raw_path.removeprefix("bin/")
        elif (repo / raw_path).exists():
            target = repo / raw_path

    success = open_in_terminal(target)
    return ok({"opened_terminal": str(target), "success": success})


def cmd_hide(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    state = load_state(ctx)
    hidden = list(state.get("hidden") or [])
    keys = list(args.args)
    if args.files:
        keys.extend(p.strip() for p in args.files.split(",") if p.strip())
    if not keys:
        raise SyncError("Provide at least one item to hide.")
    for k in keys:
        if k not in hidden:
            hidden.append(k)
    state["hidden"] = hidden
    save_state(ctx, state)
    snap = build_snapshot(ctx, fetch=False)
    snap["hidden"] = hidden
    snap["message"] = f"Hidden {len(keys)} item{'s' if len(keys) != 1 else ''}."
    return snap


def cmd_unhide(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    state = load_state(ctx)
    hidden = list(state.get("hidden") or [])
    if getattr(args, "all", False) or "all" in args.args:
        count = len(hidden)
        state["hidden"] = []
        save_state(ctx, state)
        snap = build_snapshot(ctx, fetch=False)
        snap["hidden"] = []
        snap["message"] = f"Unhid all {count} item{'s' if count != 1 else ''}."
        return snap
    keys = list(args.args)
    if args.files:
        keys.extend(p.strip() for p in args.files.split(",") if p.strip())
    if not keys:
        raise SyncError("Provide at least one item to unhide, or use --all.")
    remove_set = set(keys)
    state["hidden"] = [
        k
        for k in hidden
        if k not in remove_set
        and f"f:{k}" not in remove_set
        and k.removeprefix("f:") not in remove_set
        and f"s:{k}" not in remove_set
        and k.removeprefix("s:") not in remove_set
        and f"g:{k}" not in remove_set
        and k.removeprefix("g:") not in remove_set
        and f"p:{k}" not in remove_set
        and k.removeprefix("p:") not in remove_set
        and f"t:{k}" not in remove_set
        and k.removeprefix("t:") not in remove_set
        and f"l:{k}" not in remove_set
        and k.removeprefix("l:") not in remove_set
    ]
    save_state(ctx, state)
    snap = build_snapshot(ctx, fetch=False)
    snap["hidden"] = state["hidden"]
    snap["message"] = f"Unhid {len(keys)} item{'s' if len(keys) != 1 else ''}."
    return snap


def listed_plugin_arg(args: argparse.Namespace) -> str:
    pid = args.args[0] if args.args else ""
    if not valid_plugin_id(pid):
        raise SyncError("Pass the id of a plugin from the repo's plugin list.")
    return pid


def cmd_install_plugin(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    """Open Omarchy's own `plugin add` flow for a plugin listed in plugins.json.

    It runs in Omarchy's floating terminal, exactly like Setup > Plugins > Add
    Plugin, so the user sees Omarchy's warning and confirms there. Nothing is
    cloned by this helper, and --yes is never passed.
    """
    pid = listed_plugin_arg(args)
    repo = configured_repo(ctx)
    entry = repo_plugin_list(repo).get(pid)
    if not entry:
        raise SyncError(f"{pid} is not in the repo's plugin list.")
    if not entry["source"]:
        raise SyncError(f"The repo's plugin list has no git source for {pid}. Install it by hand.")
    if os.path.lexists(ctx.config_plugins / pid):
        raise SyncError(f"{pid} is already installed on this machine.")
    if not launch_omarchy_terminal("omarchy-plugin-add " + shlex.quote(entry["source"])):
        raise SyncError(f"Could not open Omarchy's plugin installer. Run: omarchy plugin add {entry['source']}")
    snap = build_snapshot(ctx, fetch=False)
    snap["message"] = f"Opened Omarchy's installer for {entry['name']}. Refresh this panel when it finishes."
    return snap


def reinstall_plugin_command(plugin_dir: Path, backup: Path, source: str) -> str:
    """Shell for Omarchy's terminal: move the plain copy aside, then `plugin add`.

    The trap puts the old copy back whenever no plugin ended up in its place:
    the user declined Omarchy's prompt, the clone failed, or the window closed.
    The copy is moved, never deleted, so a successful reinstall leaves it in
    the backup folder.
    """
    d, b, s = shlex.quote(str(plugin_dir)), shlex.quote(str(backup)), shlex.quote(source)
    return (
        f"( trap '[ -e {d} ] || mv {b} {d}' EXIT HUP INT TERM; "
        f"mkdir -p {shlex.quote(str(backup.parent))} && mv {d} {b} && omarchy-plugin-add {s} )"
    )


def cmd_reinstall_plugin(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    """Replace a plain-file copy of a listed plugin with Omarchy's git install."""
    pid = listed_plugin_arg(args)
    repo = configured_repo(ctx)
    entry = repo_plugin_list(repo).get(pid)
    if not entry:
        raise SyncError(f"{pid} is not in the repo's plugin list.")
    if not entry["source"]:
        raise SyncError(f"The repo's plugin list has no git source for {pid}. Reinstall it by hand.")
    plugin_dir = ctx.config_plugins / pid
    if plugin_dir.is_symlink() or not plugin_dir.is_dir():
        raise SyncError(f"{pid} is not installed here as a plain folder.")
    if is_git_plugin_dir(plugin_dir):
        raise SyncError(f"{pid} is already a git install. Use Update instead.")
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    backup = ctx.home / ".config" / f"omarchy-backup.{stamp}" / "plugins" / pid
    if not launch_omarchy_terminal(reinstall_plugin_command(plugin_dir, backup, entry["source"])):
        raise SyncError(f"Could not open Omarchy's plugin installer. Run: omarchy plugin add {entry['source']}")
    snap = build_snapshot(ctx, fetch=False)
    snap["message"] = (
        f"Opened Omarchy's installer for {entry['name']}. The old copy moves to {backup.parent.parent}. "
        "Refresh this panel when it finishes."
    )
    return snap


def cmd_update_plugin(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    """Open Omarchy's own `plugin update` flow for a git-installed plugin."""
    pid = listed_plugin_arg(args)
    plugin_dir = ctx.config_plugins / pid
    if plugin_dir.is_symlink() or not plugin_dir.is_dir() or not is_git_plugin_dir(plugin_dir):
        raise SyncError(f"{pid} is not a git-installed plugin on this machine.")
    if not launch_omarchy_terminal("omarchy-plugin-update " + shlex.quote(pid)):
        raise SyncError(f"Could not open Omarchy's plugin updater. Run: omarchy plugin update {pid}")
    snap = build_snapshot(ctx, fetch=False)
    snap["message"] = f"Opened Omarchy's updater for {pid}. Refresh this panel when it finishes."
    return snap


# The checks omarchy-plugin-validate runs before an update is kept: Check out
# applies them to the target commit's tree before switching to it.
PLUGIN_KIND_ENTRY_POINTS = {
    "bar": "bar",
    "bar-widget": "barWidget",
    "menu": "menu",
    "overlay": "overlay",
    "panel": "panel",
    "service": "service",
}
BAR_WIDGET_SECTIONS = {"left", "centerBegin", "center", "centerEnd", "tray", "right"}
GIT_FILE_MODES = {"100644", "100755"}


def plugin_tree(plugin_dir: Path, rev: str) -> dict[str, str] | None:
    """Path -> git mode for every file, link and submodule in a commit."""
    listing = run_git(plugin_dir, [*PLUGIN_GIT_SAFE, "ls-tree", "-r", "-z", "--full-tree", rev], timeout=30)
    if listing.returncode != 0:
        return None
    tree: dict[str, str] = {}
    for record in (listing.stdout or "").split("\0"):
        meta, sep, path = record.partition("\t")
        if sep:
            tree[path] = meta.split(" ", 1)[0]
    return tree


def plugin_commit_problem(plugin_dir: Path, commit: str, tree: dict[str, str]) -> str | None:
    """Why `omarchy plugin validate` would reject the plugin at commit, or None."""
    if tree.get("manifest.json") not in GIT_FILE_MODES:
        return "it has no manifest.json"
    shown = run_git(plugin_dir, [*PLUGIN_GIT_SAFE, "show", f"{commit}:manifest.json"], timeout=15)
    try:
        manifest = json.loads(shown.stdout or "") if shown.returncode == 0 else None
    except ValueError:
        manifest = None
    if not isinstance(manifest, dict):
        return "its manifest.json is not valid JSON"
    schema = manifest.get("schemaVersion")
    # Like jq's type-aware `.schemaVersion == 1`: the number 1 or 1.0, never "1" or true.
    if isinstance(schema, bool) or not isinstance(schema, (int, float)) or schema != 1:
        return "its manifest.json has an unsupported or missing schemaVersion (expected 1)"
    for key in ("id", "name", "version", "kinds", "entryPoints"):
        if key not in manifest:
            return f"its manifest.json is missing '{key}'"
    pid = manifest["id"]
    if not valid_plugin_id(pid) or pid.startswith("omarchy."):
        return f"its manifest.json has an invalid plugin id {str(pid)[:60]!r}"
    kinds = manifest["kinds"]
    if not isinstance(kinds, list) or not kinds:
        return "its manifest 'kinds' is not a non-empty array"
    entry_points = manifest["entryPoints"]
    if not isinstance(entry_points, dict):
        return "its manifest 'entryPoints' is not an object"
    bar_widget = manifest.get("barWidget")
    if isinstance(bar_widget, dict) and "defaultSection" in bar_widget:
        section = bar_widget["defaultSection"]
        if not isinstance(section, str) or section not in BAR_WIDGET_SECTIONS:
            return "its manifest 'barWidget.defaultSection' is not a known bar section"
    for entry in entry_points.values():
        if not isinstance(entry, str) or not entry or "\n" in entry or entry.startswith("/") or ".." in entry:
            return f"its manifest has an unsafe entry point {str(entry)[:60]!r}"
        if tree.get(posixpath.normpath(entry)) not in GIT_FILE_MODES:
            return f"its entry point {entry[:60]!r} does not exist"
    for kind, key in PLUGIN_KIND_ENTRY_POINTS.items():
        if kind in kinds and key not in entry_points:
            return f"its kind '{kind}' has no 'entryPoints.{key}'"
    link = next((path for path, mode in tree.items() if mode == "120000"), None)
    if link:
        return f"it contains a symlink ({link[:80]}), which Omarchy does not allow in a plugin"
    return None


def checkout_would_overwrite(plugin_dir: Path, head_tree: dict[str, str], target_tree: dict[str, str]) -> list[str]:
    """Untracked or ignored local paths that switching to target_tree would replace.

    git switch refuses to overwrite an untracked file but silently replaces an
    ignored one (a plugin's local preferences, say). Anything on disk where the
    target puts a file it did not track before counts.
    """
    hits: set[str] = set()
    for path in target_tree:
        if path in head_tree:
            continue
        parts = path.split("/")
        for depth in range(1, len(parts) + 1):
            prefix = "/".join(parts[:depth])
            if prefix in head_tree:
                continue  # tracked here: git replaces it like any other tracked file
            local = plugin_dir / prefix
            if depth < len(parts):
                if local.is_symlink() or (os.path.lexists(local) and not local.is_dir()):
                    hits.add(prefix)  # a file where the target needs a folder
                    break
                continue
            if local.is_dir() and not local.is_symlink():
                # A folder where the target puts a file: only its untracked content is at risk.
                extra = run_git(plugin_dir, [*PLUGIN_GIT_SAFE, "ls-files", "-z", "--others", "--", prefix], timeout=15)
                if extra.returncode != 0 or (extra.stdout or "").strip("\0"):
                    hits.add(prefix)
            elif os.path.lexists(local):
                hits.add(prefix)
    return sorted(hits)


def run_plugin_validator(plugin_dir: Path) -> subprocess.CompletedProcess[str] | None:
    """Omarchy's own validator on the checked-out folder, if it is installed."""
    validator = shutil.which("omarchy-plugin-validate")
    if not validator:
        return None
    try:
        return run_bounded([validator, str(plugin_dir)], timeout=60)
    except subprocess.TimeoutExpired:
        return subprocess.CompletedProcess([validator], 1, "", "timed out")


def cmd_checkout_plugin(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    """Check out the listed commit of a diverged git plugin on a new branch.

    Never a fast-forward and never a reset: the branch this checkout was on
    stays in the repo, so going back is `git switch <old branch>`.
    """
    pid = listed_plugin_arg(args)
    repo = configured_repo(ctx)
    entry = repo_plugin_list(repo).get(pid)
    if not entry or not entry["commit"]:
        raise SyncError(f"The repo's plugin list has no commit for {pid}.")
    plugin_dir = ctx.config_plugins / pid
    if plugin_dir.is_symlink() or not plugin_dir.is_dir() or not is_git_plugin_dir(plugin_dir):
        raise SyncError(f"{pid} is not a git-installed plugin on this machine.")
    commit = entry["commit"]
    if not plugin_has_commit(plugin_dir, commit):
        raise SyncError(f"This checkout of {pid} has never fetched {commit[:7]}. Fetch it in {plugin_dir} first.")
    dirty = run_git(plugin_dir, [*PLUGIN_GIT_SAFE, "status", "--porcelain"], timeout=15)
    if dirty.returncode != 0 or (dirty.stdout or "").strip():
        raise SyncError(f"{pid} has uncommitted changes. Commit or stash them in {plugin_dir} first.")
    previous_branch, previous_commit = plugin_git_branch(plugin_dir), plugin_git_commit(plugin_dir)
    previous = previous_branch or previous_commit[:7]
    branch = f"config-sync/{commit[:7]}"
    if run_git(plugin_dir, ["rev-parse", "--verify", "-q", f"refs/heads/{branch}"], timeout=10).returncode == 0:
        raise SyncError(f"{pid} already has a branch {branch}. Switch to it by hand: git -C {plugin_dir} switch {branch}")
    head_tree, target_tree = plugin_tree(plugin_dir, "HEAD"), plugin_tree(plugin_dir, commit)
    if head_tree is None or target_tree is None:
        raise SyncError(f"Could not read the files of {pid} at {commit[:7]}.")
    problem = plugin_commit_problem(plugin_dir, commit, target_tree)
    if problem:
        raise SyncError(f"Did not check out {pid} at {commit[:7]}: {problem}, so Omarchy would not load it.")
    overwrites = checkout_would_overwrite(plugin_dir, head_tree, target_tree)
    if overwrites:
        raise SyncError(
            f"Did not check out {pid} at {commit[:7]}: it would overwrite {_name_list(overwrites)}, "
            f"which git does not track here. Move them out of {plugin_dir} first."
        )
    run_git(plugin_dir, [*PLUGIN_GIT_SAFE, "switch", "-c", branch, commit], timeout=30, check=True)
    validated = run_plugin_validator(plugin_dir)
    if validated is not None and validated.returncode != 0:
        # Like omarchy-plugin-update: a commit the validator rejects is rolled back.
        back = ["switch", previous_branch] if previous_branch else ["switch", "--detach", previous_commit]
        restored = run_git(plugin_dir, [*PLUGIN_GIT_SAFE, *back], timeout=30).returncode == 0
        if restored:
            run_git(plugin_dir, ["branch", "-D", branch], timeout=10)
        reason = ((validated.stderr or validated.stdout or "").strip().splitlines() or ["rejected"])[-1]
        raise SyncError(
            f"omarchy plugin validate rejected {pid} at {commit[:7]} ({reason[:200]}). "
            + (f"It is back on {previous}." if restored else f"Switch back by hand: git -C {plugin_dir} switch {previous}")
        )
    snap = build_snapshot(ctx, fetch=False)
    snap["message"] = (
        f"{pid} is now on {branch} at {commit[:7]}. Its previous branch {previous} is still there. "
        "Reload the shell to run the new code."
    )
    return snap


MAX_BUNDLE_DIFF_FILES = 40


def cmd_bundle_diff(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    """Per-file diffs for one bundle row (a plugin, hook folder, or bin).

    The snapshot leaves these out to stay small; the panel asks for one bundle
    when its row is opened. Only changed files are returned.
    """
    bundle_id = args.args[0] if args.args else ""
    if not bundle_id or len(bundle_id) > 200:
        raise SyncError("Pass the id of a bundle row.")
    state = load_state(ctx)
    repo = configured_repo(ctx, state)
    diff = annotate_diff(ctx, repo, state)
    bundle = next((b for b in file_bundles(diff["files"]) if b["id"] == bundle_id), None)
    if not bundle:
        raise SyncError(f"No pending changes in {bundle_id}.")
    by_path = {f["path"]: f for f in diff["files"]}
    out = []
    for rel in bundle["files"][:MAX_BUNDLE_DIFF_FILES]:
        item = by_path.get(rel)
        if not item:
            continue
        local_path, repo_path = Path(item["local_path"]), Path(item["repo_path"])
        out.append(
            {
                "path": rel,
                "status": item["status"],
                "removal": bool(item.get("removal")),
                "effect": file_effect(rel, local_path, repo_path, item["status"], local_within=ctx.home, repo_within=repo),
                "preview": unified_preview(local_path, repo_path, local_within=ctx.home, repo_within=repo, status=item["status"]),
            }
        )
    return ok(
        {
            "bundle_diff": {
                "id": bundle_id,
                "files": out,
                "more": max(0, len(bundle["files"]) - MAX_BUNDLE_DIFF_FILES),
            }
        }
    )


def cmd_row_diff(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    """The preview and choice diffs of one file or plugin list row.

    A snapshot over MAX_SNAPSHOT_PREVIEW_BYTES leaves them out of some rows
    (diff_deferred); the panel asks for one row when it is opened.
    """
    kind, row_id = (list(args.args or []) + ["", ""])[:2]
    if kind not in {"f", "l"} or not row_id or len(row_id) > 4096:
        raise SyncError("Pass the kind (f or l) and id of a review row.")
    diff = build_snapshot(ctx, fetch=False).get("diff") or {}
    rows = diff.get("files") if kind == "f" else diff.get("plugin_list")
    key = "path" if kind == "f" else "id"
    row = next((r for r in (rows or []) if r.get(key) == row_id), None)
    if not row:
        raise SyncError(f"No pending changes in {row_id}.")
    return ok(
        {
            "row_diff": {
                "kind": kind,
                "id": row_id,
                "preview": row.get("preview") or "",
                "choices": row.get("choices") or None,
            }
        }
    )


def defer_row_diffs(result: dict[str, Any], budget: int | None = None) -> dict[str, Any]:
    """Keep the snapshot's diffs within a total budget.

    Each preview is capped, but a both-sides file also carries a diff per
    choice, so dozens of large conflicts add up to more than MAX_RESPONSE_BYTES.
    Rows past the budget keep their summary and effect; their preview and
    choice diffs are blanked and flagged diff_deferred for `row-diff`.
    """
    budget = MAX_SNAPSHOT_PREVIEW_BYTES if budget is None else budget
    diff = result.get("diff")
    if not isinstance(diff, dict):
        return result
    rows = [r for key in ("files", "plugin_list") for r in (diff.get(key) or []) if isinstance(r, dict)]
    # Visible rows get the budget first; hidden ones are seen less often.
    rows.sort(key=lambda r: bool(r.get("hidden")))
    spent = 0
    for row in rows:
        choices = row.get("choices") if isinstance(row.get("choices"), dict) else {}
        texts = [row.get("preview") or ""] + [
            c.get(side) or "" for c in choices.values() if isinstance(c, dict) for side in ("here", "repo")
        ]
        cost = sum(len(json.dumps(t, ensure_ascii=False)) for t in texts if t)
        if not cost:
            continue
        if spent + cost <= budget:
            spent += cost
            continue
        row["preview"] = ""
        if choices:
            row["choices"] = {
                name: {**c, "here": "", "repo": ""} if isinstance(c, dict) else c for name, c in choices.items()
            }
        row["diff_deferred"] = True
    return result


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Omarchy config-sync backend")
    parser.add_argument(
        "command",
        choices=[
            "snapshot",
            "connect",
            "disconnect",
            "apply",
            "publish",
            "pull",
            "resolve",
            "set-url",
            "inspect",
            "status",
            "resync",
            "hide",
            "unhide",
            "open",
            "terminal",
            "install-plugin",
            "update-plugin",
            "reinstall-plugin",
            "checkout-plugin",
            "bundle-diff",
            "row-diff",
        ],
    )
    parser.add_argument("args", nargs="*")
    parser.add_argument("--fetch", action="store_true")
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--include-machine", action="store_true")
    parser.add_argument("--files", default=None)
    parser.add_argument("--explicit", action="store_true")
    parser.add_argument("--shortcut", action="append", default=None)
    parser.add_argument("--merge", action="append", default=None)
    parser.add_argument("--plugin", action="append", default=None)
    parser.add_argument("--list-plugin", action="append", default=None)
    parser.add_argument("--theme", action="store_true")
    parser.add_argument("--message", default=None)
    parser.add_argument("--delete-clone", action="store_true")
    parser.add_argument("--side", default=None)
    parser.add_argument("--url", default=None)
    parser.add_argument("--stdin", action="store_true", help="Read input URL from stdin")
    parser.add_argument("--all", action="store_true")
    parser.add_argument("--dry-run", action="store_true")
    return parser


def dispatch(ctx: Context, args: argparse.Namespace) -> dict[str, Any]:
    command = args.command
    if command in {"snapshot", "status", "inspect"}:
        return cmd_snapshot(ctx, args)
    if command == "connect":
        return cmd_connect(ctx, args)
    if command == "disconnect":
        return cmd_disconnect(ctx, args)
    if command == "apply":
        return cmd_apply(ctx, args)
    if command == "publish":
        return cmd_publish(ctx, args)
    if command == "pull":
        return cmd_pull(ctx, args)
    if command == "resync":
        return cmd_resync(ctx, args)
    if command == "resolve":
        return cmd_resolve(ctx, args)
    if command == "set-url":
        return cmd_set_url(ctx, args)
    if command == "hide":
        return cmd_hide(ctx, args)
    if command == "unhide":
        return cmd_unhide(ctx, args)
    if command == "open":
        return cmd_open(ctx, args)
    if command == "terminal":
        return cmd_terminal(ctx, args)
    if command == "install-plugin":
        return cmd_install_plugin(ctx, args)
    if command == "update-plugin":
        return cmd_update_plugin(ctx, args)
    if command == "reinstall-plugin":
        return cmd_reinstall_plugin(ctx, args)
    if command == "checkout-plugin":
        return cmd_checkout_plugin(ctx, args)
    if command == "bundle-diff":
        return cmd_bundle_diff(ctx, args)
    if command == "row-diff":
        return cmd_row_diff(ctx, args)
    raise SyncError(f"Unknown command: {command}")


def compact_snapshot_payload(result: dict[str, Any]) -> dict[str, Any]:
    """Keep plugin/hook/bin trees as bundles only in the panel JSON.

    The in-memory diff still has every file so Apply/Publish can expand a
    bundle. The panel never lists those files individually, and sending them
    (thousands of rows on a well-loaded Omarchy box) exceeds MAX_RESPONSE_BYTES.
    """
    diff = result.get("diff")
    if not isinstance(diff, dict):
        return result
    files = diff.get("files")
    if not isinstance(files, list):
        return result
    kept = [item for item in files if isinstance(item, dict) and not is_bundled_path(str(item.get("path") or ""))]
    out = dict(result)
    new_diff = dict(diff)
    new_diff["files"] = kept
    out["diff"] = new_diff
    return out


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    ctx = Context.from_env()
    try:
        result = dispatch(ctx, args)
    except SyncError as exc:
        result = fail(str(exc), **exc.extra)
    except Exception as exc:  # noqa: BLE001 — CLI must never print a traceback to QML
        result = fail(str(exc) or exc.__class__.__name__)
    if result.get("ok") and isinstance(result.get("diff"), dict):
        result = defer_row_diffs(compact_snapshot_payload(result))
    payload = json.dumps(result, ensure_ascii=False)
    if len(payload.encode("utf-8")) > MAX_RESPONSE_BYTES:
        # Enforce the bound before writing, not after the panel has buffered it all.
        too_large = "Sync response exceeded the maximum size (5MB); the repo has too much changed data to display safely."
        snapshot_keys = {"configured", "sync_state", "status", "inspect", "diff", "hidden"}
        if result.get("ok") and args.command not in {"snapshot", "status", "inspect"}:
            # The operation already ran: still report it, just without the refreshed lists.
            result = {k: v for k, v in result.items() if k not in snapshot_keys}
            result["message"] = f"{result.get('message') or 'Done.'} The panel could not refresh: {too_large}"
            result["snapshot_error"] = too_large
            payload = json.dumps(result, ensure_ascii=False)
        if len(payload.encode("utf-8")) > MAX_RESPONSE_BYTES:
            result = fail(too_large)
            payload = json.dumps(result, ensure_ascii=False)
    sys.stdout.write(payload + "\n")
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
