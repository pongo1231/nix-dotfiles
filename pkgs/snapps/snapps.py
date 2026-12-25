#!/usr/bin/env python3
"""snapps -- browse and prune snapper snapshots.

Usage:
    sudo snapps SNAPSHOT_DIR [PATH]           browse the snapshots in gdu
    sudo snapps --dump SNAPSHOT_DIR [PATH]    print the gdu import JSON
    sudo snapps rm SNAPSHOT_DIR PATH          delete PATH from every snapshot

SNAPSHOT_DIR  directory whose entries are snapshot directories, each holding a
              `snapshot` subvolume (e.g. `/.snapshots` for the root config, or
              `/home/.snapshots` for the home config).
PATH          absolute path, interpreted relative to each snapshot's root,
              i.e. joined as `<SNAPSHOT_DIR>/<entry>/snapshot/<PATH>`.

The browser lists every snapshot with the space that snapshot holds by itself
(what deleting its stale content would free) and lets the user drill into the
individual folders and files that differ from the live subvolume, each with
what deleting it would free.

The `rm` subcommand is the equivalent of the old `snapperS -d SNAPSHOT_DIR rm
--recursive -f PATH`: deletion is recursive and never prompts.  Only paths
inside SNAPSHOT_DIR are modified, so the live filesystem is never touched.

Which entries a snapshot holds on its own is derived from `btrfs send
--no-data` diffs against a temporary read-only snapshot of the live subvolume.
How many bytes deleting one of them would free is derived three ways, none of
which involves btrfs quota:

  default        each file's own extents are read with BTRFS_IOC_TREE_SEARCH_V2
                 (one call per file), so sizes are compression-exact, and
                 sharing is decided by inode identity plus the link/clone
                 operations the stream reported.  Sharing is best-effort for
                 extents shared with unrelated inodes; use --extent-refs when
                 that must be exact.
  --fast         no extent or inode ioctls: sizes come from st_blocks, so a
                 compressed file is counted at its uncompressed size and a
                 renamed file is identified by its path rather than inode
                 generation.
  --extent-refs  additionally reads the global refcount of each extent from the
                 extent tree, which makes sharing exact at the filesystem
                 generation checked before and after the scan -- but walks the
                 extent tree, so it is much slower on a large filesystem.
"""

import argparse
import concurrent.futures
import errno
import fcntl
import hashlib
import json
import os
import re
import signal
import stat
import struct
import subprocess
import sys
import tempfile
import threading
import time
import uuid

BTRFS = "btrfs"
GDU = "gdu"
REF_PREFIX = ".snappers-ref-"
LEGACY_REF_NAME = ".snappers-ref"
CACHE_DIR = "/var/cache/snapps"
LOCK_DIR = "/run/lock"
VERSION = "2.1.0"
# Bumped whenever the way rows are derived changes, so a cache written by an
# older build can never be replayed under newer rules. 6: rows carry the full
# 64-bit Btrfs inode generation (from the inode item), clone coverage is
# interval-based, refs mode is tied to the global filesystem generation, and
# the size column is one of "sizes" (extent-exact bytes), "blocks"
# (st_blocks) or "refs" (extent-exact and refcount-filtered), recorded in the
# header.
CACHE_SCHEMA = 6

# `btrfs receive --dump` operations that prove the path exists in the snapshot
# that was sent.  Everything else (unlink, rmdir, chmod, chown, utimes,
# set_xattr, ...) is either metadata-only or describes a path that only exists
# in the parent, so it can never be reclaimed from the snapshot.
SNAPSHOT_OPS = frozenset(
    {
        b"mkfile",
        b"mkdir",
        b"mknod",
        b"mkfifo",
        b"mksock",
        b"symlink",
        b"update_extent",
        b"truncate",
        b"clone",
        b"fallocate",
        b"encoded_write",
        b"write",
        b"link",
    }
)
# `rename` prints the real name of a newly created entry in `dest=`; its own
# path argument is the stream-local temporary name (`o<ino>-<gen>-<n>`, see
# fs/btrfs/send.c) which never exists on disk.  `symlink`'s and `link`'s
# `dest=` is *not* a new entry -- it is a symlink target string or an already
# existing hard-link target -- so only `rename` belongs here.
DEST_OPS = frozenset({b"rename"})
# Everything else a dump contains (chown, chmod, utimes, unlink, rmdir,
# set_xattr, subvol, ...) carries nothing this tool collects, so those lines
# never reach the tokenizer.
OPS_OF_INTEREST = SNAPSHOT_OPS | DEST_OPS

# An escape is always a backslash plus one following byte (`\ `, `\\`, `\n`,
# `\012`), so a token is a run of escapes and non-space bytes.  Consuming `\X`
# pairs is what keeps `\\` + the alignment space (a name ending in a backslash)
# apart from `\ ` (a space inside a name).
_TOKEN_PATTERN = re.compile(rb"(?:\\[\s\S]|[^ ])+")
_ESCAPE_PATTERN = re.compile(rb"\\([0-7]{3}|.)", re.DOTALL)
_ESCAPE_BYTES = {
    0x61: 0x07,  # \a
    0x62: 0x08,  # \b
    0x65: 0x1B,  # \e
    0x66: 0x0C,  # \f
    0x6E: 0x0A,  # \n
    0x72: 0x0D,  # \r
    0x74: 0x09,  # \t
    0x76: 0x0B,  # \v
    0x20: 0x20,  # \  (space)
    0x5C: 0x5C,  # \\
}


def _split_escaped(data: bytes) -> list:
    """Escape-aware split on the spaces that separate the fields.

    Runs in C: the per-byte Python loop this replaced made every pipeline
    serialise on the GIL, which is the difference between minutes and hours for
    a 64-snapshot `/home`.
    """
    return _TOKEN_PATTERN.findall(data)


def _unescape(raw: bytes) -> bytes:
    """Undo `string_print_escape_special` (see common/string-utils.c)."""
    if b"\\" not in raw:
        return raw

    def replace(match):
        text = match.group(1)
        if len(text) == 3 and text.isdigit():
            value = int(text, 8)
            if value > 255:
                raise SnappsError("malformed btrfs octal escape in dump line")
            return bytes((value,))
        return _ESCAPE_BYTES.get(text[0], text[0]).to_bytes(1, "big")

    return _ESCAPE_PATTERN.sub(replace, raw)


class SnappsError(Exception):
    """A fatal, user-visible failure."""


class SnappsInterrupt(BaseException):
    """Raised by the signal handler so normal finally blocks can clean up."""

    def __init__(self, signum: int):
        super().__init__(f"interrupted by signal {signum}")
        self.signum = signum


# --------------------------------------------------------------------------
# snapper / btrfs helpers
# --------------------------------------------------------------------------


def stderr_of(result: subprocess.CompletedProcess) -> str:
    return result.stderr.decode(errors="replace").strip()


def _path_digest(path: str, length: int = 64) -> str:
    return hashlib.sha256(os.fsencode(os.path.abspath(path))).hexdigest()[:length]


def _is_snapshot_name(name: str) -> bool:
    return name.isascii() and name.isdigit()


def is_ref_name(name: str) -> bool:
    return name == LEGACY_REF_NAME or name.startswith(REF_PREFIX)


class _SignalGuard:
    """Turn SIGINT/SIGTERM/SIGHUP into an exception for finally cleanup.

    The handler only raises.  All process/subprocess/lock cleanup happens in
    normal finally blocks, never inside the signal handler.
    """

    SIGNALS = (signal.SIGINT, signal.SIGTERM, signal.SIGHUP)

    def __init__(self):
        self._old = {}

    def __enter__(self):
        if threading.current_thread() is not threading.main_thread():
            return self
        for signum in self.SIGNALS:
            try:
                self._old[signum] = signal.getsignal(signum)
                signal.signal(signum, _raise_signal)
            except (OSError, ValueError):
                pass
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        for signum, handler in self._old.items():
            try:
                signal.signal(signum, handler)
            except (OSError, ValueError):
                pass
        return False


def _raise_signal(signum, _frame) -> None:
    raise SnappsInterrupt(signum)


class SnapshotLock:
    """Serialize snapps operations for one SNAPSHOT_DIR."""

    def __init__(self, snapshot_dir: str):
        name = f"snapps-{_path_digest(snapshot_dir, 32)}.lock"
        self.path = os.path.join(LOCK_DIR, name)
        self._fd = None

    def __enter__(self):
        try:
            os.makedirs(LOCK_DIR, mode=0o755, exist_ok=True)
            fd = os.open(
                self.path,
                os.O_CREAT | os.O_RDWR | os.O_CLOEXEC | os.O_NOFOLLOW,
                0o600,
            )
        except OSError as error:
            raise SnappsError(
                f"cannot open lock {self.path}: {error.strerror}"
            ) from None
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError as error:
            os.close(fd)
            if error.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise SnappsError(
                    f"another snapps is already operating on this snapshot directory"
                ) from None
            raise SnappsError(
                f"cannot lock {self.path}: {error.strerror}"
            ) from None
        self._fd = fd
        return self

    def __exit__(self, _exc_type, _exc, _tb):
        if self._fd is not None:
            try:
                fcntl.flock(self._fd, fcntl.LOCK_UN)
            finally:
                os.close(self._fd)
                self._fd = None
        return False


def _check_euid() -> None:
    if os.geteuid() != 0:
        raise SnappsError("must be run as root")


def is_subvolume(path: str) -> bool:
    """Whether `path` is a btrfs subvolume (requires root, like the rest)."""
    try:
        return (
            subprocess.run(
                [BTRFS, "subvolume", "show", path],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            ).returncode
            == 0
        )
    except OSError as error:
        raise SnappsError(
            f"cannot run {BTRFS} subvolume show: {error.strerror}"
        ) from None


def subvolume_info(path: str) -> dict:
    """Parsed `btrfs subvolume show` output; raises on command failure."""
    try:
        result = subprocess.run(
            [BTRFS, "subvolume", "show", path],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        raise SnappsError(
            f"cannot run {BTRFS} subvolume show: {error.strerror}"
        ) from None
    if result.returncode != 0:
        detail = stderr_of(result)
        raise SnappsError(
            f"cannot inspect btrfs subvolume {path}: "
            f"{detail or f'{BTRFS} exited {result.returncode}'}"
        )
    info = {}
    for line in result.stdout.decode(errors="replace").splitlines():
        key, sep, value = line.partition(":")
        if sep:
            info[key.strip()] = value.strip()
    return info


def subvolume_generation(path: str) -> int:
    info = subvolume_info(path)
    try:
        return int(info["Generation"])
    except (KeyError, ValueError):
        raise SnappsError(f"cannot read the generation of {path}") from None


def set_subvolume_ro(snapshot_root: str, readonly: bool) -> subprocess.CompletedProcess:
    """Set the `ro` property of a snapshot subvolume."""
    return subprocess.run(
        [
            BTRFS,
            "property",
            "set",
            "-ts",
            snapshot_root,
            "ro",
            "true" if readonly else "false",
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
    )


def _proc_fd_path(fd: int) -> str:
    # This path is passed to `btrfs` subprocesses. `/proc/self` inside a
    # subprocess refers to btrfs, which does not inherit the O_CLOEXEC Python
    # fd, so use the parent process's fd path.
    return f"/proc/{os.getpid()}/fd/{fd}"


def set_subvolume_ro_fd(fd: int, readonly: bool) -> subprocess.CompletedProcess:
    return set_subvolume_ro(_proc_fd_path(fd), readonly)


def subvolume_is_readonly_fd(fd: int):
    return subvolume_is_readonly(_proc_fd_path(fd))


def subvolume_is_readonly(path: str):
    """True/False for a subvolume's ro property, or None when unknown."""
    try:
        result = subprocess.run(
            [BTRFS, "property", "get", "-ts", path, "ro"],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    for line in result.stdout.decode(errors="replace").splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() == "ro":
            value = value.strip().lower()
            if value in ("true", "false"):
                return value == "true"
    return None


def is_subvolume_fd(fd: int) -> bool:
    return is_subvolume(_proc_fd_path(fd))


def _open_snapshot_root(snapshot_dir: str, name: str):
    """Open `<snapshot_dir>/<name>/snapshot` with O_NOFOLLOW at every step."""
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        snapdir_fd = os.open(snapshot_dir, flags)
    except OSError:
        return None
    try:
        try:
            name_fd = os.open(name, flags, dir_fd=snapdir_fd)
        except OSError:
            return None
        try:
            try:
                return os.open("snapshot", flags, dir_fd=name_fd)
            except OSError:
                return None
        finally:
            os.close(name_fd)
    finally:
        os.close(snapdir_fd)


def _open_parent_for_removal(
    root_fd: int, relative: str, root_dev: int, root_real: str, mount_points
):
    parts = relative.lstrip("/").split("/")
    if not parts or any(part in ("", ".", "..") for part in parts):
        raise SnappsError(f"invalid path inside snapshot: {relative!r}")
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    parent_fd = os.dup(root_fd)
    try:
        for part in parts[:-1]:
            try:
                child_fd = os.open(part, flags, dir_fd=parent_fd)
            except OSError as error:
                raise SnappsError(
                    f"cannot safely resolve parent of {relative}: "
                    f"{error.strerror}"
                ) from None
            os.close(parent_fd)
            parent_fd = child_fd
            _check_removable_dir(parent_fd, root_dev, root_real, mount_points)
        return parent_fd, parts[-1]
    except BaseException:
        os.close(parent_fd)
        raise


def _fd_is_mount(fd: int, root_real: str, mount_points) -> bool:
    try:
        path = os.readlink(_proc_fd_path(fd))
    except OSError:
        return False
    if path.endswith(" (deleted)"):
        path = path[: -len(" (deleted)")]
    return path in mount_points and path != root_real


def _check_removable_dir(fd: int, root_dev: int, root_real: str, mount_points) -> None:
    st = os.fstat(fd)
    if not stat.S_ISDIR(st.st_mode):
        raise SnappsError("path changed from a directory during removal")
    if st.st_dev != root_dev:
        raise SnappsError("refusing to cross a filesystem boundary")
    if _fd_is_mount(fd, root_real, mount_points):
        raise SnappsError("refusing to cross a nested mount point")
    if st.st_ino == 256 and is_subvolume_fd(fd):
        raise SnappsError("refusing to descend into a nested btrfs subvolume")


def _validate_tree_at(
    parent_fd: int, name: str, root_dev: int, root_real: str, mount_points
) -> None:
    """Reject nested subvolumes/mounts before any deletion mutates the tree."""
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        child_fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError as error:
        try:
            st2 = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st2.st_mode) or not stat.S_ISDIR(st2.st_mode):
            return
        raise SnappsError(f"cannot inspect directory during removal: {error.strerror}")
    try:
        _check_removable_dir(child_fd, root_dev, root_real, mount_points)
        for child in os.listdir(child_fd):
            _validate_tree_at(child_fd, child, root_dev, root_real, mount_points)
    finally:
        os.close(child_fd)


def _remove_tree_at(
    parent_fd: int, name: str, root_dev: int, root_real: str, mount_points
) -> None:
    """Remove one directory entry without following symlinks or crossing subvols."""
    try:
        st = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
    except FileNotFoundError:
        return
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        os.unlink(name, dir_fd=parent_fd)
        return
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_CLOEXEC | os.O_NOFOLLOW
    try:
        child_fd = os.open(name, flags, dir_fd=parent_fd)
    except OSError as error:
        try:
            st2 = os.stat(name, dir_fd=parent_fd, follow_symlinks=False)
        except FileNotFoundError:
            return
        if stat.S_ISLNK(st2.st_mode) or not stat.S_ISDIR(st2.st_mode):
            os.unlink(name, dir_fd=parent_fd)
            return
        raise SnappsError(f"cannot open directory for removal: {error.strerror}")
    try:
        _check_removable_dir(child_fd, root_dev, root_real, mount_points)
        try:
            children = os.listdir(child_fd)
        except OSError as error:
            raise SnappsError(f"cannot list directory for removal: {error.strerror}") from None
        for child in children:
            _remove_tree_at(
                child_fd, child, root_dev, root_real, mount_points
            )
    finally:
        os.close(child_fd)
    os.rmdir(name, dir_fd=parent_fd)


def snapshot_relative_path(raw: str) -> str:
    """Validate PATH and normalise it to a path rooted at '/'."""
    if not raw.startswith("/"):
        raise ValueError(f"PATH must be absolute: {raw!r}")
    parts = [part for part in raw.split("/") if part not in ("", ".")]
    if not parts:
        raise ValueError("refusing to operate on the snapshot root")
    if ".." in parts:
        raise ValueError(f"PATH must not contain '..': {raw!r}")
    return "/" + "/".join(parts)


def resolves_inside(path: str, root: str) -> bool:
    """Whether `path` stays inside `root` once symlinks are resolved.

    The lexical `PATH.startswith(root)` checks in this file cannot see a
    symlink *inside* a snapshot, which would otherwise redirect a deletion into
    the live filesystem -- exactly what this tool promises never to touch.
    """
    resolved = os.path.realpath(path)
    root = os.path.realpath(root)
    prefix = root if root.endswith(os.sep) else root + os.sep
    return resolved == root or resolved.startswith(prefix)


def snapshot_sort_key(name: str) -> tuple:
    return (
        (0, int(name), "")
        if _is_snapshot_name(name)
        else (1, 0, name)
    )


# --------------------------------------------------------------------------
# snapshot discovery
# --------------------------------------------------------------------------


class Snapshot:
    __slots__ = ("id", "root", "gen")

    def __init__(self, snapshot_id: str, root: str, gen):
        self.id = snapshot_id
        self.root = root
        self.gen = gen


def load_snapshots(snapshot_dir: str) -> list:
    """Every numbered `<SNAPSHOT_DIR>/<n>/snapshot` subvolume, oldest first."""
    try:
        entries = os.listdir(snapshot_dir)
    except OSError as error:
        raise SnappsError(f"cannot read {snapshot_dir}: {error.strerror}") from None
    snapshots = []
    for name in entries:
        if not _is_snapshot_name(name):
            continue
        name_path = os.path.join(snapshot_dir, name)
        root = os.path.join(name_path, "snapshot")
        if os.path.islink(name_path) or os.path.islink(root):
            continue
        try:
            st = os.lstat(root)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
            continue
        info = subvolume_info(root)
        if not info:
            raise SnappsError(f"cannot inspect snapshot {root}: no subvolume data")
        snapshots.append(Snapshot(name, root, info.get("Generation")))
    snapshots.sort(key=lambda snap: int(snap.id))
    return snapshots


def ref_path(snapshot_dir: str) -> str:
    """Unique temporary reference path for one SNAPSHOT_DIR.

    The name is scoped to the snapshot directory so `/home` and `/var/lib`
    configs on the same filesystem cannot delete each other's reference.  A
    reference is normally on the mount point (outside the live subvolume); if
    the live subvolume itself is the mount root there is nowhere else on that
    filesystem to put it, so it is a hidden, unique nested subvolume that the
    stream parser excludes by name.
    """
    live = os.path.dirname(snapshot_dir)
    name = f"{REF_PREFIX}{_path_digest(snapshot_dir, 16)}"
    return os.path.join(mount_point_of(live), name)


def _unescape_mountinfo(field: str) -> str:
    out = []
    i = 0
    length = len(field)
    while i < length:
        char = field[i]
        if char == "\\" and i + 3 < length and field[i + 1 : i + 4].isdigit():
            out.append(chr(int(field[i + 1 : i + 4], 8)))
            i += 4
        else:
            out.append(char)
            i += 1
    return "".join(out)


def _mount_points() -> set:
    points = set()
    try:
        with open("/proc/self/mountinfo", "r", errors="replace") as mountinfo:
            for line in mountinfo:
                fields = line.split(" ")
                if len(fields) >= 5:
                    points.add(_unescape_mountinfo(fields[4]))
    except OSError as error:
        raise SnappsError(
            f"cannot read /proc/self/mountinfo: {error.strerror}"
        ) from None
    return points


def mount_point_of(path: str) -> str:
    """Longest mount point prefix of `path`, from /proc/self/mountinfo."""
    target = os.path.realpath(path)
    best = "/"
    for point in _mount_points():
        if target == point or target.startswith(point.rstrip("/") + "/"):
            if len(point) > len(best):
                best = point
    return best


# --------------------------------------------------------------------------
# reference snapshot lifecycle
# --------------------------------------------------------------------------

_active_ref = [None]
# In-flight `btrfs send`/`receive` processes.  They keep the reference
# subvolume busy, so cleanup has to terminate them before it can delete it.
_active_children = set()
_children_lock = threading.RLock()


def _terminate_children(children) -> None:
    children = [child for child in children if child is not None]
    for child in children:
        try:
            if child.poll() is None:
                child.kill()
        except OSError:
            pass
    for child in children:
        try:
            child.wait(timeout=5)
        except OSError:
            pass
        except subprocess.TimeoutExpired:
            try:
                child.kill()
                child.wait(timeout=5)
            except (OSError, subprocess.TimeoutExpired):
                pass


def _kill_active_children() -> None:
    with _children_lock:
        children = list(_active_children)
    _terminate_children(children)


def _delete_ref(path: str) -> bool:
    """Delete our read-only reference subvolume, warning on failure."""
    if not os.path.lexists(path):
        return True
    try:
        st = os.lstat(path)
    except OSError as error:
        _progress(f"warning: cannot inspect reference {path}: {error.strerror}")
        return False
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
        _progress(f"warning: refusing to delete non-directory reference {path}")
        return False
    try:
        subvolume = is_subvolume(path)
    except SnappsError as error:
        _progress(f"warning: cannot inspect reference {path}: {error}")
        return False
    if not subvolume:
        _progress(f"warning: refusing to delete non-subvolume {path}")
        return False
    if subvolume_is_readonly(path) is not True:
        _progress(
            f"warning: refusing to delete writable or unknown reference {path}"
        )
        return False
    try:
        result = subprocess.run(
            [BTRFS, "subvolume", "delete", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        _progress(f"warning: cannot delete reference {path}: {error.strerror}")
        return False
    if result.returncode != 0:
        _progress(
            f"warning: could not delete reference {path}: {stderr_of(result)}"
        )
        return False
    if os.path.lexists(path):
        _progress(f"warning: reference {path} still exists after delete")
        return False
    return True


def _cleanup_ref() -> None:
    path = _active_ref[0]
    if path is None:
        return
    if _delete_ref(path):
        _active_ref[0] = None
    else:
        _progress(f"warning: reference snapshot {path} was left behind")


def create_ref(ref: str, live: str) -> None:
    if os.path.lexists(ref):
        try:
            st = os.lstat(ref)
        except OSError as error:
            raise SnappsError(
                f"cannot inspect reference path {ref}: {error.strerror}"
            ) from None
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise SnappsError(
                f"{ref} exists and is not a btrfs subvolume; snapps uses that "
                "name for its temporary read-only reference snapshot and will "
                "not touch anything else."
            )
        if not is_subvolume(ref):
            raise SnappsError(
                f"{ref} exists and is not a btrfs subvolume; snapps uses that "
                "name for its temporary read-only reference snapshot and will "
                "not touch anything else."
            )
        if subvolume_is_readonly(ref) is not True:
            raise SnappsError(
                f"{ref} exists and is writable (or its ro property is unknown); "
                "refusing to delete it as a stale reference"
            )
        # A reference can be left behind by a killed run, and it pins a copy of
        # the live data taken when it was made, so it has to go -- but say so
        # rather than quietly reclaiming somebody else's snapshot.
        _progress(
            f"removing the stale read-only reference snapshot at {ref} left "
            f"behind by an earlier run (it holds a copy of {live} from when it "
            "was created)"
        )
        if not _delete_ref(ref):
            raise SnappsError(f"cannot remove stale reference snapshot {ref}")
    _active_ref[0] = ref
    try:
        result = subprocess.run(
            [BTRFS, "subvolume", "snapshot", "-r", live, ref],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
        )
    except OSError as error:
        _cleanup_ref()
        raise SnappsError(
            f"cannot start {BTRFS} snapshot for {live}: {error.strerror}"
        ) from None
    if result.returncode != 0:
        _cleanup_ref()
        raise SnappsError(f"cannot snapshot {live}: {stderr_of(result)}")


def remove_ref(ref: str) -> bool:
    if _delete_ref(ref):
        if _active_ref[0] == ref:
            _active_ref[0] = None
        return True
    _progress(f"warning: reference snapshot {ref} was left behind")
    return False


# --------------------------------------------------------------------------
# btrfs send / receive --dump parsing
# --------------------------------------------------------------------------


def _parse_dump_line(line: bytes):
    """(title, tokens) of one dump line, or None when the line is unusable."""
    if len(line) < 16:
        return None
    title = line[:16].strip()
    tokens = _split_escaped(line[16:].rstrip(b"\r\n"))
    if not tokens:
        return None
    return title, tokens


def _relative(path: str, subvol_name: str):
    """Strip the send stream's `./<subvolume>/` prefix; None when unusable."""
    prefix = "./" + subvol_name + "/"
    if path.startswith(prefix):
        path = path[len(prefix) :]
    elif path.startswith("./"):
        parts = path.split("/", 2)
        path = parts[2] if len(parts) > 2 else ""
    # Everything below is joined onto a snapshot root and passed to lstat, so
    # only plain, single-slash-separated names may get through.
    if not path or path.startswith("/"):
        return None
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts) or is_ref_name(parts[0]):
        return None
    return path


def diff_paths(ref: str, root: str, subvol_name: str, progress=None):
    """Paths the snapshot `root` holds that the reference does not have.

    `btrfs send --no-data -p REF ROOT` emits a metadata-only stream describing
    exactly the difference between the two subvolumes; `btrfs receive --dump`
    turns it into one text line per operation.  Paths that only exist in the
    reference show up as unlink/rmdir and are deliberately ignored: they are
    live data, not reclaimable snapshot content.

    Returns `(paths, shared, cloned)`: `shared` are the paths that the stream
    announced with a `link` operation -- entries pointing at an inode some other
    path already references (a hard link added inside the snapshot, or -- very
    commonly -- a file that was *renamed in the live subvolume* after the
    snapshot, which the kernel reports as `link ./s/old-name dest=new-name`).
    `cloned` maps a path to a list of `(offset, length)` intervals reported by
    the stream's `clone` operations.  Deletion coverage requires those intervals
    to cover the whole file; partial clones are not treated as fully shared.
    """
    err_send = tempfile.TemporaryFile()
    err_recv = tempfile.TemporaryFile()
    paths = set()
    shared = set()
    cloned = {}
    send = None
    recv = None
    try:
        try:
            send = subprocess.Popen(
                [BTRFS, "send", "--no-data", "-p", ref, root],
                stdout=subprocess.PIPE,
                stderr=err_send,
            )
        except OSError as error:
            raise SnappsError(
                f"cannot start {BTRFS} send for {root}: {error.strerror}"
            ) from None
        with _children_lock:
            _active_children.add(send)
        try:
            try:
                recv = subprocess.Popen(
                    [BTRFS, "receive", "--dump"],
                    stdin=send.stdout,
                    stdout=subprocess.PIPE,
                    stderr=err_recv,
                )
            except OSError as error:
                raise SnappsError(
                    f"cannot start {BTRFS} receive --dump for {root}: "
                    f"{error.strerror}"
                ) from None
            finally:
                send.stdout.close()
            with _children_lock:
                _active_children.add(recv)
            with recv.stdout:
                lines = 0
                for line in recv.stdout:
                    lines += 1
                    if not lines & 8191 and progress is not None:
                        progress.add_lines(lines)
                        lines = 0
                    # A dump is mostly chown/chmod/utimes/unlink lines that
                    # carry nothing we collect: keeping them out of the
                    # tokenizer roughly halves the parsing cost.
                    if line[:16].strip() not in OPS_OF_INTEREST:
                        continue
                    parsed = _parse_dump_line(line)
                    if parsed is None:
                        continue
                    title, tokens = parsed
                    # Must run before the filter below: `rename` is not a data
                    # operation, yet it carries the only real name a new
                    # directory, symlink, empty file or special file ever gets
                    # in the stream.
                    if title in DEST_OPS:
                        for token in tokens[1:]:
                            if token.startswith(b"dest="):
                                dest = _relative(
                                    os.fsdecode(_unescape(token[5:])), subvol_name
                                )
                                if dest is not None:
                                    paths.add(dest)
                    if title not in SNAPSHOT_OPS:
                        continue
                    relative = _relative(
                        os.fsdecode(_unescape(tokens[0])), subvol_name
                    )
                    if relative is None:
                        continue
                    paths.add(relative)
                    if title == b"link":
                        shared.add(relative)
                    elif title == b"clone":
                        length = _token_int(tokens[1:], b"len=")
                        offset = _token_int(tokens[1:], b"offset=")
                        if length is not None and offset is not None and length > 0:
                            cloned.setdefault(relative, []).append((offset, length))
                if lines and progress is not None:
                    progress.add_lines(lines)
            recv.wait()
            send.wait()
            # `btrfs receive --dump` stops reading the moment it consumes the
            # end-of-stream marker (common/send-stream.c breaks out of the read
            # loop there), so a `btrfs send` that still had the tail of its
            # final block queued is killed by SIGPIPE even though the dump is
            # complete.  A genuine failure always shows up somewhere else: a
            # truncated stream makes receive exit non-zero ("unexpected EOF in
            # stream" / "failed to dump the send stream"), and a real send error
            # is a status that is neither 0 nor SIGPIPE.
            if recv.returncode != 0 or send.returncode not in (0, -signal.SIGPIPE):
                raise SnappsError(
                    f"cannot diff {root} against {ref}: "
                    f"send(rc={send.returncode}) {_read_tempfile(err_send).strip()} "
                    f"receive(rc={recv.returncode}) "
                    f"{_read_tempfile(err_recv).strip()}"
                )
        except BaseException:
            _terminate_children((recv, send))
            raise
        finally:
            with _children_lock:
                if send is not None:
                    _active_children.discard(send)
                if recv is not None:
                    _active_children.discard(recv)
    finally:
        err_send.close()
        err_recv.close()
    return paths, shared, cloned


def _token_int(tokens, prefix: bytes):
    """Value of the first `prefix<decimal>` token, or None."""
    for token in tokens:
        if token.startswith(prefix):
            try:
                return int(token[len(prefix) :])
            except ValueError:
                return None
    return None


def _read_tempfile(handle) -> str:
    handle.seek(0)
    return handle.read().decode(errors="replace")


# --------------------------------------------------------------------------
# btrfs extent ioctls: compression-exact sizes and global sharing
# --------------------------------------------------------------------------
#
# The metadata stream says *which* entries a snapshot holds on its own; it says
# nothing about how many bytes deleting one of them would free.  Two facts are
# needed for that, and `st_blocks` gets neither of them right:
#
#   * how many bytes a file's extents occupy on disk, compression included, and
#   * whether anything else on the filesystem references those extents.
#
# Both come from `BTRFS_IOC_TREE_SEARCH_V2`, the ioctl compsize is built on.
# For a size it is one call against the file's own subvolume tree, pinned to
# that inode's EXTENT_DATA items, reading `disk_num_bytes` of each
# `btrfs_file_extent_item`.  For sharing it is one call per extent into the
# extent tree, reading `btrfs_extent_item.refs`, the global reference count:
# `refs == 1` means nothing else references those bytes, so deleting the entry
# frees them.  Quota is never involved, and no file data is read.
#
# The extent-tree calls dominate (one random descent each), so they are issued
# in bytenr order, `_BTRFS_SEARCH_BATCH` extents per ioctl, which turns them
# into sequential leaf reads instead of one random descent per extent, and
# their results are cached by bytenr across snapshots -- the same extents recur
# in every snapshot that shares them.
#
# The ioctl needs root (EPERM otherwise) and a btrfs file; `extent_support()`
# probes for it once per run and the `st_blocks` heuristic is used when it is
# unavailable, or when `--fast` asks for it.

_BTRFS_IOCTL_MAGIC = 0x94
# struct btrfs_ioctl_search_key: 7 * u64 + 4 * u32 + 4 * u64.
_BTRFS_SEARCH_KEY_FMT = "<7Q4I4Q"
_BTRFS_SEARCH_KEY_SIZE = 104
# struct btrfs_ioctl_search_header: transid, objectid, offset, type, len.
_BTRFS_SEARCH_HDR_FMT = "<QQQII"
_BTRFS_SEARCH_HDR_SIZE = 32
# struct btrfs_extent_item: refs, generation, flags.
_BTRFS_EXTENT_ITEM_SIZE = 24
# struct btrfs_file_extent_item, up to and including `type`.
_BTRFS_FILE_EXTENT_HDR_FMT = "<QQBBHB"
_BTRFS_FILE_EXTENT_HDR_SIZE = 21
# ... and the full packed struct, which is what a non-inline extent needs.
_BTRFS_FILE_EXTENT_SIZE = 53
_BTRFS_FILE_EXTENT_NUM_BYTES_OFFSET = 45
_BTRFS_INODE_ITEM_KEY = 1
_BTRFS_EXTENT_DATA_KEY = 108
_BTRFS_EXTENT_ITEM_KEY = 168
_BTRFS_SHARED_DATA_REF_KEY = 184
_BTRFS_EXTENT_TREE = 2
_BTRFS_FILE_EXTENT_INLINE = 0
# _IOWR(BTRFS_IOCTL_MAGIC, 17, struct btrfs_ioctl_search_args_v2): the flexible
# buffer member makes the struct 112 bytes (the 104-byte key plus buf_size).
_BTRFS_IOC_TREE_SEARCH_V2 = 0xC0709411
_BTRFS_SEARCH_BATCH = 512
_BTRFS_SEARCH_BUF = 1 << 16
# bytenr -> refs for the whole run.  The cap keeps a 64-snapshot run bounded.
# Access is protected by _ref_lock; clearing is done before a caller snapshots
# the values it needs, and callers keep their own local answers so a concurrent
# clear can only cost time.
_REF_CACHE_LIMIT = 1 << 21
# A run of the tree is only worth it while it is still answering questions:
# the walk stops as soon as every wanted bytenr in the range has an answer, and
# this is the safety net for the case where it cannot (a wanted bytenr that no
# longer has an extent item, so the walk has to reach the end of the range).
# Exceeding it fails loudly rather than crawling.
_REF_SCAN_LIMIT = 50_000_000
_ref_cache: dict = {}
_ref_lock = threading.Lock()


def _iter_search(
    fd: int,
    tree: int,
    min_objectid: int,
    max_objectid: int,
    min_type: int,
    max_type: int,
    count: int = _BTRFS_SEARCH_BATCH,
    buf_size: int = _BTRFS_SEARCH_BUF,
):
    """Yield `(objectid, offset, type, item)` for a key range, paging correctly.

    Btrfs keys sort by `(objectid, type, offset)`. The search key only exposes a
    type range, so paging must advance a full `(objectid, type, offset)` cursor:
    advancing offset alone repeats items when several types share an objectid,
    and advancing objectid alone skips items. `nr_items` is the number of items
    that fit; a full buffer can return fewer than `count` while more remain, so
    only a zero count means exhaustion.
    """
    if min_type > max_type:
        raise ValueError("_iter_search requires min_type <= max_type")
    max_offset = (1 << 64) - 1
    cursor_objectid, cursor_type, cursor_offset = min_objectid, min_type, 0
    while True:
        key = struct.pack(
            _BTRFS_SEARCH_KEY_FMT,
            tree,
            cursor_objectid,
            max_objectid,
            cursor_offset,
            max_offset,
            0,
            (1 << 64) - 1,
            cursor_type,
            max_type,
            count,
            0,
            0,
            0,
            0,
            0,
        )
        buffer = bytearray(_BTRFS_SEARCH_KEY_SIZE + 8 + buf_size)
        buffer[:_BTRFS_SEARCH_KEY_SIZE] = key
        struct.pack_into("<Q", buffer, _BTRFS_SEARCH_KEY_SIZE, buf_size)
        fcntl.ioctl(fd, _BTRFS_IOC_TREE_SEARCH_V2, buffer, True)
        found = struct.unpack_from(_BTRFS_SEARCH_KEY_FMT, buffer, 0)[9]
        data = bytes(buffer[_BTRFS_SEARCH_KEY_SIZE + 8 :])
        position = 0
        last = None
        parsed = 0
        for _ in range(found):
            if position + _BTRFS_SEARCH_HDR_SIZE > len(data):
                break
            _transid, objectid, offset, item_type, length = struct.unpack_from(
                _BTRFS_SEARCH_HDR_FMT, data, position
            )
            position += _BTRFS_SEARCH_HDR_SIZE
            if position + length > len(data):
                break
            item = data[position : position + length]
            position += length
            last = (objectid, item_type, offset)
            parsed += 1
            yield objectid, offset, item_type, item
        if found == 0:
            return
        if last is None or parsed != found:
            raise SnappsError(
                "btrfs tree search returned a truncated result buffer"
            )
        last_objectid, last_type, last_offset = last
        if last_offset < max_offset:
            cursor_objectid, cursor_type, cursor_offset = (
                last_objectid,
                last_type,
                last_offset + 1,
            )
        elif last_type < max_type:
            cursor_objectid, cursor_type, cursor_offset = (
                last_objectid,
                last_type + 1,
                0,
            )
        elif last_objectid >= max_objectid:
            return
        else:
            cursor_objectid, cursor_type, cursor_offset = (
                last_objectid + 1,
                min_type,
                0,
            )


def _file_extent_record(item, offset: int):
    """Decode a non-inline data extent, or None for inline/hole/malformed."""
    if len(item) < _BTRFS_FILE_EXTENT_HDR_SIZE:
        return None
    _generation, _ram, _comp, _enc, _other, kind = struct.unpack_from(
        _BTRFS_FILE_EXTENT_HDR_FMT, item, 0
    )
    if kind == _BTRFS_FILE_EXTENT_INLINE or len(item) < _BTRFS_FILE_EXTENT_SIZE:
        return None
    bytenr, disk_num_bytes = struct.unpack_from(
        "<QQ", item, _BTRFS_FILE_EXTENT_HDR_SIZE
    )
    if bytenr == 0:  # a hole
        return None
    num_bytes = struct.unpack_from(
        "<Q", item, _BTRFS_FILE_EXTENT_NUM_BYTES_OFFSET
    )[0]
    return offset, num_bytes, bytenr, disk_num_bytes


def iter_extent_usage(fd: int, inode: int):
    """Yield `(loff, num_bytes, bytenr, disk_num_bytes)` per data extent.

    Holes are skipped (they occupy nothing) and so is inline data: an inline
    extent lives in the file's own metadata item, so deleting that one file
    frees no data block at all.
    """
    for _objectid, offset, _type, item in _iter_search(
        fd, 0, inode, inode, _BTRFS_EXTENT_DATA_KEY, _BTRFS_EXTENT_DATA_KEY
    ):
        record = _file_extent_record(item, offset)
        if record is not None:
            yield record


def _inode_data(fd: int, inode: int):
    """Return `(generation, [(loff, len, bytenr, disk_bytes), ...])` in one search."""
    generation = 0
    extents = []
    for _objectid, offset, item_type, item in _iter_search(
        fd,
        0,
        inode,
        inode,
        _BTRFS_INODE_ITEM_KEY,
        _BTRFS_EXTENT_DATA_KEY,
    ):
        if item_type == _BTRFS_INODE_ITEM_KEY:
            if len(item) >= 8:
                generation = struct.unpack_from("<Q", item, 0)[0]
        elif item_type == _BTRFS_EXTENT_DATA_KEY:
            record = _file_extent_record(item, offset)
            if record is not None:
                extents.append(record)
    return generation, extents


def _extent_refs(fd: int, bytenrs) -> dict:
    """`{bytenr: refs}` for a bytenr list, filling `_ref_cache` as it goes.

    One ioctl per `_BTRFS_SEARCH_BATCH` extents of the sorted set, so the
    extent tree is walked forward instead of descended into at random for every
    single extent.  A bytenr with no extent item in range (freed between the
    size pass and this one) is recorded as None, i.e. "not known to be
    exclusive", which under-reports rather than over-reports.
    """
    bytenrs = list(bytenrs)
    if not bytenrs:
        return {}
    with _ref_lock:
        if len(_ref_cache) > _REF_CACHE_LIMIT:
            _ref_cache.clear()
        local = {bytenr: _ref_cache[bytenr] for bytenr in bytenrs if bytenr in _ref_cache}
    wanted = {bytenr for bytenr in bytenrs if bytenr not in local}
    if wanted:
        ordered = sorted(wanted)
        remaining = set(ordered)
        found = {}
        # One ordered walk over the whole wanted range.  Batching this by
        # sub-ranges was measured to be counterproductive: the walk is
        # dominated by the cost of reaching the range at all (seconds per
        # descent on a large extent tree), so the cheapest shape is a single
        # run that is abandoned as soon as every question is answered.
        scanned = 0
        for objectid, _offset, item_type, item in _iter_search(
            fd,
            _BTRFS_EXTENT_TREE,
            ordered[0],
            ordered[-1],
            _BTRFS_EXTENT_ITEM_KEY,
            _BTRFS_EXTENT_ITEM_KEY,
        ):
            scanned += 1
            if scanned > _REF_SCAN_LIMIT:
                raise SnappsError(
                    f"the extent refcount pass gave up after scanning "
                    f"{scanned:,} extent-tree items for {len(ordered):,} extents; "
                    "use the default mode (or --fast) instead"
                )
            if item_type != _BTRFS_EXTENT_ITEM_KEY:
                continue
            if objectid not in remaining:
                continue
            if len(item) < _BTRFS_EXTENT_ITEM_SIZE:
                continue
            found[objectid] = struct.unpack_from("<Q", item, 0)[0]
            remaining.discard(objectid)
            if not remaining:
                break
        # A bytenr with no extent item in range was freed underneath us.
        for bytenr in ordered:
            found.setdefault(bytenr, None)
        with _ref_lock:
            _ref_cache.update(found)
        local.update(found)
    return {bytenr: local.get(bytenr) for bytenr in bytenrs}


_BTRFS_UUID_RE = re.compile(rb"uuid:\s*([0-9a-fA-F-]{36})")


def filesystem_generation(path: str):
    """Global btrfs transaction generation from sysfs, or None if unavailable."""
    try:
        result = subprocess.run(
            [BTRFS, "filesystem", "show", path],
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return None
    if result.returncode != 0:
        return None
    match = _BTRFS_UUID_RE.search(result.stdout)
    if not match:
        return None
    uuid = match.group(1).decode("ascii", errors="ignore")
    try:
        with open(f"/sys/fs/btrfs/{uuid}/generation", "r") as handle:
            return int(handle.read().strip())
    except (OSError, ValueError):
        return None


def extent_support(root: str) -> bool:
    """Whether the extent ioctls work here: root, btrfs, and a live ioctl.

    Probing once per run keeps one snapshot from being reported with one
    mechanism and the next with the other, whose numbers do not mean the same
    thing.
    """
    try:
        fd = os.open(root, os.O_RDONLY)
    except OSError:
        return False
    try:
        # An empty range: the call succeeding is the whole point.
        for _ in _iter_search(
            fd, 0, 0, 0, _BTRFS_EXTENT_DATA_KEY, _BTRFS_EXTENT_DATA_KEY, count=1
        ):
            pass
        return True
    except OSError:
        return False
    finally:
        os.close(fd)


# --------------------------------------------------------------------------
# per-entry facts and exclusivity
# --------------------------------------------------------------------------



def exact_entries(root: str, paths, progress=None, refcounts: bool = True) -> list:
    """Rows whose size column is the bytes deleting them would really free.

    One EXTENT_DATA query per file gives each extent's on-disk (compressed)
    size; one batched extent-tree query per 512 extents gives their global
    reference counts.  An entry's number is the sum of its exclusively-owned
    extents, so a partially shared file contributes exactly its private bytes
    -- which is the case `st_blocks` cannot express, and the reason a 10 MiB
    file of zeros is reported as 320 KiB rather than 10 MiB.  Inline extents
    (whose data lives in metadata) and entries with more than one link
    contribute nothing: deleting one directory entry frees no data block.
    """
    rows = []
    pending = []  # [(row index, [(bytenr, disk_num_bytes), ...])]
    seen = 0
    unsized = 0
    try:
        fd = os.open(root, os.O_RDONLY)
    except OSError as error:
        raise SnappsError(f"cannot open {root}: {error.strerror}") from None
    try:
        for relative in sorted(paths):
            if progress is not None:
                seen += 1
                if not seen & 8191:
                    progress.add_paths(8192)
            try:
                st = os.lstat(os.path.join(root, relative))
            except OSError:
                continue  # raced with the deletion of the snapshot
            if stat.S_ISDIR(st.st_mode):
                rows.append((relative, True, 0, 0, 0, 0, 0))
                continue
            index = len(rows)
            rows.append(
                (relative, False, 0, st.st_ino, st.st_size, st.st_mtime_ns, 0)
            )
            if st.st_nlink > 1:
                continue  # another link keeps every extent alive
            try:
                extents = sorted(
                    {
                        (bytenr, disk_num_bytes)
                        for _loff, _num, bytenr, disk_num_bytes in iter_extent_usage(
                            fd, st.st_ino
                        )
                    }
                )
            except OSError:
                unsized += 1
                continue
            if not extents:
                continue
            if refcounts:
                pending.append((index, extents))
            else:
                row = rows[index]
                total = sum(size for _bytenr, size in extents)
                rows[index] = (
                    row[0],
                    row[1],
                    total,
                    row[3],
                    row[4],
                    row[5],
                    row[6],
                )
        if pending:
            bytenrs = sorted(
                {bytenr for _index, extents in pending for bytenr, _size in extents}
            )
            if progress is not None:
                progress.add_extents(len(bytenrs))
            refs = _extent_refs(fd, bytenrs)
            for index, extents in pending:
                freed = 0
                for bytenr, disk_num_bytes in extents:
                    if refs.get(bytenr) == 1:
                        freed += disk_num_bytes
                if freed:
                    row = rows[index]
                    rows[index] = (
                        row[0],
                        row[1],
                        freed,
                        row[3],
                        row[4],
                        row[5],
                        row[6],
                    )
            del pending
    finally:
        os.close(fd)
    if progress is not None and seen:
        progress.add_paths(seen & 8191)
    if unsized:
        _progress(
            f"{unsized} entr{'y' if unsized == 1 else 'ies'} in {root} could not be "
            "sized exactly and count as 0 bytes"
        )
    return rows


def _range_covered(intervals, start: int, end: int) -> bool:
    """Whether clone intervals cover the logical range [start, end)."""
    if end <= start or not intervals:
        return False
    spans = []
    for offset, length in intervals:
        if offset < 0 or length <= 0:
            continue
        span_start = max(start, offset)
        span_end = min(end, offset + length)
        if span_start < span_end:
            spans.append((span_start, span_end))
    if not spans:
        return False
    spans.sort()
    covered = start
    for span_start, span_end in spans:
        if span_start > covered:
            return False
        if span_end > covered:
            covered = span_end
            if covered >= end:
                return True
    return covered >= end


def _clones_cover_file(intervals, size: int) -> bool:
    """Whether the clone intervals cover [0, size) without gaps."""
    return _range_covered(intervals, 0, size)


def _extent_size_from_extents(extents, cloned=()) -> int:
    """On-disk bytes of private extents, compression included.

    Extents whose whole logical range was cloned from another file are skipped;
    the stream's clone intervals therefore make partial reflinks count only
    their private extents, not the whole file.
    """
    total = 0
    seen = {}
    for loff, num_bytes, bytenr, disk_num_bytes in extents:
        shared = bool(cloned) and _range_covered(
            cloned, loff, loff + num_bytes
        )
        if bytenr not in seen:
            seen[bytenr] = shared
            if not shared:
                total += disk_num_bytes
        elif seen[bytenr] and not shared:
            # The same physical extent is referenced by another range of this
            # inode that was not cloned; count it once as private.
            seen[bytenr] = False
            total += disk_num_bytes
    return total


def stat_entries(
    root: str, paths, shared: frozenset, cloned: dict, progress=None, sizes: bool = False
) -> list:
    """(path, is_dir, blocks, ino, size, mtime_ns, ino_generation) per path.

    Entries in `shared` hold no data of their own: their inode is referenced by
    another path (in the snapshot or in the live subvolume), so deleting this
    one directory entry frees nothing and they are reported with 0 bytes.  The
    same goes for a file whose clone intervals cover the whole file, and for an
    inode with more than one link, where removing this entry alone frees nothing.

    With `sizes`, the byte count comes from the file's own extents instead of
    `st_blocks`. That is compression-exact and still requires no extent-tree
    walk: clone intervals subtract cloned extents, while identity/link rules
    remove fully shared entries. Sharing with unrelated inodes that was not
    represented by a clone operation still requires `--extent-refs`.
    """
    rows = []
    seen = 0
    fd = os.open(root, os.O_RDONLY) if sizes else None
    unsized = 0
    try:
        for relative in sorted(paths):
            if progress is not None:
                seen += 1
                if not seen & 8191:
                    progress.add_paths(8192)
            try:
                full_path = os.path.join(root, relative)
                st = os.lstat(full_path)
            except OSError:
                continue  # raced with the deletion of the snapshot, or a temp name
            if stat.S_ISDIR(st.st_mode):
                rows.append((relative, True, 0, 0, 0, 0, 0))
                continue
            full_clone = _clones_cover_file(
                cloned.get(relative), st.st_size
            )
            zero = st.st_nlink > 1 or relative in shared or full_clone
            generation = 0
            if zero:
                blocks = 0
            elif sizes and stat.S_ISREG(st.st_mode) and st.st_size > 0:
                try:
                    generation, extents = _inode_data(fd, st.st_ino)
                except OSError:
                    unsized += 1
                    blocks = st.st_blocks * 512
                else:
                    blocks = _extent_size_from_extents(
                        extents, cloned.get(relative, ())
                    )
            elif sizes:
                # Empty files and non-regular entries carry no data extents.
                blocks = 0
            else:
                blocks = st.st_blocks * 512
            rows.append(
                (
                    relative,
                    False,
                    blocks,
                    st.st_ino,
                    st.st_size,
                    st.st_mtime_ns,
                    generation,
                )
            )
    finally:
        if fd is not None:
            os.close(fd)
    if progress is not None and seen:
        progress.add_paths(seen & 8191)
    if unsized:
        _progress(
            f"{unsized} entr{'y' if unsized == 1 else 'ies'} in {root} could not be "
            "sized from their extents; st_blocks was used instead"
        )
    return rows


class ExclusiveKeys:
    """Identities that appear in more than one snapshot, and nothing else.

    snapper snapshots share inodes: an unchanged or renamed file keeps its
    inode, inode generation, size and mtime across snapshots, and its extents
    are shared, so deleting it from one snapshot frees nothing.  The inode
    generation is read with FS_IOC_GETVERSION: it is fixed at inode creation and
    preserved by snapshots and renames, while a reused inode number gets a new
    generation.  When no generation is available, fall back to the path-bearing
    identity.

    A 64-snapshot `/home` produces tens of millions of rows, so the rows
    themselves cannot be held in memory: only the 64-bit `hash` of the identity
    is kept.  A hash collision can only make an exclusive entry look shared,
    i.e. under-report, never over-report.
    """

    def __init__(self):
        self._seen = set()
        self._shared = set()

    @staticmethod
    def _identity(row):
        if len(row) > 6 and row[6]:
            return hash((row[3], row[6], row[4], row[5]))
        return hash((row[0], row[3], row[4], row[5], 0))

    def add(self, rows):
        seen, shared = self._seen, self._shared
        for row in rows:
            if row[1]:  # directories carry no data and never share an identity
                continue
            key = self._identity(row)
            if key in seen:
                shared.add(key)
            else:
                seen.add(key)

    def blocks_of(self, row) -> int:
        """The bytes deleting this entry would free, 0 when it shares them."""
        if row[1] or self._identity(row) in self._shared:
            return 0
        return row[2]


# --------------------------------------------------------------------------
# ncdu JSON for gdu
# --------------------------------------------------------------------------


def _write_json_string(out, value: str) -> None:
    out.write(json.dumps(value, separators=(",", ":")))


def _write_dir(out, name: str, children: dict) -> None:
    """`[{"name": NAME}, ...children]`: gdu reads directories as arrays."""
    out.write('[{"name":')
    _write_json_string(out, name)
    out.write("}")
    for child in sorted(children):
        value = children[child]
        out.write(",")
        if isinstance(value, dict):
            _write_dir(out, child, value)
        else:
            out.write('{"name":')
            _write_json_string(out, child)
            out.write(',"asize":%d,"dsize":%d}' % (value, value))
    out.write("]")


def build_trie(rows, freed) -> dict:
    """One snapshot's tree: nested dicts for directories, byte counts for files.

    `freed` maps a row to the bytes deleting it would free.  In exact mode the
    rows already carry that number; in the `st_blocks` mode the cross-snapshot
    identity decision (`ExclusiveKeys.blocks_of`) is applied here rather than
    stored, so the rows on disk stay independent of it.
    """
    children = {}
    for row in rows:
        path, is_dir = row[0], row[1]
        parts = path.split("/")
        node = children
        for part in parts[:-1]:
            child = node.get(part)
            if not isinstance(child, dict):
                child = node[part] = {}
            node = child
        leaf = parts[-1]
        if is_dir:
            node.setdefault(leaf, {})
        else:
            node[leaf] = freed(row)
    return children


def write_report(
    out, snapshot_dir: str, rows_iter, freed, scope, expected_ids
) -> None:
    """Stream the ncdu document gdu imports, one snapshot at a time.

    `rows_iter` yields `(snapshot_id, rows)`; each snapshot's rows are released
    before the next is read, so peak memory is one snapshot's worth of rows no
    matter how many snapshots or rows there are in total.  Every expected
    snapshot id must be seen exactly once.
    """
    expected = set(expected_ids)
    seen = set()
    out.write('[1,2,{"progname":"snapps","progver":')
    _write_json_string(out, VERSION)
    out.write(',"timestamp":%d},[{"name":' % int(time.time()))
    _write_json_string(out, snapshot_dir)
    out.write("}")
    for snapshot_id, rows in rows_iter:
        if snapshot_id not in expected or snapshot_id in seen:
            raise SnappsError(
                f"cache has an unexpected or duplicate snapshot {snapshot_id!r}; "
                "rerun with --no-cache"
            )
        seen.add(snapshot_id)
        if scope is not None:
            prefix = scope + "/"
            rows = [row for row in rows if row[0] == scope or row[0].startswith(prefix)]
        if not rows:
            # A leaf, so gdu pins the zeros instead of recomputing them.
            out.write(',{"name":')
            _write_json_string(out, snapshot_id)
            out.write(',"asize":0,"dsize":0,"items":1}')
            continue
        out.write(",")
        _write_dir(out, snapshot_id, build_trie(rows, freed))
    if seen != expected:
        raise SnappsError(
            f"only {len(seen)} of {len(expected)} snapshots are available in the "
            "cache; rerun with --no-cache"
        )
    out.write("]]\n")


class _Heartbeat(threading.Thread):
    """Say how far along the run is, every so often.

    One `btrfs send` over a million-inode `/home` takes minutes, and a snapshot
    only counts as done once its diff *and* its stat pass are finished, so the
    completed count alone can sit at zero for many minutes.  The line counter is
    the honest liveness signal.
    """

    def __init__(self, total: int, interval: float = 20.0):
        super().__init__(daemon=True)
        self._snapshots = total
        self._interval = interval
        self._finished = 0
        self._lines = 0
        self._paths = 0
        self._extents = 0
        self._count_lock = threading.Lock()
        self._shutdown = threading.Event()
        self._began = time.monotonic()

    def progress(self, done: int) -> None:
        self._finished = done

    def add_lines(self, count: int) -> None:
        with self._count_lock:
            self._lines += count

    def add_paths(self, count: int) -> None:
        with self._count_lock:
            self._paths += count

    def add_extents(self, count: int) -> None:
        with self._count_lock:
            self._extents += count

    def _counts(self):
        with self._count_lock:
            return self._lines, self._paths, self._extents

    def run(self) -> None:
        while not self._shutdown.wait(self._interval):
            lines, paths, extents = self._counts()
            _progress(
                f"still working: {self._finished}/{self._snapshots} snapshots done, "
                f"{lines:,} dump lines read, {paths:,} entries statted, "
                f"{extents:,} extents resolved, "
                f"{int(time.monotonic() - self._began)}s elapsed"
            )

    def stop(self) -> None:
        self._shutdown.set()


# --------------------------------------------------------------------------
# cache
# --------------------------------------------------------------------------


def cache_path(snapshot_dir: str) -> str:
    return os.path.join(CACHE_DIR, _path_digest(snapshot_dir) + ".jsonl")


def _process_start_time(pid: int):
    try:
        with open(f"/proc/{pid}/stat", "r", errors="replace") as handle:
            data = handle.read()
    except OSError:
        return None
    end = data.rfind(")")
    if end < 0:
        return None
    fields = data[end + 1 :].split()
    if len(fields) <= 19:
        return None
    return fields[19]


def _report_path_is_open(path: str) -> bool:
    target = os.path.realpath(path)
    try:
        pids = os.listdir("/proc")
    except OSError:
        return True
    for entry in pids:
        if not entry.isdigit():
            continue
        fd_dir = f"/proc/{entry}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                link = os.readlink(f"{fd_dir}/{fd}")
            except OSError:
                continue
            if link == target or link.startswith(target + " "):
                return True
    return False


def _cleanup_stale_reports() -> None:
    """Remove report files left by dead or recycled-PID processes."""
    if os.path.islink(CACHE_DIR) or not os.path.isdir(CACHE_DIR):
        return
    current_start = _process_start_time(os.getpid())
    if current_start is None:
        return
    try:
        entries = os.listdir(CACHE_DIR)
    except OSError:
        return
    for name in entries:
        if not (name.startswith("snapps-report-") and name.endswith(".json")):
            continue
        parts = name.split("-")
        try:
            pid = int(parts[2])
        except (IndexError, ValueError):
            continue
        if pid <= 0:
            continue
        recorded_start = (
            parts[3] if len(parts) >= 5 and parts[3].isdigit() else None
        )
        path = os.path.join(CACHE_DIR, name)
        actual_start = _process_start_time(pid)
        if actual_start is not None and recorded_start == actual_start:
            if pid == os.getpid() and recorded_start == current_start:
                if not _report_path_is_open(path):
                    try:
                        os.unlink(path)
                    except OSError:
                        pass
            continue
        if actual_start is None and os.path.exists(f"/proc/{pid}"):
            continue
        if not _report_path_is_open(path):
            try:
                os.unlink(path)
            except OSError:
                pass


def _ensure_cache_dir() -> None:
    try:
        os.makedirs(CACHE_DIR, mode=0o700, exist_ok=True)
        st = os.lstat(CACHE_DIR)
    except OSError as error:
        raise SnappsError(
            f"cannot prepare cache directory {CACHE_DIR}: {error.strerror}"
        ) from None
    if not stat.S_ISDIR(st.st_mode) or stat.S_ISLNK(st.st_mode):
        raise SnappsError(f"{CACHE_DIR} is not a real directory")
    if st.st_uid != os.geteuid():
        raise SnappsError(f"{CACHE_DIR} is not owned by this user")
    if stat.S_IMODE(st.st_mode) & 0o077:
        try:
            os.chmod(CACHE_DIR, 0o700)
        except OSError as error:
            raise SnappsError(
                f"cannot make {CACHE_DIR} owner-only: {error.strerror}"
            ) from None


class CacheWriter:
    """Spill each snapshot's rows to disk as they are produced.

    One JSON object per line: a header (schema, the live generation, and every
    snapshot's generation) followed by one record per snapshot.  Keeping the
    rows on disk instead of in memory is what makes a 64-snapshot `/home` with
    a million differing entries per snapshot tractable at all.
    """

    def __init__(
        self,
        snapshot_dir: str,
        live_gen,
        snapshots,
        keep_cache: bool,
        mode: str,
        fs_gen=None,
    ):
        self._mode = mode
        self._final = cache_path(snapshot_dir)
        self._spill = self._final + ".spill"
        self._keep_cache = keep_cache
        self._handle = None
        _ensure_cache_dir()
        try:
            # Owner-only: the rows are snapshot paths, which are not necessarily
            # readable by other users.
            handle, tmp = tempfile.mkstemp(prefix="snapps-cache-", dir=CACHE_DIR)
            # "w+" so the report can be streamed back out of the same descriptor
            # even if the file is unlinked underneath us.
            self._handle = os.fdopen(handle, "w+")
            self._spill = tmp
        except OSError as error:
            raise SnappsError(
                f"cannot create a spill file in {CACHE_DIR}: {error.strerror}"
            ) from None
        self._cache_id = uuid.uuid4().hex
        self._offsets = {}
        self._index_meta = {
            "schema": CACHE_SCHEMA,
            "cache_id": self._cache_id,
            "live_gen": live_gen,
            "mode": self._mode,
            "fs_gen": fs_gen,
            "snapshots": {snap.id: snap.gen for snap in snapshots},
        }
        header = dict(self._index_meta)
        try:
            self._write(header)
        except BaseException:
            self.discard()
            raise

    def _write(self, record: dict) -> None:
        try:
            json.dump(record, self._handle, separators=(",", ":"))
            self._handle.write("\n")
        except (OSError, TypeError, ValueError) as error:
            # The rows only exist in this file, so losing them mid-run would mean
            # reporting a snapshot from a partial row set.
            raise SnappsError(
                f"cannot write to the spill file in {CACHE_DIR}: {error}"
            ) from None

    def write(self, snapshot_id: str, rows) -> None:
        self._offsets[snapshot_id] = self._handle.tell()
        self._write({"id": snapshot_id, "entries": rows})

    @property
    def offsets(self) -> dict:
        return dict(self._offsets)

    @property
    def spill_path(self) -> str:
        """Where the rows currently live (a throwaway file with --no-cache)."""
        return self._spill

    def _publish_index(self, size: int) -> None:
        index_path = self._final + ".idx"
        payload = dict(self._index_meta)
        payload["size"] = size
        payload["offsets"] = self._offsets
        tmp = None
        try:
            fd, tmp = tempfile.mkstemp(prefix="snapps-index-", dir=CACHE_DIR)
            with os.fdopen(fd, "w") as handle:
                json.dump(payload, handle, separators=(",", ":"))
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, index_path)
        except (OSError, TypeError, ValueError) as error:
            if tmp is not None:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
            try:
                os.unlink(index_path)
            except OSError:
                pass
            _progress(
                f"warning: cannot publish cache index {index_path}: {error}; "
                "the next run will report records in completion order"
            )

    def keep(self):
        """Flush, fsync, publish (best effort) and return a readable handle.

        Reading back through the open descriptor rather than by path means the
        report survives somebody removing the cache directory mid-run (a
        cleanup, a garbage collection) -- the rows exist in the descriptor
        either way.  With `--no-cache` the spill is a throwaway file that
        `view_main` removes once the report is written.
        """
        try:
            self._handle.flush()
            os.fsync(self._handle.fileno())
            self._handle.seek(0)
        except OSError as error:
            self.discard()
            raise SnappsError(
                f"cannot finish the spill file in {CACHE_DIR}: {error.strerror}"
            ) from None
        if self._keep_cache:
            try:
                os.replace(self._spill, self._final)
            except OSError as error:
                _progress(
                    f"warning: cannot publish cache {self._final}: "
                    f"{error.strerror}; this run is still using the spill file"
                )
            else:
                try:
                    size = os.fstat(self._handle.fileno()).st_size
                except OSError:
                    size = None
                if size is not None:
                    self._publish_index(size)
        return self._handle

    def discard(self) -> None:
        if self._handle is not None:
            try:
                self._handle.close()
            except OSError:
                pass
            self._handle = None
            try:
                os.unlink(self._spill)
            except OSError:
                pass


def flush_and_seek(handle) -> None:
    """Rewind a spill/cache handle so it can be read back from the start."""
    handle.flush()
    handle.seek(0)


def open_cache(snapshot_dir: str, live_gen: int, snapshots, mode: str, fs_gen=None):
    """The cache path when its header still applies, otherwise None.

    `live_gen` is the generation the live subvolume must have for the cached
    rows to describe it.  It is read at the very start of a run and written back
    unchanged at the end, because neither generation available *during* a run
    describes what the next run will see (measured: the reference's own
    generation was 27-29 while live sat at 23, and creating the reference does
    not move live at all).
    """
    _ensure_cache_dir()
    path = cache_path(snapshot_dir)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        with os.fdopen(fd, "r") as handle:
            header = json.loads(handle.readline())
    except (OSError, ValueError):
        return None
    if not isinstance(header, dict) or header.get("schema") != CACHE_SCHEMA:
        return None
    if header.get("live_gen") != live_gen:
        return None
    if header.get("mode") != mode:
        # st_blocks, extent sizes and refcount-filtered bytes are not
        # interchangeable.
        return None
    if mode == "refs":
        # Global refcounts can change whenever any subvolume commits and our
        # own temporary reference changes the global generation too.  Never
        # replay refcount rows from an earlier run.
        return None
    cached = header.get("snapshots")
    if not isinstance(cached, dict):
        return None
    if set(cached) != {snap.id for snap in snapshots}:
        # A snapshot appearing or disappearing changes what every other one
        # shares with, so all rows have to be rebuilt.
        return None
    for snap in snapshots:
        if not snap.gen or str(cached.get(snap.id)) != str(snap.gen):
            return None
    return path


def load_index(cache_file: str, live_gen, snapshots, mode: str, fs_gen=None):
    """Validated record offsets sidecar, or None when unavailable/stale."""
    path = cache_file + ".idx"
    try:
        cache_fd = os.open(
            cache_file, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW
        )
        with os.fdopen(cache_fd, "r") as handle:
            size = os.fstat(handle.fileno()).st_size
            header = json.loads(handle.readline())
        fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
        with os.fdopen(fd, "r") as handle:
            index = json.load(handle)
    except (OSError, ValueError):
        return None
    expected_snapshots = {snap.id: snap.gen for snap in snapshots}
    common_ok = (
        isinstance(header, dict)
        and isinstance(index, dict)
        and header.get("schema") == CACHE_SCHEMA
        and index.get("schema") == CACHE_SCHEMA
        and header.get("live_gen") == live_gen
        and index.get("live_gen") == live_gen
        and header.get("mode") == mode
        and index.get("mode") == mode
        and header.get("fs_gen") == fs_gen
        and index.get("fs_gen") == fs_gen
        and header.get("snapshots") == expected_snapshots
        and index.get("snapshots") == expected_snapshots
    )
    if not common_ok:
        return None
    cache_id = header.get("cache_id")
    if (
        not isinstance(cache_id, str)
        or not cache_id
        or index.get("cache_id") != cache_id
    ):
        return None
    if index.get("size") != size:
        return None
    offsets = index.get("offsets")
    if not isinstance(offsets, dict) or set(offsets) != {
        snap.id for snap in snapshots
    }:
        return None
    for value in offsets.values():
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            return None
    return offsets


def _decode_row_record(record, label: str):
    if not isinstance(record, dict) or not isinstance(record.get("entries"), list):
        raise SnappsError(f"cache is corrupt: {label}")
    snapshot_id = record.get("id")
    if not isinstance(snapshot_id, str) or not _is_snapshot_name(snapshot_id):
        raise SnappsError(f"cache is corrupt: {label}")
    rows = []
    for row in record["entries"]:
        if not _valid_cached_row(row):
            raise SnappsError(f"cache is corrupt: {label}")
        rows.append(tuple(row))
    return snapshot_id, rows


def iter_cached_rows(source, order=None, offsets=None):
    """Yield `(snapshot_id, rows)` per record, one snapshot in memory at a time.

    `source` is a path or an already-open handle; a handle is left open for the
    caller. With `order`/`offsets`, records are read in that order using the
    validated sidecar index instead of completion order.
    """
    ordered = order is not None and offsets is not None
    if hasattr(source, "read"):
        if not ordered:
            flush_and_seek(source)
        handle, owned, label = source, False, getattr(source, "name", "<handle>")
    else:
        try:
            fd = os.open(source, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
            handle, owned = os.fdopen(fd, "r"), True
        except OSError as error:
            raise SnappsError(
                f"cannot read the row store {source}: {error.strerror}"
            ) from None
        label = source
    try:
        if ordered:
            for snapshot_id in order:
                position = offsets.get(snapshot_id)
                if (
                    not isinstance(position, int)
                    or isinstance(position, bool)
                    or position < 0
                ):
                    raise SnappsError(f"cache index is corrupt: {label}")
                try:
                    handle.seek(position)
                    line = handle.readline()
                    record = json.loads(line)
                except (OSError, ValueError):
                    raise SnappsError(f"cache is corrupt: {label}") from None
                got_id, rows = _decode_row_record(record, label)
                if got_id != snapshot_id:
                    raise SnappsError(f"cache index does not match {label}")
                yield got_id, rows
        else:
            handle.readline()  # header, already validated by open_cache()
            for line in handle:
                if not line.strip():
                    continue
                try:
                    record = json.loads(line)
                except ValueError:
                    raise SnappsError(f"cache is corrupt: {label}") from None
                yield _decode_row_record(record, label)
    finally:
        if owned:
            handle.close()


def _valid_cached_row(row) -> bool:
    if not isinstance(row, (list, tuple)) or len(row) != 7:
        return False
    path, is_dir, blocks, ino, size, mtime_ns, generation = row
    if (
        not isinstance(path, str)
        or not path
        or path.startswith("/")
        or not isinstance(is_dir, bool)
    ):
        return False
    parts = path.split("/")
    if any(part in ("", ".", "..") for part in parts) or is_ref_name(parts[0]):
        return False
    numbers = (blocks, ino, size, mtime_ns, generation)
    if not all(isinstance(value, int) and not isinstance(value, bool) for value in numbers):
        return False
    return blocks >= 0 and ino >= 0 and size >= 0 and generation >= 0


def validate_row_store(source, expected_ids, order=None, offsets=None) -> None:
    """Validate cache records/ids before any human-visible output."""
    expected = set(expected_ids)
    seen = set()
    for snapshot_id, _rows in iter_cached_rows(source, order, offsets):
        if snapshot_id not in expected or snapshot_id in seen:
            raise SnappsError(
                f"cache has an unexpected or duplicate snapshot {snapshot_id!r}; "
                "rerun with --no-cache"
            )
        seen.add(snapshot_id)
    if seen != expected:
        raise SnappsError(
            f"only {len(seen)} of {len(expected)} snapshots are available in the "
            "cache; rerun with --no-cache"
        )
    if hasattr(source, "seek"):
        flush_and_seek(source)


# --------------------------------------------------------------------------
# entry points
# --------------------------------------------------------------------------


def _progress(message: str) -> None:
    print(f"snapps: {message}", file=sys.stderr, flush=True)


def _diff_one(ref: str, snap, progress, mode: str) -> list:
    """Paths this snapshot holds that the reference does not, with their facts."""
    try:
        paths, shared, cloned = diff_paths(
            ref, snap.root, os.path.basename(snap.root), progress
        )
        if mode == "refs":
            # Refcounts answer sharing directly, so the link and clone hints the
            # stream provided are not needed.
            return exact_entries(snap.root, paths, progress)
        return stat_entries(
            snap.root,
            paths,
            frozenset(shared),
            cloned,
            progress,
            sizes=mode == "sizes",
        )
    except OSError as error:
        raise SnappsError(
            f"cannot inspect snapshot {snap.root}: {error.strerror}"
        ) from None


def collect(snapshots, ref: str, jobs: int, on_snapshot, mode: str) -> None:
    """Diff every snapshot in parallel and hand each result to `on_snapshot`.

    The rows are handed over and then dropped, so nothing accumulates: a
    `/home` with 64 snapshots and a million differing entries each would need
    tens of gigabytes if they were all kept.
    """
    total = len(snapshots)
    heartbeat = _Heartbeat(total)
    heartbeat.start()
    pool = concurrent.futures.ThreadPoolExecutor(max_workers=jobs)
    try:
        futures = {
            pool.submit(_diff_one, ref, snap, heartbeat, mode): snap
            for snap in snapshots
        }
        for done, future in enumerate(
            concurrent.futures.as_completed(futures), start=1
        ):
            snap = futures[future]
            rows = future.result()
            heartbeat.progress(done)
            on_snapshot(snap, rows, done, total)
            del rows
    except BaseException:
        # A signal or a worker error must stop every active btrfs pipeline
        # before the executor waits for its worker threads.
        _kill_active_children()
        raise
    finally:
        heartbeat.stop()
        heartbeat.join(timeout=5)
        pool.shutdown(wait=True, cancel_futures=True)


def _job_count(value: str) -> int:
    try:
        count = int(value)
    except ValueError:
        raise argparse.ArgumentTypeError("--jobs must be an integer") from None
    if count < 0:
        raise argparse.ArgumentTypeError("--jobs must be >= 0")
    return count


def _open_text_nofollow(path: str):
    fd = os.open(path, os.O_RDONLY | os.O_CLOEXEC | os.O_NOFOLLOW)
    return os.fdopen(fd, "r")


def _view_locked(args, snapshot_dir, live, scope, snapshots):
    if args.fast:
        mode = "blocks"
    elif args.extent_refs:
        mode = "refs"
    else:
        mode = "sizes"
    if mode != "blocks" and not extent_support(live):
        if mode == "refs":
            raise SnappsError(
                "--extent-refs requires working btrfs extent ioctls "
                "(run as root on btrfs); refusing to fall back to approximate "
                "sizes"
            )
        _progress(
            "extent ioctls unavailable (they need root on btrfs); falling back to "
            "st_blocks, which ignores compression"
        )
        mode = "blocks"
    _progress(
        {
            "sizes": "sizing entries from their own extents (compression-exact; "
            "sharing by inode/link/clone)",
            "blocks": "sizing entries with st_blocks (--fast; sharing by "
            "inode/link/clone)",
            "refs": "sizing entries from their extents and resolving global "
            "refcounts (--extent-refs: exact sharing, walks the extent tree)",
        }[mode]
    )

    live_gen = subvolume_generation(live)
    _ensure_cache_dir()
    _cleanup_stale_reports()
    fs_gen = None
    if mode == "refs":
        # A long-lived process can call _view_locked more than once in tests;
        # refcounts belong to this run and this filesystem generation only.
        with _ref_lock:
            _ref_cache.clear()
    exclusive = ExclusiveKeys()
    if args.jobs > 0:
        jobs = args.jobs
    else:
        # One snapshot per worker: the kernel side runs in the btrfs
        # send/receive processes and the extent ioctls release the GIL, so
        # these really do overlap.
        jobs = min(8, os.cpu_count() or 4)

    cached = None
    if not args.no_cache and mode != "refs":
        cached = open_cache(snapshot_dir, live_gen, snapshots, mode)
        if cached:
            _progress(f"using the cache in {CACHE_DIR} (--no-cache recomputes)")

    expected_ids = {snap.id for snap in snapshots}
    ref = None
    writer = None
    rows_handle = None
    try:
        if cached is None:
            ref = ref_path(snapshot_dir)
            cache_note = (
                "this takes minutes and is cached for the next run"
                if mode != "refs"
                else "this takes minutes; refcount rows are not cached across runs"
            )
            _progress(
                f"diffing {len(snapshots)} snapshot(s) against {ref}: one btrfs "
                f"send and one stat pass over the subvolume per snapshot, {jobs} "
                f"at a time; {cache_note}"
            )
            create_ref(ref, live)
            try:
                if mode == "refs":
                    # The temporary reference itself moves the global
                    # generation, so baseline it only after create_ref().
                    fs_gen = filesystem_generation(live)
                    if fs_gen is None:
                        raise SnappsError(
                            "--extent-refs requires the global btrfs generation "
                            "(/sys/fs/btrfs/<uuid>/generation) to detect "
                            "concurrent filesystem writes; use --fast for an "
                            "approximate result"
                        )
                writer = CacheWriter(
                    snapshot_dir,
                    live_gen,
                    snapshots,
                    not args.no_cache and mode != "refs",
                    mode,
                    fs_gen=fs_gen,
                )

                def on_snapshot(snap, rows, done, total):
                    if mode != "refs":
                        # "refs" rows already carry their own sharing decision.
                        exclusive.add(rows)
                    writer.write(snap.id, rows)
                    _progress(
                        f"[{done}/{total}] snapshot {snap.id}: {len(rows)} "
                        f"differing entr{'y' if len(rows) == 1 else 'ies'}"
                    )

                collect(snapshots, ref, jobs, on_snapshot, mode)
                if mode == "refs" and fs_gen is not None:
                    if filesystem_generation(live) != fs_gen:
                        raise SnappsError(
                            "btrfs filesystem generation changed during the "
                            "--extent-refs scan; rerun when the filesystem is quiet"
                        )
            except BaseException:
                if writer is not None:
                    writer.discard()
                raise
            finally:
                ref_ok = remove_ref(ref)
            if not ref_ok:
                raise SnappsError(f"could not remove reference snapshot {ref}")
            rows_handle = writer.keep()
        else:
            try:
                rows_handle = _open_text_nofollow(cached)
            except OSError as error:
                raise SnappsError(
                    f"cannot read the cache {cached}: {error.strerror}"
                ) from None

        ordered_ids = sorted(expected_ids, key=snapshot_sort_key)
        offsets = None
        if cached is None:
            offsets = writer.offsets
        else:
            offsets = load_index(cached, live_gen, snapshots, mode, fs_gen)

        # In `st_blocks` mode the rows on disk carry no cross-snapshot
        # exclusivity decision, so a cache hit has to be scanned once to rebuild
        # it before the report is written.  Exact rows need nothing.
        if cached is not None and mode != "refs":
            for _snapshot_id, rows in iter_cached_rows(
                rows_handle, ordered_ids, offsets
            ):
                exclusive.add(rows)
                del rows

        freed = (lambda row: row[2]) if mode == "refs" else exclusive.blocks_of

        if args.dump:
            if cached is not None:
                validate_row_store(
                    rows_handle,
                    expected_ids,
                    ordered_ids,
                    offsets,
                )
            try:
                write_report(
                    sys.stdout,
                    snapshot_dir,
                    iter_cached_rows(rows_handle, ordered_ids, offsets),
                    freed,
                    scope,
                    expected_ids,
                )
                sys.stdout.flush()
            except BrokenPipeError:
                # `snapps --dump DIR | head` and friends: redirect the
                # interpreter's final flush to /dev/null so it does not print a
                # broken-pipe traceback on shutdown.
                devnull = os.open(os.devnull, os.O_WRONLY)
                os.dup2(devnull, sys.stdout.fileno())
                os.close(devnull)
                return 1
            return 0

        try:
            _ensure_cache_dir()
            start_time = _process_start_time(os.getpid()) or "0"
            handle, path = tempfile.mkstemp(
                prefix=f"snapps-report-{os.getpid()}-{start_time}-",
                suffix=".json",
                dir=CACHE_DIR,
            )
        except OSError as error:
            raise SnappsError(
                f"cannot create a report file in {CACHE_DIR}: {error.strerror}"
            ) from None
        try:
            with os.fdopen(handle, "w") as stream:
                write_report(
                    stream,
                    snapshot_dir,
                    iter_cached_rows(rows_handle, ordered_ids, offsets),
                    freed,
                    scope,
                    expected_ids,
                )
        except BaseException:
            try:
                os.unlink(path)
            except OSError:
                pass
            raise
        return path
    finally:
        if rows_handle is not None:
            try:
                rows_handle.close()
            except OSError:
                pass
        elif writer is not None:
            writer.discard()
        if writer is not None:
            try:
                os.unlink(writer.spill_path)
            except OSError:
                pass
        # Any reference we created belongs to this snapshot directory's
        # lock. Clean it here if create_ref() or the inner cleanup failed;
        # never register it for atexit cleanup outside SnapshotLock.
        if ref is not None and _active_ref[0] == ref:
            remove_ref(ref)


class _SpawnedProcess:
    def __init__(self, pid: int):
        self.pid = pid
        self.returncode = None

    def poll(self):
        if self.returncode is not None:
            return self.returncode
        try:
            pid, status = os.waitpid(self.pid, os.WNOHANG)
        except ChildProcessError:
            self.returncode = -1
            return self.returncode
        except OSError:
            return None
        if pid == 0:
            return None
        self.returncode = self._status(status)
        return self.returncode

    @staticmethod
    def _status(status: int) -> int:
        if os.WIFEXITED(status):
            return os.WEXITSTATUS(status)
        if os.WIFSIGNALED(status):
            return -os.WTERMSIG(status)
        return -1

    def wait(self, timeout=None):
        if self.returncode is not None:
            return self.returncode
        if timeout is None:
            try:
                _pid, status = os.waitpid(self.pid, 0)
            except ChildProcessError:
                self.returncode = -1
                return self.returncode
            self.returncode = self._status(status)
            return self.returncode
        deadline = time.monotonic() + timeout
        while True:
            result = self.poll()
            if result is not None:
                return result
            if time.monotonic() >= deadline:
                raise subprocess.TimeoutExpired(GDU, timeout)
            time.sleep(0.05)

    def kill(self):
        try:
            os.kill(self.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass


def _spawn_gdu(path: str):
    pid = os.posix_spawnp(
        GDU,
        [
            GDU,
            "-f",
            path,
            "--no-delete",
            "--no-view-file",
            "--no-spawn-shell",
        ],
        os.environ,
        setsigmask=(),
    )
    return _SpawnedProcess(pid)


def _run_gdu(path: str) -> int:
    process = None
    blocked_mask = None
    block_signals = (
        hasattr(signal, "pthread_sigmask")
        and threading.current_thread() is threading.main_thread()
    )
    try:
        with _SignalGuard():
            try:
                if block_signals:
                    blocked_mask = signal.pthread_sigmask(
                        signal.SIG_BLOCK, _SignalGuard.SIGNALS
                    )
                try:
                    process = _spawn_gdu(path)
                except FileNotFoundError:
                    print(f"snapps: {GDU} not found in PATH", file=sys.stderr)
                    return 1
                except OSError as error:
                    print(
                        f"snapps: cannot start {GDU}: {error.strerror}",
                        file=sys.stderr,
                    )
                    return 1
                except subprocess.SubprocessError as error:
                    print(
                        f"snapps: cannot start {GDU}: {error}",
                        file=sys.stderr,
                    )
                    return 1
                with _children_lock:
                    _active_children.add(process)
            finally:
                if blocked_mask is not None:
                    signal.pthread_sigmask(signal.SIG_SETMASK, blocked_mask)
                    blocked_mask = None
            status = process.wait()
            return 128 - status if status < 0 else status
    except BaseException:
        if blocked_mask is not None:
            signal.pthread_sigmask(signal.SIG_SETMASK, blocked_mask)
        if process is not None:
            _terminate_children((process,))
        raise
    finally:
        if process is not None:
            with _children_lock:
                _active_children.discard(process)


def view_main(argv) -> int:
    parser = argparse.ArgumentParser(
        prog="snapps",
        description="Browse snapper snapshots with gdu: every snapshot with the "
        "space it holds by itself, and the differing files and folders inside "
        "it with what deleting each would free.",
        epilog="Use `snapps rm SNAPSHOT_DIR PATH` to delete a path from every "
        "snapshot.",
    )
    parser.add_argument(
        "snapshot_dir",
        metavar="SNAPSHOT_DIR",
        help="directory containing the snapshot directories",
    )
    parser.add_argument(
        "path",
        metavar="PATH",
        nargs="?",
        default=None,
        help="absolute path to restrict the browser to",
    )
    parser.add_argument(
        "--dump",
        action="store_true",
        help="write the gdu import JSON to stdout instead of browsing",
    )
    parser.add_argument(
        "--jobs",
        type=_job_count,
        default=0,
        metavar="N",
        help="snapshots to diff at a time (default: 8, or the CPU count if "
        "lower); each one runs a btrfs send/receive pipeline and a stat pass",
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--fast",
        action="store_true",
        help="size entries by st_blocks instead of their extents; no extent "
        "or inode-generation ioctls are issued",
    )
    modes.add_argument(
        "--extent-refs",
        action="store_true",
        help="also read the global refcount of every extent, so partial "
        "sharing is exact -- but this walks the extent tree and can take a "
        "long time on a large filesystem",
    )
    parser.add_argument(
        "--no-cache",
        action="store_true",
        help="recompute the diffs even if a valid cache exists",
    )
    args = parser.parse_args(argv)

    try:
        _check_euid()
        snapshot_dir = os.path.realpath(os.path.abspath(args.snapshot_dir))
        if not os.path.isdir(snapshot_dir):
            raise SnappsError(f"not a directory: {snapshot_dir}")
        live = os.path.dirname(snapshot_dir)
        info = subvolume_info(live)
        if not info:
            raise SnappsError(f"not a btrfs subvolume: {live}")
        if info.get("Subvolume ID") == "5":
            raise SnappsError(
                f"{live} is the btrfs top-level subvolume, which cannot be "
                "snapshotted or sent"
            )
        scope = None
        if args.path is not None:
            try:
                scope = snapshot_relative_path(args.path)[1:]
            except ValueError as error:
                raise SnappsError(str(error)) from None
    except SnappsError as error:
        print(f"snapps: {error}", file=sys.stderr)
        return 1

    try:
        with _SignalGuard():
            with SnapshotLock(snapshot_dir):
                snapshots = load_snapshots(snapshot_dir)
                if not snapshots:
                    raise SnappsError(f"no snapshots in {snapshot_dir}")
                result = _view_locked(
                    args, snapshot_dir, live, scope, snapshots
                )
            if isinstance(result, int):
                return result
            path = result
            try:
                return _run_gdu(path)
            finally:
                try:
                    os.unlink(path)
                except OSError as error:
                    _progress(
                        f"warning: cannot remove report file {path}: "
                        f"{error.strerror}"
                    )
    except SnappsError as error:
        print(f"snapps: {error}", file=sys.stderr)
        return 1


def _invalidate_cache(snapshot_dir: str) -> None:
    path = cache_path(snapshot_dir)
    for candidate in (path, path + ".idx"):
        try:
            os.unlink(candidate)
        except FileNotFoundError:
            pass
        except OSError as error:
            raise SnappsError(
                f"cannot invalidate cache {candidate}: {error.strerror}"
            ) from None


def rm_main(argv) -> int:
    parser = argparse.ArgumentParser(
        prog="snapps rm",
        description="Remove a file or directory from every snapper snapshot "
        "(equivalent to `snapperS -d DIR rm --recursive -f PATH`).",
    )
    parser.add_argument(
        "snapshot_dir",
        metavar="SNAPSHOT_DIR",
        help="directory containing the snapshot directories",
    )
    parser.add_argument(
        "path",
        metavar="PATH",
        help="absolute path to remove, relative to each snapshot root",
    )
    parser.add_argument(
        "--force-writable",
        action="store_true",
        help="allow modifying a writable snapshot root (for recovering an "
        "interrupted rm); the root is restored read-only afterwards",
    )
    args = parser.parse_args(argv)

    if os.geteuid() != 0:
        print("snapps: must be run as root", file=sys.stderr)
        return 1

    try:
        relative = snapshot_relative_path(args.path)
    except ValueError as error:
        print(f"snapps: {error}", file=sys.stderr)
        return 2

    snapshot_dir = os.path.realpath(os.path.abspath(args.snapshot_dir))
    if not os.path.isdir(snapshot_dir):
        print(f"snapps: not a directory: {snapshot_dir}", file=sys.stderr)
        return 2

    mount_points = _mount_points()
    removed = 0
    failures = 0
    cache_dirty = False
    with _SignalGuard():
        with SnapshotLock(snapshot_dir):
            try:
                entries = os.listdir(snapshot_dir)
            except OSError as error:
                print(
                    f"snapps: cannot read {snapshot_dir}: {error.strerror}",
                    file=sys.stderr,
                )
                return 2
            for name in sorted(entries, key=snapshot_sort_key):
                if not _is_snapshot_name(name):
                    continue
                snapshot_root = os.path.join(snapshot_dir, name, "snapshot")
                root_fd = None
                parent_fd = None
                try:
                    root_fd = _open_snapshot_root(snapshot_dir, name)
                    if root_fd is None:
                        continue
                    if not is_subvolume_fd(root_fd):
                        print(
                            f"snapps: cannot remove {relative} from "
                            f"{snapshot_root}: not a btrfs subvolume",
                            file=sys.stderr,
                        )
                        failures += 1
                        continue
                    root_st = os.fstat(root_fd)
                    root_real = os.path.realpath(_proc_fd_path(root_fd))
                    parent_fd, leaf = _open_parent_for_removal(
                        root_fd, relative, root_st.st_dev, root_real, mount_points
                    )
                    try:
                        os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                    except FileNotFoundError:
                        continue
                    snapshot_ro = subvolume_is_readonly_fd(root_fd)
                    if snapshot_ro is not True:
                        if args.force_writable:
                            state = (
                                "writable"
                                if snapshot_ro is False
                                else "in an unknown read-only state"
                            )
                            print(
                                f"snapps: warning: {snapshot_root} is {state}; "
                                "continuing because --force-writable was given",
                                file=sys.stderr,
                            )
                        else:
                            print(
                                f"snapps: refusing to modify {snapshot_root}: "
                                "snapshot root is not read-only "
                                "(use --force-writable to recover an interrupted "
                                "rm)",
                                file=sys.stderr,
                            )
                            failures += 1
                            continue
                    _validate_tree_at(
                        parent_fd,
                        leaf,
                        root_st.st_dev,
                        root_real,
                        mount_points,
                    )
                    if not cache_dirty:
                        _invalidate_cache(snapshot_dir)
                        cache_dirty = True
                    restore_ok = True
                    try:
                        result = set_subvolume_ro_fd(root_fd, False)
                        if result.returncode != 0:
                            raise SnappsError(
                                f"cannot make {snapshot_root} writable: "
                                f"{stderr_of(result)}"
                            )
                        _remove_tree_at(
                            parent_fd,
                            leaf,
                            root_st.st_dev,
                            root_real,
                            mount_points,
                        )
                    finally:
                        try:
                            result = set_subvolume_ro_fd(root_fd, True)
                        except OSError as error:
                            restore_ok = False
                            print(
                                f"snapps: warning: {snapshot_root} left writable: "
                                f"{error}",
                                file=sys.stderr,
                            )
                        else:
                            if result.returncode != 0:
                                restore_ok = False
                                print(
                                    f"snapps: warning: {snapshot_root} left "
                                    f"writable: {stderr_of(result)}",
                                    file=sys.stderr,
                                )
                    removed += 1
                    if not restore_ok:
                        failures += 1
                    print(
                        f"removed {relative} from {snapshot_root}",
                        file=sys.stderr,
                    )
                except (SnappsError, OSError) as error:
                    failures += 1
                    print(
                        f"snapps: cannot remove {relative} from "
                        f"{snapshot_root}: {error}",
                        file=sys.stderr,
                    )
                finally:
                    if parent_fd is not None:
                        try:
                            os.close(parent_fd)
                        except OSError:
                            pass
                    if root_fd is not None:
                        try:
                            os.close(root_fd)
                        except OSError:
                            pass

    _progress(f"removed from {removed} snapshot(s)")
    return 1 if failures else 0


def main() -> int:
    argv = sys.argv[1:]
    try:
        if argv and argv[0] == "rm":
            return rm_main(argv[1:])
        return view_main(argv)
    except SnappsInterrupt as error:
        print(f"snapps: {error}", file=sys.stderr)
        return 128 + error.signum
    except KeyboardInterrupt:
        print("snapps: interrupted", file=sys.stderr)
        return 130
    except SnappsError as error:
        print(f"snapps: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SnappsError as error:
        print(f"snapps: {error}", file=sys.stderr)
        sys.exit(1)
