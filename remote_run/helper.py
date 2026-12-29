from __future__ import annotations

import errno
try:
    import fcntl
except ImportError:
    fcntl = None  # type: ignore[assignment]
import fnmatch
import functools
import gzip
import hashlib
import json
import math
import os
import queue
import re
import select
import shutil
import stat
import struct
import subprocess
import sys
import tarfile
import threading
import time
import traceback
from typing import Any, BinaryIO, Dict, FrozenSet, List, Mapping, Optional, Sequence, Set, Tuple


class FileLock:
    def __init__(self, path: str) -> None:
        self.path: str = os.fspath(path)
        self._fd: Optional[int] = None
        self._shared: bool = False

    def acquire(self, *, shared: bool = False, wait: float = 1.0) -> bool:
        if self._fd is not None:
            raise RuntimeError(f"lock already held: {self.path}")
        if fcntl is None:
            raise OSError("fcntl is unavailable on this platform")

        op = fcntl.LOCK_SH if shared else fcntl.LOCK_EX
        deadline = time.monotonic() + max(0.0, wait)
        parent = os.path.dirname(self.path)
        stale_retries = 0

        while True:
            if parent:
                os.makedirs(parent, mode=0o700, exist_ok=True)
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_CLOEXEC, 0o600)
            except FileNotFoundError:
                stale_retries += 1
                if wait <= 0:
                    if stale_retries > 5:
                        raise
                    continue
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    raise
                time.sleep(min(0.01, remaining))
                continue

            acquired = False
            busy = False
            try:
                try:
                    fcntl.flock(fd, op | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno not in (errno.EAGAIN, errno.EWOULDBLOCK):
                        raise
                    busy = True
                else:
                    fd_stat = os.fstat(fd)
                    try:
                        path_stat = os.stat(self.path)
                    except FileNotFoundError:
                        path_stat = None

                    if (
                        path_stat is not None
                        and fd_stat.st_dev == path_stat.st_dev
                        and fd_stat.st_ino == path_stat.st_ino
                    ):
                        self._fd = fd
                        self._shared = shared
                        acquired = True
                        return True
            finally:
                if not acquired:
                    os.close(fd)

            if busy:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                time.sleep(min(0.02, remaining))
                continue

            stale_retries += 1
            if wait <= 0:
                if stale_retries > 5:
                    return False
                continue
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            if stale_retries > 5:
                time.sleep(min(0.01, remaining))

    def read(self) -> str:
        if self._fd is None:
            raise RuntimeError(f"lock is not held: {self.path}")
        os.lseek(self._fd, 0, os.SEEK_SET)
        chunks = []
        while True:
            chunk = os.read(self._fd, 65536)
            if not chunk:
                break
            chunks.append(chunk)
        return b"".join(chunks).decode("utf-8", errors="replace")

    def write(self, text: str) -> None:
        if self._fd is None:
            raise RuntimeError(f"lock is not held: {self.path}")
        data = text.encode("utf-8")
        os.lseek(self._fd, 0, os.SEEK_SET)
        view = memoryview(data)
        written = 0
        while written < len(view):
            written += os.write(self._fd, view[written:])
        os.ftruncate(self._fd, len(data))

    def release(self, *, remove: bool = False) -> None:
        fd = self._fd
        if fd is None:
            return
        shared = self._shared
        self._fd = None
        self._shared = False
        try:
            if remove:
                if shared:
                    raise ValueError(f"cannot remove a shared lock: {self.path}")
                try:
                    fd_stat = os.fstat(fd)
                    path_stat = os.stat(self.path)
                except FileNotFoundError:
                    path_stat = None
                if (
                    path_stat is not None
                    and fd_stat.st_dev == path_stat.st_dev
                    and fd_stat.st_ino == path_stat.st_ino
                ):
                    try:
                        os.unlink(self.path)
                    except FileNotFoundError:
                        pass
        finally:
            os.close(fd)


class Channel:
    def __init__(self, reader: BinaryIO, writer: BinaryIO) -> None:
        self._reader: BinaryIO = reader
        self._writer: BinaryIO = writer
        self._lock: threading.Lock = threading.Lock()

    def _write_all(self, data: bytes) -> None:
        view = memoryview(data)
        written = 0
        while written < len(view):
            count = self._writer.write(view[written:])
            if not count:
                raise BrokenPipeError("short write on channel")
            written += count

    def _read_exact(self, size: int) -> Optional[bytes]:
        if size == 0:
            return b""
        chunks = []
        remaining = size
        while remaining > 0:
            chunk = self._reader.read(min(remaining, 65536))
            if not chunk:
                return None
            chunks.append(chunk)
            remaining -= len(chunk)
        return b"".join(chunks)

    def send(self, kind: bytes, payload: bytes = b"") -> None:
        if not isinstance(kind, bytes) or len(kind) != 1:
            raise ValueError(f"frame kind must be 1 byte, got {kind!r}")
        header = kind + struct.pack(">I", len(payload))
        with self._lock:
            self._write_all(header)
            if payload:
                self._write_all(payload)
            self._writer.flush()

    def send_json(self, message: dict) -> None:
        payload = json.dumps(message, separators=(",", ":")).encode("utf-8")
        self.send(b"J", payload)

    def receive(self) -> Optional[Tuple[bytes, bytes]]:
        header = self._read_exact(5)
        if header is None:
            return None
        kind = header[:1]
        (length,) = struct.unpack(">I", header[1:5])
        payload = self._read_exact(length)
        if payload is None:
            return None
        return (kind, payload)


def _read_text(path: str) -> str:
    try:
        with open(path, "r", encoding="utf-8", errors="replace") as fh:
            return fh.read().strip()
    except OSError:
        return ""


def discharging(power_supply: Optional[str] = None) -> bool:
    if power_supply is None:
        base = os.environ.get("BUILD_FORGE_POWER_SUPPLY") or "/sys/class/power_supply"
    else:
        base = os.fspath(power_supply)
    try:
        entries = os.listdir(base)
    except OSError:
        return False
    for entry in entries:
        entry_dir = os.path.join(base, entry)
        if _read_text(os.path.join(entry_dir, "type")) != "Battery":
            continue
        if _read_text(os.path.join(entry_dir, "scope")) == "Device":
            continue
        if _read_text(os.path.join(entry_dir, "status")) == "Discharging":
            return True
    return False


def is_locked(path: str) -> bool:
    if fcntl is None:
        return False
    try:
        fd = os.open(os.fspath(path), os.O_RDONLY | os.O_CLOEXEC)
    except (FileNotFoundError, NotADirectoryError):
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except OSError as exc:
            if exc.errno in (errno.EAGAIN, errno.EWOULDBLOCK):
                return True
            return False
        fcntl.flock(fd, fcntl.LOCK_UN)
        return False
    finally:
        os.close(fd)


def _memory_available_gib() -> float:
    try:
        with open("/proc/meminfo", "r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                if line.startswith("MemAvailable:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) / (1024.0 * 1024.0)
    except (OSError, ValueError):
        pass
    return 0.0


def _nearest_existing(path: str) -> str:
    cur = os.path.abspath(path)
    while not os.path.exists(cur):
        parent = os.path.dirname(cur)
        if parent == cur:
            break
        cur = parent
    return cur


def _disk_free_bytes(root: str) -> int:
    st = os.statvfs(_nearest_existing(root))
    return int(st.f_bavail * st.f_frsize)


def _disk_free_gib(root: str) -> float:
    try:
        return _disk_free_bytes(root) / float(1024 ** 3)
    except OSError:
        return 0.0


def _reclaimable_gib(expanded_root: str, locks_dir: str, req_repo: str, req_tree: str) -> float:
    if not os.path.isdir(expanded_root):
        return 0.0
    total_bytes = 0.0
    try:
        repo_entries = os.listdir(expanded_root)
    except OSError:
        return 0.0
    for repo_entry in repo_entries:
        if repo_entry == "locks":
            continue
        trees_dir = os.path.join(expanded_root, repo_entry, "trees")
        if not os.path.isdir(trees_dir):
            continue
        try:
            files = os.listdir(trees_dir)
        except OSError:
            continue
        for fname in files:
            if not fname.endswith(".json"):
                continue
            tree_name = fname[:-5]
            if not tree_name:
                continue
            if repo_entry == req_repo and tree_name == req_tree:
                continue
            tree_lock = os.path.join(locks_dir, f"tree-{repo_entry}-{tree_name}.lock")
            if is_locked(tree_lock):
                continue
            meta_path = os.path.join(trees_dir, fname)
            try:
                with open(meta_path, "r", encoding="utf-8") as fh:
                    meta = json.load(fh)
            except (OSError, ValueError):
                continue
            if not isinstance(meta, dict):
                continue
            raw_bytes = meta.get("bytes")
            if (
                isinstance(raw_bytes, (int, float))
                and not isinstance(raw_bytes, bool)
                and math.isfinite(raw_bytes)
                and raw_bytes > 0
            ):
                total_bytes += float(raw_bytes)
    return total_bytes / float(1024 ** 3)


def _service_running(env: Dict[str, str]) -> bool:
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-system-running"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    state = proc.stdout.decode("utf-8", errors="replace").strip()
    # "starting": nobody is logged in there and this very SSH login has started the manager
    return state in ("running", "degraded", "starting")


def _git_version(env: Dict[str, str]) -> str:
    try:
        proc = subprocess.run(
            ["git", "--version"],
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return ""
    if proc.returncode != 0:
        return ""
    text = proc.stdout.decode("utf-8", errors="replace").strip()
    match = re.search(r"(\d+\.\d+(?:\.\d+)*)", text)
    return match.group(1) if match else ""


def probe(request: dict) -> dict:
    raw_root = request.get("root") or "~"
    expanded_root = os.path.expanduser(str(raw_root))
    locks_dir = os.path.join(expanded_root, "locks")

    try:
        slots = max(0, int(request.get("slots", 1)))
    except (TypeError, ValueError):
        slots = 1
    slots_free = 0
    for idx in range(slots):
        if not is_locked(os.path.join(locks_dir, f"slot-{idx}.lock")):
            slots_free += 1

    req_repo = str(request.get("repo") or "")
    req_tree = str(request.get("tree") or "")
    if req_repo and req_tree:
        tree_busy = is_locked(os.path.join(locks_dir, f"tree-{req_repo}-{req_tree}.lock"))
    else:
        tree_busy = False

    reclaimable = _reclaimable_gib(expanded_root, locks_dir, req_repo, req_tree)

    raw_env = request.get("env")
    machine_env: Dict[str, Any] = raw_env if isinstance(raw_env, dict) else {}
    cmd_env = dict(os.environ)
    for key, value in machine_env.items():
        cmd_env[str(key)] = str(value)

    if "JAVA_HOME" in machine_env:
        effective_java_home = machine_env["JAVA_HOME"]
    else:
        effective_java_home = request.get("java_home")
    if effective_java_home:
        java_bin = os.path.join(os.path.expanduser(str(effective_java_home)), "bin", "java")
        java_ok = os.path.isfile(java_bin) and os.access(java_bin, os.X_OK)
    else:
        java_ok = True

    try:
        load = float(os.getloadavg()[0])
    except OSError:
        load = 0.0

    return {
        "load": load,
        "cpus": os.cpu_count() or 1,
        "memory_gib": _memory_available_gib(),
        "disk_gib": _disk_free_gib(expanded_root),
        "reclaimable_gib": reclaimable,
        "discharging": discharging(cmd_env.get("BUILD_FORGE_POWER_SUPPLY") or None),
        "slots_free": slots_free,
        "tree_busy": tree_busy,
        "java_ok": java_ok,
        "service_ok": _service_running(cmd_env),
        "git": _git_version(cmd_env),
    }


class NotStarted(Exception):
    def __init__(self, message: str, *, journal_reason: str = "") -> None:
        super().__init__(message)
        self.journal_reason: str = journal_reason


class _LayoutError(Exception):
    pass


class _ReportStreamError(Exception):
    pass


_TREE_MAX_AGE_SECONDS = 7 * 86400
_FALLBACK_LOCAL_GIT_VARS: FrozenSet[str] = frozenset((
    "GIT_ALTERNATE_OBJECT_DIRECTORIES", "GIT_COMMON_DIR", "GIT_CONFIG",
    "GIT_CONFIG_COUNT", "GIT_CONFIG_PARAMETERS", "GIT_DIR", "GIT_GRAFT_FILE",
    "GIT_IMPLICIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_NO_REPLACE_OBJECTS",
    "GIT_OBJECT_DIRECTORY", "GIT_PREFIX", "GIT_REPLACE_REF_BASE",
    "GIT_SHALLOW_FILE", "GIT_WORK_TREE",
))


def _validate_slug(name: str, label: str) -> str:
    if (
        not isinstance(name, str)
        or not name
        or name in (".", "..")
        or any(ch in name for ch in ("/", "\\", "\x00"))
    ):
        raise ValueError(f"invalid {label} name: {name!r}")
    return name


def _check_within(child: str, parent: str, *, strict: bool) -> None:
    if not parent or parent == os.path.sep:
        raise ValueError(f"refusing unsafe base directory: {parent!r}")
    try:
        common = os.path.commonpath([parent, child])
    except ValueError as exc:
        raise ValueError(f"path {child!r} is outside {parent!r}") from exc
    if common != parent or (strict and child == parent):
        raise ValueError(f"path {child!r} is not inside {parent!r}")


def _assert_strictly_inside(path: str, base: str, *, allow_leaf_symlink: bool = False) -> None:
    abs_base = os.path.abspath(base)
    abs_path = os.path.abspath(path)
    _check_within(abs_path, abs_base, strict=True)
    real_base = os.path.realpath(abs_base)
    if os.path.islink(abs_path):
        if not allow_leaf_symlink:
            raise ValueError(f"path {abs_path!r} is a symlink")
        _check_within(os.path.realpath(os.path.dirname(abs_path)), real_base, strict=False)
    else:
        _check_within(os.path.realpath(abs_path), real_base, strict=True)


def rmtree_writable(path: str, within: str) -> None:
    """shutil.rmtree that gives itself the permissions it lacks, but only inside `within`."""
    abs_within = os.path.abspath(within)
    retried: Set[str] = set()

    def _remove(target: str) -> None:
        if sys.version_info >= (3, 12):
            shutil.rmtree(target, onexc=_retry_writable)
        else:
            shutil.rmtree(target, onerror=lambda f, p, ei: _retry_writable(f, p, ei[1]))

    def _retry_writable(_func: Any, target: str, exc: BaseException) -> None:
        if not isinstance(exc, PermissionError) or target in retried:
            raise exc
        retried.add(target)
        for candidate in (os.path.dirname(target), target):
            if not candidate or not os.path.lexists(candidate) or os.path.islink(candidate):
                continue
            try:
                if os.path.commonpath([abs_within, os.path.abspath(candidate)]) != abs_within:
                    continue
                mode = os.lstat(candidate).st_mode
                add = stat.S_IWUSR | stat.S_IRUSR | (stat.S_IXUSR if stat.S_ISDIR(mode) else 0)
                os.chmod(candidate, mode | add)
            except OSError:
                pass
        if os.path.isdir(target) and not os.path.islink(target):
            _remove(target)  # it could not be opened, so everything in it is still there
        else:
            os.unlink(target)

    _remove(path)


def _safe_rmtree(path: str, *, within: str) -> None:
    _assert_strictly_inside(path, within, allow_leaf_symlink=True)
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
        return
    rmtree_writable(path, within)


def _safe_unlink(path: str, *, within: str) -> None:
    _assert_strictly_inside(path, within, allow_leaf_symlink=True)
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _validate_relpath(rel: str, *, allow_empty: bool = False) -> Tuple[str, ...]:
    if not isinstance(rel, str) or "\x00" in rel:
        raise NotStarted(f"invalid relative path: {rel!r}")
    if rel == "":
        if allow_empty:
            return ()
        raise NotStarted("empty relative path is not allowed")
    if os.path.isabs(rel) or rel.startswith("/") or "\\" in rel:
        raise NotStarted(f"path escapes worktree: {rel!r}")
    comps = tuple(rel.split("/"))
    if any(comp in ("", ".", "..", ".git") for comp in comps):
        raise NotStarted(f"unsafe relative path component in {rel!r}")
    return comps


def _resolve_layout_dir(
    store: Store,
    comps: Tuple[str, ...],
    *,
    allow_leaf_symlink: bool = False,
) -> str:
    if os.path.islink(store.repo_dir) or os.path.islink(store.trees_dir):
        raise NotStarted("store ancestor directory is a symlink")
    if os.path.islink(store.tree_dir):
        raise _LayoutError("worktree directory is a symlink")

    cur = store.tree_dir
    for comp in comps[:-1]:
        cur = os.path.join(cur, comp)
        if os.path.islink(cur):
            raise _LayoutError(f"symlink in path {'/'.join(comps)!r}: {cur}")

    if comps:
        target = os.path.join(cur, comps[-1])
        if not allow_leaf_symlink and os.path.islink(target):
            raise _LayoutError(f"part path {'/'.join(comps)!r} is a symlink")
    else:
        target = store.tree_dir

    real_root = os.path.realpath(store.root)
    real_tree = os.path.realpath(store.tree_dir)
    try:
        _check_within(real_tree, real_root, strict=True)
        if allow_leaf_symlink and os.path.islink(target):
            parent_real = os.path.realpath(os.path.dirname(target))
            _check_within(parent_real, real_tree, strict=False)
            _check_within(parent_real, real_root, strict=True)
        else:
            real_target = os.path.realpath(target)
            _check_within(real_target, real_root, strict=True)
            if comps:
                _check_within(real_target, real_tree, strict=True)
    except ValueError as exc:
        raise _LayoutError(str(exc)) from exc
    return target


def _overlay_env(raw_env: Any) -> Dict[str, str]:
    merged = dict(os.environ)
    if isinstance(raw_env, dict):
        for key, value in raw_env.items():
            merged[str(key)] = str(value)
    return merged


_LOCAL_GIT_ENV_VARS_CACHE: Dict[str, FrozenSet[str]] = {}


def _local_git_env_vars(env: Optional[Mapping[str, str]] = None) -> FrozenSet[str]:
    base_env: Mapping[str, str] = os.environ if env is None else env
    path_key = str(base_env.get("PATH", ""))
    cached = _LOCAL_GIT_ENV_VARS_CACHE.get(path_key)
    if cached is not None:
        return cached
    clean_env = {str(k): str(v) for k, v in base_env.items() if not str(k).startswith("GIT_")}
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            env=clean_env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=10, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return _FALLBACK_LOCAL_GIT_VARS
    if proc.returncode != 0:
        return _FALLBACK_LOCAL_GIT_VARS
    found = frozenset(line for line in proc.stdout.decode("utf-8", errors="replace").splitlines() if line)
    if not found:
        return _FALLBACK_LOCAL_GIT_VARS
    if len(_LOCAL_GIT_ENV_VARS_CACHE) >= 32:
        _LOCAL_GIT_ENV_VARS_CACHE.clear()
    _LOCAL_GIT_ENV_VARS_CACHE[path_key] = found
    return found


_local_git_env_vars.cache_clear = _LOCAL_GIT_ENV_VARS_CACHE.clear  # type: ignore[attr-defined]


def _git_proc(
    args: Sequence[str],
    *,
    cwd: Optional[str] = None,
    env: Optional[Mapping[str, str]] = None,
    input: Optional[bytes] = None,
    timeout: Optional[float] = None,
) -> subprocess.CompletedProcess:
    base_env: Mapping[str, str] = os.environ if env is None else env
    strip = _local_git_env_vars(base_env)
    clean_env = {str(k): str(v) for k, v in base_env.items() if str(k) not in strip}
    clean_env["GIT_ATTR_NOSYSTEM"] = "1"
    if input is None:
        return subprocess.run(
            ["git", *args], cwd=cwd, env=clean_env, stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
        )
    return subprocess.run(
        ["git", *args], cwd=cwd, env=clean_env, input=input,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=timeout, check=False,
    )


def _run_git(
    args: Sequence[str],
    *,
    cwd: Optional[str] = None,
    label: str = "git",
    env: Optional[Mapping[str, str]] = None,
    input: Optional[bytes] = None,
) -> bytes:
    try:
        proc = _git_proc(args, cwd=cwd, env=env, input=input)
    except OSError as exc:
        raise _LayoutError(f"git {label} failed: {exc}") from exc
    if proc.returncode != 0:
        detail = (
            proc.stderr.decode("utf-8", errors="replace").strip()
            or proc.stdout.decode("utf-8", errors="replace").strip()
            or f"exit {proc.returncode}"
        )
        raise _LayoutError(f"git {label} failed: {detail}")
    return proc.stdout


class Store:
    def __init__(self, root: str, repo: str, tree: str) -> None:
        raw_root = os.fspath(root)
        if not raw_root:
            raise ValueError("store root must not be empty")
        expanded = os.path.abspath(os.path.expanduser(raw_root))
        real_root = os.path.realpath(expanded)
        home_raw = os.path.expanduser("~")
        unsafe: Set[str] = {os.path.sep}
        if home_raw != "~":
            home_abs = os.path.abspath(home_raw)
            unsafe.add(home_abs)
            unsafe.add(os.path.realpath(home_abs))
        if not expanded or expanded in unsafe or not real_root or real_root in unsafe:
            raise ValueError(f"refusing unsafe store root: {root!r}")
        self.root: str = expanded
        self.repo: str = _validate_slug(repo, "repo")
        self.tree: str = _validate_slug(tree, "tree")
        self.locks_dir: str = os.path.join(self.root, "locks")
        self.repo_dir: str = os.path.join(self.root, self.repo)
        self.git_dir: str = os.path.join(self.repo_dir, "git")
        self.trees_dir: str = os.path.join(self.repo_dir, "trees")
        self.tree_dir: str = os.path.join(self.trees_dir, self.tree)
        self.meta_path: str = os.path.join(self.trees_dir, f"{self.tree}.json")
        self.tree_lock_path: str = os.path.join(self.locks_dir, f"tree-{self.repo}-{self.tree}.lock")

    def slot_lock_path(self, index: int) -> str:
        return os.path.join(self.locks_dir, f"slot-{index}.lock")

    def bare_path(self, part: str) -> str:
        if not part:
            return os.path.join(self.git_dir, "root.git")
        digest = hashlib.sha256(part.encode("utf-8", errors="surrogateescape")).hexdigest()
        return os.path.join(self.git_dir, f"part-{digest}.git")

    def bare(self, part: str, *, env: Optional[Mapping[str, str]] = None) -> str:
        path = self.bare_path(part)
        _assert_strictly_inside(path, self.root)
        lock = FileLock(os.path.join(self.locks_dir, f"bare-{self.repo}.lock"))
        if not lock.acquire(wait=30.0):
            raise NotStarted(f"timed out waiting for bare repository lock for {self.repo}")
        try:
            _assert_strictly_inside(path, self.root)
            if not (os.path.isfile(os.path.join(path, "HEAD")) and os.path.isdir(os.path.join(path, "objects"))):
                os.makedirs(path, mode=0o700, exist_ok=True)
                try:
                    _run_git(
                        ["-c", "core.hooksPath=" + os.devnull, "-c", "init.templateDir=", "init", "--bare", "-q", path],
                        label="init --bare",
                        env=env,
                    )
                    _run_git(["--git-dir=" + path, "config", "core.hooksPath", os.devnull], label="config", env=env)
                    _run_git(["--git-dir=" + path, "config", "receive.autogc", "false"], label="config", env=env)
                except _LayoutError as exc:
                    raise NotStarted(str(exc)) from exc
            return path
        finally:
            lock.release()


def _unit_is_active(
    unit: str,
    timeout: float = 5.0,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> bool:
    cmd_env = None if env is None else {str(k): str(v) for k, v in env.items()}
    try:
        proc = subprocess.run(
            ["systemctl", "--user", "is-active", "--", unit],
            env=cmd_env,
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            timeout=max(0.2, min(5.0, timeout)), check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return True
    state = proc.stdout.decode("utf-8", errors="replace").strip()
    if proc.returncode == 0:
        return True
    return state not in ("inactive", "failed", "unknown")


def _wait_units_inactive(
    units: Sequence[str],
    stop_wait: float,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    pending = list(units)
    if not pending:
        return None
    deadline = time.monotonic() + max(0.0, stop_wait)
    while True:
        still_active = [
            prev for prev in pending
            if _unit_is_active(prev, timeout=max(0.5, deadline - time.monotonic()), env=env)
        ]
        if not still_active:
            return None
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return still_active[0]
        pending = still_active
        time.sleep(min(0.05, remaining))


def reserve(
    store: Store,
    slots: int,
    unit: str,
    stop_wait: float,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> List[FileLock]:
    tree_lock = FileLock(store.tree_lock_path)
    if not tree_lock.acquire(wait=0):
        raise NotStarted(f"worktree {store.tree} is busy")

    slot_lock: Optional[FileLock] = None
    try:
        for idx in range(max(0, int(slots))):
            candidate = FileLock(store.slot_lock_path(idx))
            if candidate.acquire(wait=0):
                slot_lock = candidate
                break
        if slot_lock is None:
            raise NotStarted("no free slot on this machine")

        prev_units: List[str] = []
        for lock in (tree_lock, slot_lock):
            prev = lock.read().strip()
            if prev and prev != unit and prev not in prev_units:
                prev_units.append(prev)

        still_running = _wait_units_inactive(prev_units, stop_wait, env=env)
        if still_running is not None:
            raise NotStarted(f"previous run ({still_running}) is still active after {stop_wait:g} s")

        tree_lock.write(unit)
        slot_lock.write(unit)
        return [tree_lock, slot_lock]
    except BaseException:
        if slot_lock is not None:
            slot_lock.release()
        tree_lock.release()
        raise


def _iter_bare_repos(git_root: str) -> List[str]:
    if not os.path.isdir(git_root) or os.path.islink(git_root):
        return []
    found: List[str] = []
    for dirpath, dirnames, filenames in os.walk(git_root, followlinks=False):
        if "HEAD" in filenames and "objects" in dirnames:
            found.append(dirpath)
            dirnames[:] = []
            continue
        dirnames[:] = [d for d in sorted(dirnames) if not os.path.islink(os.path.join(dirpath, d))]
    return found


def _delete_snapshot_refs(
    repo_dir: str,
    tree_name: str,
    within: str,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Set[str]:
    touched: Set[str] = set()
    git_root = os.path.join(repo_dir, "git")
    if not os.path.isdir(git_root) or os.path.islink(git_root):
        return touched
    _assert_strictly_inside(git_root, within)
    ref = f"refs/snapshots/{tree_name}"
    for bare_dir in _iter_bare_repos(git_root):
        _assert_strictly_inside(bare_dir, within)
        try:
            if _git_proc(["--git-dir=" + bare_dir, "show-ref", "--verify", "-q", ref], env=env).returncode == 0:
                if _git_proc(["--git-dir=" + bare_dir, "update-ref", "-d", ref], env=env).returncode == 0:
                    touched.add(bare_dir)
        except OSError:
            continue
    return touched


def _gc_auto_bares(
    bares: Set[str],
    within: str,
    *,
    env: Optional[Mapping[str, str]] = None,
    timeout: Optional[float] = None,
) -> None:
    gc_deadline: Optional[float] = (
        time.monotonic() + max(0.0, timeout) if timeout is not None else None
    )
    for bare_dir in sorted(bares):
        try:
            _assert_strictly_inside(bare_dir, within)
        except ValueError:
            continue
        if os.path.isdir(bare_dir):
            call_timeout: Optional[float] = None
            if gc_deadline is not None:
                call_timeout = gc_deadline - time.monotonic()
                if call_timeout <= 0:
                    break
            # In the foreground: systemd stops everything the service leaves behind, a background gc too
            foreground = ["-c", "gc.autoDetach=false", "-c", "maintenance.autoDetach=false"]
            try:
                _git_proc(
                    [*foreground, "--git-dir=" + bare_dir, "gc", "--auto", "-q"],
                    env=env,
                    timeout=call_timeout,
                )
            except (OSError, subprocess.TimeoutExpired):
                continue


def _read_tree_used(meta_path: str) -> float:
    try:
        with open(meta_path, "r", encoding="utf-8") as fh:
            meta = json.load(fh)
        if isinstance(meta, dict):
            raw_used = meta.get("used")
            if isinstance(raw_used, (int, float)) and not isinstance(raw_used, bool) and math.isfinite(raw_used):
                return float(raw_used)
    except (OSError, ValueError):
        pass
    try:
        return float(os.lstat(meta_path).st_mtime)
    except OSError:
        return 0.0


def _delete_tree_entry(
    store: Store,
    repo_name: str,
    tree_name: str,
    tree_dir: str,
    meta_path: str,
    lock_path: str,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Set[str]:
    lock = FileLock(lock_path)
    if not lock.acquire(wait=0):
        return set()
    removed = False
    try:
        prev = lock.read().strip()
        if prev and _unit_is_active(prev, env=env):
            return set()
        _safe_rmtree(tree_dir, within=store.root)
        touched = _delete_snapshot_refs(os.path.join(store.root, repo_name), tree_name, store.root, env=env)
        _safe_unlink(meta_path, within=store.root)
        removed = True
        return touched
    finally:
        lock.release(remove=removed)


def make_room(
    store: Store,
    min_free_bytes: int,
    now: float,
    *,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    candidates: List[Tuple[float, str, str, str, str, str]] = []
    if os.path.isdir(store.root):
        try:
            repo_entries = sorted(os.listdir(store.root))
        except OSError:
            repo_entries = []
        for repo_name in repo_entries:
            if repo_name in ("locks", ".", ".."):
                continue
            repo_dir = os.path.join(store.root, repo_name)
            trees_dir = os.path.join(repo_dir, "trees")
            if os.path.islink(repo_dir) or not os.path.isdir(repo_dir) or os.path.islink(trees_dir):
                continue
            seen_trees: Set[str] = set()
            if os.path.isdir(trees_dir):
                try:
                    entries = sorted(os.listdir(trees_dir))
                except OSError:
                    entries = []
                for fname in entries:
                    if not fname.endswith(".json"):
                        continue
                    tree_name = fname[:-5]
                    if not tree_name or tree_name in (".", "..") or (repo_name == store.repo and tree_name == store.tree):
                        continue
                    meta_path = os.path.join(trees_dir, fname)
                    if os.path.islink(meta_path) or not os.path.isfile(meta_path):
                        continue
                    seen_trees.add(tree_name)
                    candidates.append((
                        _read_tree_used(meta_path),
                        repo_name,
                        tree_name,
                        os.path.join(trees_dir, tree_name),
                        meta_path,
                        os.path.join(store.locks_dir, f"tree-{repo_name}-{tree_name}.lock"),
                    ))
                for entry_name in entries:
                    if (
                        entry_name in seen_trees
                        or entry_name.startswith(".")
                        or entry_name in (".", "..")
                        or entry_name.endswith(".json")
                        or (repo_name == store.repo and entry_name == store.tree)
                    ):
                        continue
                    tree_dir = os.path.join(trees_dir, entry_name)
                    if os.path.islink(tree_dir) or not os.path.isdir(tree_dir):
                        continue
                    try:
                        used = float(os.lstat(tree_dir).st_mtime)
                    except OSError:
                        used = 0.0
                    seen_trees.add(entry_name)
                    candidates.append((
                        used,
                        repo_name,
                        entry_name,
                        tree_dir,
                        os.path.join(trees_dir, f"{entry_name}.json"),
                        os.path.join(store.locks_dir, f"tree-{repo_name}-{entry_name}.lock"),
                    ))
            for bare_dir in _iter_bare_repos(os.path.join(repo_dir, "git")):
                try:
                    _assert_strictly_inside(bare_dir, store.root)
                    proc = _git_proc(
                        ["--git-dir=" + bare_dir, "for-each-ref", "--format=%(refname:strip=2)", "refs/snapshots"],
                        env=env,
                    )
                except (OSError, ValueError):
                    continue
                if proc.returncode != 0:
                    continue
                for line in proc.stdout.decode("utf-8", errors="replace").splitlines():
                    tree_name = line.strip()
                    if not tree_name or tree_name in seen_trees:
                        continue
                    try:
                        _validate_slug(tree_name, "tree")
                    except ValueError:
                        continue
                    if repo_name == store.repo and tree_name == store.tree:
                        continue
                    seen_trees.add(tree_name)
                    lock_path = os.path.join(store.locks_dir, f"tree-{repo_name}-{tree_name}.lock")
                    try:
                        used = float(os.lstat(lock_path).st_mtime)
                    except OSError:
                        used = 0.0
                    candidates.append((
                        used,
                        repo_name,
                        tree_name,
                        os.path.join(trees_dir, tree_name),
                        os.path.join(trees_dir, f"{tree_name}.json"),
                        lock_path,
                    ))

    candidates.sort(key=lambda item: (item[0], item[1], item[2]))

    def _delete(entry: Tuple[float, str, str, str, str, str]) -> Set[str]:
        try:
            return _delete_tree_entry(store, *entry[1:], env=env)
        except OSError:
            return set()  # e.g. files of a container's root: it keeps its metadata, the next run tries again

    remaining: List[Tuple[float, str, str, str, str, str]] = []
    touched: Set[str] = set()
    for entry in candidates:
        if now - entry[0] > _TREE_MAX_AGE_SECONDS:
            touched.update(_delete(entry))
        else:
            remaining.append(entry)
    _gc_auto_bares(touched, store.root, env=env)

    touched2: Set[str] = set()
    try:
        if min_free_bytes > 0:
            for entry in remaining:
                if _disk_free_bytes(store.root) >= min_free_bytes:
                    break
                touched2.update(_delete(entry))
        _gc_auto_bares(touched2, store.root, env=env)
        free = _disk_free_bytes(store.root)
    except OSError as exc:
        raise NotStarted(f"cannot check free disk space in {store.root}: {exc}") from exc
    if free < min_free_bytes:
        raise NotStarted(
            f"not enough free disk space in {store.root}: "
            f"{free / float(1024 ** 3):.1f} GiB free, need {min_free_bytes / float(1024 ** 3):.1f} GiB"
        )


def _write_alternates(git_dir: str, bare_objects: str) -> None:
    objects_dir = os.path.join(git_dir, "objects")
    if not os.path.isdir(objects_dir):
        return
    info_dir = os.path.join(objects_dir, "info")
    os.makedirs(info_dir, exist_ok=True)
    alt_path = os.path.join(info_dir, "alternates")
    if bare_objects.startswith(("#", '"')) or any(ch in bare_objects for ch in ('"', "\\", "\n")):
        escaped = bare_objects.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")
        expected = f'"{escaped}"\n'
    else:
        expected = bare_objects + "\n"
    try:
        with open(alt_path, "r", encoding="utf-8", errors="surrogateescape") as fh:
            if fh.read() == expected:
                return
    except OSError:
        pass
    with open(alt_path, "w", encoding="utf-8", errors="surrogateescape") as fh:
        fh.write(expected)


def _remove_stale_git_locks(git_dir: str, *, within: str) -> None:
    _assert_strictly_inside(git_dir, within)
    dirs: List[str] = [git_dir]
    refs_dir = os.path.join(git_dir, "refs")
    if os.path.isdir(refs_dir) and not os.path.islink(refs_dir):
        for dirpath, dirnames, _files in os.walk(refs_dir, followlinks=False):
            dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
            dirs.append(dirpath)
    for directory in dirs:
        try:
            names = os.listdir(directory)
        except OSError:
            continue
        for name in names:
            if name.endswith(".lock"):
                lock_file = os.path.join(directory, name)
                if os.path.isfile(lock_file) and not os.path.islink(lock_file):
                    _safe_unlink(lock_file, within=within)


def _sanitize_exclude_lines(patterns: Sequence[str]) -> List[str]:
    lines: List[str] = []
    for pat in patterns:
        if not isinstance(pat, str) or not pat or any(ch in pat for ch in ("\x00", "\n", "\r")):
            continue
        if pat.startswith(("#", "!")):
            pat = "\\" + pat
        lines.append(pat)
    return lines


def _git_base_args(part_dir: str, git_dir: str, empty_tree: str) -> List[str]:
    return [
        "--git-dir=" + git_dir, "--work-tree=" + part_dir, "-C", part_dir,
        "--attr-source=" + empty_tree,
        "-c", "core.autocrlf=false", "-c", "core.attributesFile=" + os.devnull,
        "-c", "core.hooksPath=" + os.devnull, "-c", "core.fsmonitor=false",
        "-c", "submodule.recurse=false", "-c", "gc.auto=0",
    ]


def _lay_out_once(
    store: Store,
    validated_parts: Sequence[Tuple[str, Tuple[str, ...], str, str, Tuple[str, ...], Tuple[str, ...]]],
    validated_absent: Sequence[Tuple[str, ...]],
    clean_excludes: Sequence[str],
    *,
    env: Optional[Mapping[str, str]] = None,
) -> None:
    if os.path.islink(store.repo_dir) or os.path.islink(store.trees_dir):
        raise NotStarted("store ancestor directory is a symlink")
    os.makedirs(store.trees_dir, mode=0o700, exist_ok=True)
    if os.path.islink(store.tree_dir):
        raise _LayoutError("worktree directory is a symlink")
    laid_out: List[Tuple[str, str, str, str, str, str, Tuple[str, ...], Tuple[str, ...]]] = []

    for part_rel, comps, commit, head, staged_added, staged_removed in validated_parts:
        part_dir = _resolve_layout_dir(store, comps, allow_leaf_symlink=False)
        git_dir = os.path.join(part_dir, ".git")
        bare_path = store.bare(part_rel, env=env)

        if os.path.islink(git_dir) or (os.path.lexists(git_dir) and not os.path.isdir(git_dir)):
            raise _LayoutError(f"corrupted .git entry in {part_rel or 'root'}")

        if not os.path.isdir(git_dir):
            os.makedirs(part_dir, exist_ok=True)
            _run_git(
                ["-c", "core.hooksPath=" + os.devnull, "-c", "init.templateDir=", "init", "-q", part_dir],
                label="init",
                env=env,
            )
            _run_git(["--git-dir=" + git_dir, "config", "core.autocrlf", "false"], label="config", env=env)

        _write_alternates(git_dir, os.path.join(bare_path, "objects"))
        _remove_stale_git_locks(git_dir, within=store.root)
        empty_tree = _run_git(["--git-dir=" + git_dir, "hash-object", "-t", "tree", os.devnull], cwd=part_dir, label="hash-object", env=env).decode("ascii").strip()
        g = _git_base_args(part_dir, git_dir, empty_tree)

        _run_git([*g, "fetch", "-q", "--force", "--prune", "--no-write-fetch-head", bare_path, "+refs/tags/*:refs/tags/*"], cwd=part_dir, label="fetch", env=env)
        if _git_proc([*g, "rev-parse", "--verify", "-q", "refs/remote-run/snapshot^{commit}"], cwd=part_dir, env=env).returncode == 0:
            _run_git([*g, "reset", "-q", "--mixed", "refs/remote-run/snapshot"], cwd=part_dir, label="reset", env=env)

        _run_git([*g, "checkout", "-q", "--force", "--detach", commit], cwd=part_dir, label="checkout", env=env)
        _run_git([*g, "update-ref", "refs/remote-run/snapshot", commit], cwd=part_dir, label="update-ref", env=env)

        clean_args = [*g, "clean", "-ffdxq"]
        for exc_pat in clean_excludes:
            clean_args.extend(["-e", exc_pat])
        _run_git(clean_args, cwd=part_dir, label="clean", env=env)
        laid_out.append((part_rel, part_dir, git_dir, commit, head, empty_tree, staged_added, staged_removed))

    for comps in validated_absent:
        target = _resolve_layout_dir(store, comps, allow_leaf_symlink=True)
        _safe_rmtree(target, within=store.tree_dir)
        os.makedirs(target, exist_ok=True)

    exclude_lines = _sanitize_exclude_lines(clean_excludes)
    for part_rel, part_dir, git_dir, commit, _head, empty_tree, _added, _removed in laid_out:
        g = _git_base_args(part_dir, git_dir, empty_tree)
        label = part_rel or "root"
        actual_head = _run_git([*g, "rev-parse", "--verify", "HEAD"], cwd=part_dir, label="rev-parse", env=env).decode("ascii").strip()
        if actual_head != commit:
            raise _LayoutError(f"HEAD mismatch in {label}: expected {commit}, got {actual_head}")
        exclude_path: Optional[str] = None
        try:
            if exclude_lines:
                exclude_path = os.path.join(
                    git_dir, f"remote-run-keep-{os.getpid()}-{os.urandom(4).hex()}.exclude"
                )
                fd = os.open(exclude_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, 0o600)
                try:
                    data = ("\n".join(exclude_lines) + "\n").encode("utf-8", errors="surrogateescape")
                    view = memoryview(data)
                    written = 0
                    while written < len(view):
                        written += os.write(fd, view[written:])
                finally:
                    os.close(fd)
                excludes_arg = ("-c", "core.excludesFile=" + exclude_path)
            else:
                excludes_arg = ("-c", "core.excludesFile=" + os.devnull)
            status = _run_git(
                [*g, *excludes_arg, "status", "--porcelain", "--untracked-files=normal", "--ignore-submodules=none"],
                cwd=part_dir, label="status", env=env,
            ).decode("utf-8", errors="replace")
        finally:
            if exclude_path is not None:
                try:
                    os.unlink(exclude_path)
                except FileNotFoundError:
                    pass
        if status.strip():
            raise _LayoutError(f"worktree not clean after layout in {label}: {status.strip()[:200]}")

    for _part_rel, part_dir, git_dir, _commit, head, empty_tree, staged_added, staged_removed in laid_out:
        g = _git_base_args(part_dir, git_dir, empty_tree)
        _run_git([*g, "reset", "-q", "--mixed", head], cwd=part_dir, label="reset", env=env)
        if staged_added:
            add_payload = b"\x00".join(p.encode("utf-8") for p in staged_added) + b"\x00"
            _run_git(
                # --replace: the new file may stand where HEAD has a directory, or the other way round
                [*g, "update-index", "--add", "--replace", "-z", "--stdin"],
                cwd=part_dir,
                label="update-index",
                env=env,
                input=add_payload,
            )
        if staged_removed:
            rm_payload = b"\x00".join(p.encode("utf-8") for p in staged_removed) + b"\x00"
            _run_git(
                [*g, "update-index", "--force-remove", "-z", "--stdin"],
                cwd=part_dir,
                label="update-index",
                env=env,
                input=rm_payload,
            )


def lay_out(
    store: Store,
    parts: Sequence[dict],
    absent: Sequence[str],
    keep: Sequence[str],
    *,
    env: Optional[Mapping[str, str]] = None,
) -> Optional[str]:
    if not parts:
        raise NotStarted("no snapshot parts to lay out")

    validated_parts: List[Tuple[str, Tuple[str, ...], str, str, Tuple[str, ...], Tuple[str, ...]]] = []
    for raw in parts:
        if not isinstance(raw, dict):
            raise NotStarted("invalid snapshot part entry")
        part_rel, commit, head = raw.get("path"), raw.get("commit"), raw.get("head")
        if not isinstance(part_rel, str):
            raise NotStarted(f"invalid part path: {part_rel!r}")
        if not isinstance(commit, str) or not commit or not isinstance(head, str) or not head:
            raise NotStarted(f"missing commit or head for part {part_rel!r}")
        comps = _validate_relpath(part_rel, allow_empty=True)
        raw_added = raw.get("staged_added") or ()
        raw_removed = raw.get("staged_removed") or ()
        if isinstance(raw_added, (str, bytes)) or not isinstance(raw_added, (list, tuple)):
            raise NotStarted(f"invalid staged_added for part {part_rel!r}")
        if isinstance(raw_removed, (str, bytes)) or not isinstance(raw_removed, (list, tuple)):
            raise NotStarted(f"invalid staged_removed for part {part_rel!r}")
        staged_added_list: List[str] = []
        for item in raw_added:
            _validate_relpath(item, allow_empty=False)
            staged_added_list.append(item)
        staged_removed_list: List[str] = []
        for item in raw_removed:
            _validate_relpath(item, allow_empty=False)
            staged_removed_list.append(item)
        validated_parts.append(
            (part_rel, comps, commit, head, tuple(staged_added_list), tuple(staged_removed_list))
        )

    validated_parts.sort(key=lambda p: (0 if p[0] == "" else p[0].count("/") + 1, p[0]))
    validated_absent = [_validate_relpath(rel, allow_empty=False) for rel in absent]
    clean_excludes = [str(name).rstrip("/") + "/" for name in keep if str(name).rstrip("/")]

    first_error: Optional[str] = None
    for attempt in (1, 2):
        try:
            _lay_out_once(store, validated_parts, validated_absent, clean_excludes, env=env)
            return first_error
        except (_LayoutError, OSError) as exc:
            reason = str(exc).strip() or "layout failed"
            if attempt == 1:
                first_error = reason
                _safe_rmtree(store.tree_dir, within=store.root)
            else:
                raise NotStarted(reason) from exc
    return first_error


def _tree_size_bytes(tree_dir: str) -> int:
    if not os.path.lexists(tree_dir):
        return 0
    try:
        st = os.lstat(tree_dir)
    except OSError:
        return 0
    if not stat.S_ISDIR(st.st_mode):
        return st.st_size
    total = 0
    stack = [tree_dir]
    while stack:
        try:
            with os.scandir(stack.pop()) as it:
                for entry in it:
                    try:
                        est = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    total += est.st_size
                    if stat.S_ISDIR(est.st_mode):
                        stack.append(entry.path)
        except OSError:
            continue
    return total


def remember(store: Store, source: str, now: float) -> None:
    os.makedirs(store.trees_dir, mode=0o700, exist_ok=True)
    payload = (
        json.dumps({"path": os.fspath(source), "used": now, "bytes": _tree_size_bytes(store.tree_dir)}, separators=(",", ":"))
        + "\n"
    ).encode("utf-8")
    tmp_path = os.path.join(store.trees_dir, f".{store.tree}.tmp.{os.getpid()}.{os.urandom(4).hex()}")
    fd = os.open(tmp_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, 0o600)
    try:
        view = memoryview(payload)
        written = 0
        while written < len(view):
            written += os.write(fd, view[written:])
        os.close(fd)
        fd = -1
        os.replace(tmp_path, store.meta_path)
    except BaseException:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


_REMOTE_ENV_BASELINE: Tuple[str, ...] = (
    "HOME",
    "USER",
    "LOGNAME",
    "SHELL",
    "PATH",
    "TMPDIR",
    "XDG_RUNTIME_DIR",
    "DBUS_SESSION_BUS_ADDRESS",
    "DOCKER_HOST",
    "JAVA_HOME",
    "ANDROID_HOME",
    "GRADLE_USER_HOME",
    "CARGO_HOME",
    "RUSTUP_HOME",
)


def _parse_jdk_major(text: str) -> Optional[str]:
    lines = [
        line for line in text.splitlines()
        if not line.lstrip().startswith("Picked up ")
    ]
    filtered = "\n".join(lines)
    version_str: Optional[str] = None
    for line in lines:
        match = re.search(r'\b(?:openjdk|java)\s+version\s+"([^"]+)"', line, re.IGNORECASE)
        if match:
            version_str = match.group(1)
            break
    if version_str is None:
        for line in lines:
            if "version" in line.lower():
                match = re.search(r'"([^"]+)"', line)
                if match:
                    version_str = match.group(1)
                    break
    if version_str is None:
        match = re.search(r'"(\d+(?:\.\d+)*[^"]*)"', filtered)
        if match:
            version_str = match.group(1)
    if version_str is None:
        match = re.search(r"\b(?:openjdk|java)\s+(\d+(?:\.\d+)*)", filtered, re.IGNORECASE)
        if match:
            version_str = match.group(1)
    if not version_str:
        return None
    m_old = re.match(r"^1\.(\d+)", version_str)
    if m_old:
        return f"JDK {int(m_old.group(1))}"
    m_new = re.match(r"^(\d+)", version_str)
    if m_new:
        return f"JDK {int(m_new.group(1))}"
    return None


def _proc_detail(stderr: bytes, stdout: bytes) -> str:
    raw = (
        stderr.decode("utf-8", errors="replace").strip()
        or stdout.decode("utf-8", errors="replace").strip()
    )
    if not raw:
        return ""
    collapsed = "; ".join(line.strip() for line in raw.splitlines() if line.strip())
    return collapsed[:200]


_CARGO_GLOBAL_NO_VALUE_OPTS: FrozenSet[str] = frozenset(
    ("--locked", "--verbose", "-v", "-vv", "--quiet", "-q")
)


def _cargo_subcommand(argv: Sequence[str]) -> Optional[str]:
    i = 1
    n = len(argv)
    if i < n and isinstance(argv[i], str) and argv[i].startswith("+"):
        i += 1
    while i < n:
        arg = argv[i]
        if not isinstance(arg, str):
            return None
        if arg == "--":
            return None
        if arg in _CARGO_GLOBAL_NO_VALUE_OPTS:
            i += 1
            continue
        if arg == "--color":
            i += 2
            continue
        if arg.startswith("--color="):
            i += 1
            continue
        if arg.startswith("-"):
            return None
        return arg
    return None


def toolchain(
    tool: str,
    argv: Sequence[str],
    cwd: str,
    env: Mapping[str, str],
) -> Optional[str]:
    env_dict = {str(k): str(v) for k, v in env.items()}
    if tool == "cargo":
        cargo_bin = shutil.which("cargo", path=env_dict.get("PATH", ""))
        if not cargo_bin:
            raise NotStarted("cargo not found")
        tc_args: List[str] = []
        if len(argv) > 1 and isinstance(argv[1], str) and argv[1].startswith("+"):
            tc_args.append(argv[1])
        cmd = [cargo_bin, *tc_args, "--version"]
        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                env=env_dict,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise NotStarted("cargo not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise NotStarted("cargo --version timed out") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise NotStarted(f"cargo --version failed: {exc}") from exc
        if proc.returncode != 0:
            detail = _proc_detail(proc.stderr, proc.stdout)
            suffix = f": {detail}" if detail else ""
            raise NotStarted(f"cargo --version failed (exit {proc.returncode}){suffix}")
        text = (
            proc.stdout.decode("utf-8", errors="replace")
            + "\n"
            + proc.stderr.decode("utf-8", errors="replace")
        )
        match = re.search(r"\bcargo\s+(\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.]+)?)", text)
        version_str: Optional[str] = f"cargo {match.group(1)}" if match else None

        if _cargo_subcommand(argv) == "clippy":
            clippy_cmd = [cargo_bin, *tc_args, "clippy", "--version"]
            try:
                cproc = subprocess.run(
                    clippy_cmd,
                    cwd=cwd,
                    env=env_dict,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=15,
                    check=False,
                )
            except (FileNotFoundError, PermissionError) as exc:
                raise NotStarted("cargo clippy not found") from exc
            except subprocess.TimeoutExpired as exc:
                raise NotStarted("cargo clippy --version timed out") from exc
            except (OSError, subprocess.SubprocessError) as exc:
                raise NotStarted(f"cargo clippy --version failed: {exc}") from exc
            if cproc.returncode != 0:
                detail = _proc_detail(cproc.stderr, cproc.stdout)
                suffix = f": {detail}" if detail else ""
                raise NotStarted(f"cargo clippy --version failed (exit {cproc.returncode}){suffix}")

        for var in ("RUSTC_WRAPPER", "RUSTC_WORKSPACE_WRAPPER"):
            val = env_dict.get(var, "").strip()
            if not val:
                continue
            if "/" in val or os.sep in val:
                candidate = val if os.path.isabs(val) else os.path.join(cwd, val)
                found_wrapper = os.path.isfile(candidate) and os.access(candidate, os.X_OK)
            else:
                found_wrapper = bool(shutil.which(val, path=env_dict.get("PATH", "")))
            if not found_wrapper:
                raise NotStarted(f"{var} {val!r} not found")

        return version_str

    if tool == "gradle":
        java_home = env_dict.get("JAVA_HOME", "")
        if java_home:
            java_bin = os.path.join(os.path.expanduser(java_home), "bin", "java")
            if not (os.path.isfile(java_bin) and os.access(java_bin, os.X_OK)):
                raise NotStarted(f"java not found at {java_bin}")
        else:
            found = shutil.which("java", path=env_dict.get("PATH", ""))
            if not found:
                raise NotStarted("java not found")
            java_bin = found
        try:
            proc = subprocess.run(
                [java_bin, "-version"],
                cwd=cwd,
                env=env_dict,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=15,
                check=False,
            )
        except (FileNotFoundError, PermissionError) as exc:
            raise NotStarted("java not found") from exc
        except subprocess.TimeoutExpired as exc:
            raise NotStarted("java -version timed out") from exc
        except (OSError, subprocess.SubprocessError) as exc:
            raise NotStarted(f"java -version failed: {exc}") from exc
        if proc.returncode != 0:
            detail = _proc_detail(proc.stderr, proc.stdout)
            suffix = f": {detail}" if detail else ""
            raise NotStarted(f"java -version failed (exit {proc.returncode}){suffix}")
        text = (
            proc.stderr.decode("utf-8", errors="replace")
            + "\n"
            + proc.stdout.decode("utf-8", errors="replace")
        )
        return _parse_jdk_major(text)

    return None


def _compile_report_patterns(patterns: Sequence[str]) -> List[Tuple[str, ...]]:
    compiled: List[Tuple[str, ...]] = []
    for raw in patterns:
        if not isinstance(raw, str) or "\x00" in raw or "\\" in raw:
            continue
        norm = raw.strip().rstrip("/")
        while norm.startswith("./"):
            norm = norm[2:]
        if not norm or norm.startswith("/"):
            continue
        raw_parts = norm.split("/")
        if any(part in ("", ".", "..", ".git") for part in raw_parts):
            continue
        parts: List[str] = []
        for part in raw_parts:
            if part == "**" and parts and parts[-1] == "**":
                continue
            parts.append(part)
        if parts:
            compiled.append(tuple(parts))
    return compiled


@functools.lru_cache(maxsize=4096)
def _match_segments(rel_parts: Tuple[str, ...], pat_parts: Tuple[str, ...]) -> bool:
    if not pat_parts:
        return not rel_parts
    head = pat_parts[0]
    if head == "**":
        if _match_segments(rel_parts, pat_parts[1:]):
            return True
        if rel_parts:
            return _match_segments(rel_parts[1:], pat_parts)
        return False
    if not rel_parts:
        return False
    if not fnmatch.fnmatchcase(rel_parts[0], head):
        return False
    return _match_segments(rel_parts[1:], pat_parts[1:])


def _dir_touched_since(path: str, since_ns: int) -> bool:
    try:
        if os.lstat(path).st_ctime_ns >= since_ns:
            return True
    except OSError:
        return False
    stack = [path]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                for entry in it:
                    try:
                        st = entry.stat(follow_symlinks=False)
                    except OSError:
                        continue
                    if st.st_ctime_ns >= since_ns:
                        return True
                    if stat.S_ISDIR(st.st_mode):
                        stack.append(entry.path)
        except OSError:
            continue
    return False


def changed(tree: str, patterns: Sequence[str], since_ns: int) -> List[str]:
    compiled = _compile_report_patterns(patterns)
    if not compiled:
        return []
    base = os.path.normpath(os.fspath(tree))
    if not os.path.isdir(base):
        return []

    found: List[str] = []
    for dirpath, dirnames, _filenames in os.walk(base, topdown=True, followlinks=False):
        if dirpath != base:
            rel = os.path.relpath(dirpath, base)
            rel_parts = tuple(rel.split(os.sep))
            if any(_match_segments(rel_parts, pat) for pat in compiled):
                dirnames[:] = []
                if _dir_touched_since(dirpath, since_ns):
                    found.append("/".join(rel_parts))
                continue
        dirnames[:] = [
            d
            for d in sorted(dirnames)
            if d not in (".git", "node_modules")
            and not os.path.islink(os.path.join(dirpath, d))
        ]
    found.sort()
    return found


def _fs_now_ns(directory: str) -> int:
    probe_path = os.path.join(
        directory, f".remote-run-ts-{os.getpid()}-{os.urandom(4).hex()}"
    )
    fd = os.open(probe_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, 0o600)
    try:
        return os.fstat(fd).st_ctime_ns
    finally:
        os.close(fd)
        try:
            os.unlink(probe_path)
        except FileNotFoundError:
            pass


class _TarChannelWriter:
    def __init__(self, channel: Channel, chunk_size: int = 65536) -> None:
        self._channel: Channel = channel
        self._chunk_size: int = chunk_size
        self._buf: bytearray = bytearray()

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        self._buf.extend(data)
        while len(self._buf) >= self._chunk_size:
            chunk = bytes(self._buf[: self._chunk_size])
            del self._buf[: self._chunk_size]
            self._channel.send(b"T", chunk)
        return len(data)

    def flush(self) -> None:
        if self._buf:
            chunk = bytes(self._buf)
            self._buf.clear()
            self._channel.send(b"T", chunk)


def _stream_reports(channel: Channel, tree_dir: str, report_dirs: Sequence[str]) -> None:
    writer = _TarChannelWriter(channel)
    open_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC
    # Not mode="w|gz": before Python 3.12 tarfile takes no compresslevel for a stream
    with gzip.GzipFile(fileobj=writer, mode="wb", compresslevel=1) as packed, tarfile.open(
        fileobj=packed, mode="w|"
    ) as tar:
        for rel_dir in report_dirs:
            abs_dir = os.path.join(tree_dir, *rel_dir.split("/"))
            try:
                root_st = os.lstat(abs_dir)
            except OSError as exc:
                raise _ReportStreamError(f"cannot stat report directory {rel_dir}: {exc}") from exc
            if stat.S_ISLNK(root_st.st_mode):
                continue
            if not stat.S_ISDIR(root_st.st_mode):
                continue

            root_info = tarfile.TarInfo(name=rel_dir)
            root_info.type = tarfile.DIRTYPE
            root_info.mode = stat.S_IMODE(root_st.st_mode)
            root_info.mtime = int(root_st.st_mtime)
            tar.addfile(root_info)

            stack: List[Tuple[str, str]] = [(abs_dir, rel_dir)]
            while stack:
                cur_abs, cur_rel = stack.pop()
                try:
                    entries = sorted(os.listdir(cur_abs))
                except OSError as exc:
                    raise _ReportStreamError(f"cannot list report directory {cur_rel}: {exc}") from exc
                subdirs: List[Tuple[str, str]] = []
                for name in entries:
                    entry_path = os.path.join(cur_abs, name)
                    arcname = f"{cur_rel}/{name}"
                    try:
                        st = os.lstat(entry_path)
                    except OSError as exc:
                        raise _ReportStreamError(f"cannot stat report entry {arcname}: {exc}") from exc
                    if stat.S_ISLNK(st.st_mode):
                        continue
                    if stat.S_ISDIR(st.st_mode):
                        dinfo = tarfile.TarInfo(name=arcname)
                        dinfo.type = tarfile.DIRTYPE
                        dinfo.mode = stat.S_IMODE(st.st_mode)
                        dinfo.mtime = int(st.st_mtime)
                        tar.addfile(dinfo)
                        subdirs.append((entry_path, arcname))
                    elif stat.S_ISREG(st.st_mode):
                        try:
                            fd = os.open(entry_path, open_flags)
                        except OSError as exc:
                            if exc.errno == errno.ELOOP:
                                continue
                            raise _ReportStreamError(f"cannot open report file {arcname}: {exc}") from exc
                        try:
                            fst = os.fstat(fd)
                            if not stat.S_ISREG(fst.st_mode):
                                os.close(fd)
                                continue
                            fh = os.fdopen(fd, "rb")
                        except OSError as exc:
                            try:
                                os.close(fd)
                            except OSError:
                                pass
                            raise _ReportStreamError(f"cannot read report file {arcname}: {exc}") from exc
                        with fh:
                            finfo = tarfile.TarInfo(name=arcname)
                            finfo.type = tarfile.REGTYPE
                            finfo.size = fst.st_size
                            finfo.mode = stat.S_IMODE(fst.st_mode)
                            finfo.mtime = int(fst.st_mtime)
                            try:
                                tar.addfile(finfo, fh)
                            except OSError as exc:
                                raise _ReportStreamError(f"cannot read report file {arcname}: {exc}") from exc
                for sub in reversed(subdirs):
                    stack.append(sub)
    writer.flush()


def _run_mode() -> None:
    service_start = time.monotonic()
    channel = Channel(sys.stdin.buffer, sys.stdout.buffer)
    msg_queue: Any = queue.Queue()
    watch_cond = threading.Condition()
    watch_state: Dict[str, Any] = {
        "watching": True,
        "last_seen": time.monotonic(),
        "silence": 60.0,
    }

    def _stop_watching() -> None:
        with watch_cond:
            watch_state["watching"] = False
            watch_cond.notify_all()

    def _set_silence(seconds: float) -> None:
        with watch_cond:
            watch_state["silence"] = max(0.1, float(seconds))
            watch_state["last_seen"] = time.monotonic()
            watch_cond.notify_all()

    def _reader_loop() -> None:
        while True:
            try:
                frame = channel.receive()
            except OSError:
                frame = None
            if frame is None:
                with watch_cond:
                    if watch_state["watching"]:
                        os._exit(75)
                msg_queue.put(None)
                return
            kind, payload = frame
            with watch_cond:
                watch_state["last_seen"] = time.monotonic()
            if kind == b"H":
                continue
            if kind == b"J":
                try:
                    msg = json.loads(payload.decode("utf-8"))
                except (ValueError, UnicodeDecodeError):
                    with watch_cond:
                        if watch_state["watching"]:
                            os._exit(75)
                    msg_queue.put(None)
                    return
                if isinstance(msg, dict) and msg.get("type") == "done":
                    _stop_watching()
                    msg_queue.put(msg)
                    return
                msg_queue.put(msg)

    def _watchdog_loop() -> None:
        while True:
            with watch_cond:
                if not watch_state["watching"]:
                    return
                now = time.monotonic()
                remaining = (watch_state["last_seen"] + watch_state["silence"]) - now
                if remaining <= 0:
                    os._exit(75)
                watch_cond.wait(timeout=min(remaining, 0.2))

    reader_thread = threading.Thread(target=_reader_loop, daemon=True)
    watchdog_thread = threading.Thread(target=_watchdog_loop, daemon=True)
    reader_thread.start()
    watchdog_thread.start()

    locks: List[FileLock] = []
    store: Optional[Store] = None
    setup_env: Dict[str, str] = dict(os.environ)
    bares: Dict[str, str] = {}
    laid_out = False
    source = ""
    child: Optional[subprocess.Popen] = None
    t_out: Optional[threading.Thread] = None
    t_err: Optional[threading.Thread] = None

    def _refuse(reason: str, *, journal_reason: str = "") -> None:
        _stop_watching()
        payload: Dict[str, Any] = {"type": "refused", "reason": reason}
        if journal_reason:
            payload["journal_reason"] = journal_reason
        try:
            channel.send_json(payload)
        except OSError:
            pass

    try:
        run_msg = msg_queue.get()
        if not isinstance(run_msg, dict) or run_msg.get("type") != "run":
            _refuse("expected run message")
            return

        try:
            raw_silence = run_msg.get("silence", 60.0)
            if isinstance(raw_silence, bool):
                raise ValueError("silence must be a number")
            silence_val = float(raw_silence)
            if not math.isfinite(silence_val) or silence_val <= 0:
                raise ValueError("silence must be a positive finite number")
            _set_silence(silence_val)
            raw_max = run_msg.get("max_minutes", 60.0)
            if isinstance(raw_max, bool):
                raise ValueError("max_minutes must be a number")
            max_minutes = float(raw_max)
            if not math.isfinite(max_minutes) or max_minutes <= 0:
                raise ValueError("max_minutes must be a positive finite number")
            # From the start of the service, like RuntimeMaxSec: systemd would stop the run without a reason
            deadline = service_start + max_minutes * 60.0
            setup_env = _overlay_env(run_msg.get("machine_env"))
            store = Store(str(run_msg["root"]), str(run_msg["repo"]), str(run_msg["tree"]))
            locks = reserve(
                store,
                int(run_msg.get("slots", 1)),
                str(run_msg.get("unit", "")),
                float(run_msg.get("stop_wait", 15.0)),
                env=setup_env,
            )
            if bool(run_msg.get("fresh", False)):
                _safe_rmtree(store.tree_dir, within=store.root)
                _safe_unlink(store.meta_path, within=store.root)
            make_room(store, int(run_msg.get("min_free_bytes", 0)), time.time(), env=setup_env)
            part_paths = [str(p) for p in run_msg.get("part_paths", ())]
            for part_path in part_paths:
                bares[part_path] = store.bare(part_path, env=setup_env)
        except (NotStarted, ValueError, KeyError, TypeError, OSError) as exc:
            _refuse(str(exc) or "failed to prepare worktree")
            return

        try:
            channel.send_json(
                {
                    "type": "ready",
                    "tree_dir": os.path.realpath(store.tree_dir),
                    "bares": bares,
                }
            )
        except OSError:
            return

        go_msg = msg_queue.get()
        if not isinstance(go_msg, dict) or go_msg.get("type") != "go":
            _refuse("expected go message")
            return

        source = str(go_msg.get("source", ""))
        reports_patterns = [str(item) for item in (go_msg.get("reports") or ())]
        since_ns = 0
        try:
            raw_mach = go_msg.get("machine_env")
            if isinstance(raw_mach, dict):
                for key, val in raw_mach.items():
                    setup_env[str(key)] = str(val)
            rebuilt_reason = lay_out(
                store,
                go_msg.get("parts") or (),
                go_msg.get("absent") or (),
                go_msg.get("keep") or (),
                env=setup_env,
            )
            laid_out = True
            if rebuilt_reason:
                channel.send_json({"type": "rebuilt", "reason": rebuilt_reason})

            build_env: Dict[str, str] = {}
            for key in _REMOTE_ENV_BASELINE:
                val = os.environ.get(key)
                if val is not None:
                    build_env[key] = val
            raw_fwd = go_msg.get("env")
            if isinstance(raw_fwd, dict):
                for key, val in raw_fwd.items():
                    build_env[str(key)] = str(val)
            if isinstance(raw_mach, dict):
                for key, val in raw_mach.items():
                    build_env[str(key)] = str(val)
            if build_env.get("JAVA_HOME", "").startswith("~"):
                build_env["JAVA_HOME"] = os.path.expanduser(build_env["JAVA_HOME"])
            build_env["RUSTUP_AUTO_INSTALL"] = "0"

            cwd_rel = str(go_msg.get("cwd_rel", ""))
            cwd_comps = _validate_relpath(cwd_rel, allow_empty=True)
            remote_cwd = _resolve_layout_dir(store, cwd_comps, allow_leaf_symlink=False)
            if not os.path.isdir(remote_cwd):
                raise NotStarted(f"working directory does not exist: {cwd_rel or '.'}")
            remote_cwd = os.path.realpath(remote_cwd)

            tool = str(go_msg.get("tool", ""))
            raw_argv = go_msg.get("argv") or ()
            remote_argv = [str(arg) for arg in raw_argv]
            if not remote_argv:
                raise NotStarted("empty command")

            program = str(go_msg.get("program", ""))
            if program not in ("gradle", "cargo"):
                prog_comps = _validate_relpath(program, allow_empty=False)
                remote_prog = os.path.realpath(
                    _resolve_layout_dir(store, prog_comps, allow_leaf_symlink=False)
                )
                remote_argv[0] = remote_prog

            if tool == "gradle" and "--no-daemon" not in remote_argv[1:]:
                remote_argv.append("--no-daemon")

            remote_tc = toolchain(tool, remote_argv, remote_cwd, build_env)
            local_tc = go_msg.get("local_toolchain")
            if local_tc is not None and remote_tc is not None and remote_tc != str(local_tc):
                raise NotStarted(f"toolchain mismatch: {remote_tc} there, {local_tc} here")

            before = [str(item) for item in (go_msg.get("before") or ())]
            if before:
                before_cwd = os.path.realpath(store.tree_dir)
                try:
                    bproc = subprocess.Popen(
                        before,
                        cwd=before_cwd,
                        env=build_env,
                        stdin=subprocess.DEVNULL,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                except OSError as exc:
                    raise NotStarted(f"before command failed: {exc}") from exc

                b_out = bytearray()
                b_err = bytearray()
                b_lock = threading.Lock()
                b_open = [True]

                def _drain_before(stream: Any, target: bytearray) -> None:
                    fd = stream.fileno()
                    try:
                        while True:
                            chunk = os.read(fd, 4096)
                            if not chunk:
                                break
                            with b_lock:
                                if not b_open[0]:
                                    break
                                if len(target) < 4096:
                                    target.extend(chunk[: 4096 - len(target)])
                    except OSError:
                        pass

                bt_out = threading.Thread(target=_drain_before, args=(bproc.stdout, b_out), daemon=True)
                bt_err = threading.Thread(target=_drain_before, args=(bproc.stderr, b_err), daemon=True)
                bt_out.start()
                bt_err.start()

                before_timed_out = False
                try:
                    bproc.wait(timeout=max(0.01, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    before_timed_out = True
                    try:
                        bproc.kill()
                    except OSError:
                        pass
                    try:
                        bproc.wait(timeout=2.0)
                    except subprocess.TimeoutExpired:
                        pass

                b_drain_deadline = time.monotonic() + 2.0
                for bt in (bt_out, bt_err):
                    bt.join(timeout=max(0.0, b_drain_deadline - time.monotonic()))
                with b_lock:
                    b_open[0] = False
                    out_bytes = bytes(b_out)
                    err_bytes = bytes(b_err)
                if bproc.stdout is not None and not bt_out.is_alive():
                    try:
                        bproc.stdout.close()
                    except OSError:
                        pass
                if bproc.stderr is not None and not bt_err.is_alive():
                    try:
                        bproc.stderr.close()
                    except OSError:
                        pass

                if before_timed_out:
                    raise NotStarted("before command timed out")
                if bproc.returncode != 0:
                    detail = _proc_detail(err_bytes, out_bytes)
                    base_msg = f"before command exited with status {bproc.returncode}"
                    suffix = f": {detail}" if detail else ""
                    raise NotStarted(
                        f"{base_msg}{suffix}",
                        journal_reason=base_msg,
                    )

            probe_dir = os.path.join(store.tree_dir, ".git")
            if not os.path.isdir(probe_dir):
                probe_dir = store.tree_dir
            since_ns = _fs_now_ns(probe_dir)
        except (NotStarted, _LayoutError, ValueError, OSError) as exc:
            jr = exc.journal_reason if isinstance(exc, NotStarted) else ""
            _refuse(str(exc) or "failed before start", journal_reason=jr)
            return

        try:
            channel.send_json({"type": "prepared"})
        except OSError:
            return

        launch_msg = msg_queue.get()
        if launch_msg is None:
            return
        if not isinstance(launch_msg, dict) or launch_msg.get("type") != "launch":
            _refuse("expected launch message")
            return

        try:
            child = subprocess.Popen(
                remote_argv,
                cwd=remote_cwd,
                env=build_env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )
        except OSError as exc:
            _refuse(f"{remote_argv[0]}: {exc.strerror or exc}")
            return

        try:
            channel.send_json({"type": "started"})
        except OSError:
            return

        stream_lock = threading.Lock()
        stream_open = [True]
        child_exited = threading.Event()
        post_exit_byte_cap = 4 * 1024 * 1024

        def _pump(stream: Any, kind: bytes) -> None:
            fd = stream.fileno()
            read_budget = 2.0
            post_exit_bytes = 0
            try:
                while True:
                    exited = child_exited.is_set()
                    if exited:
                        remaining_deadline = deadline - time.monotonic()
                        if (
                            read_budget <= 0
                            or post_exit_bytes >= post_exit_byte_cap
                            or remaining_deadline <= 0
                        ):
                            break
                        wait_sec = min(read_budget, remaining_deadline, 0.05)
                    else:
                        wait_sec = 0.05

                    t0 = time.monotonic()
                    try:
                        readable, _, _ = select.select([fd], [], [], wait_sec)
                    except (OSError, ValueError):
                        break
                    if not readable:
                        if exited:
                            read_budget -= max(0.0, time.monotonic() - t0)
                        continue

                    chunk = os.read(fd, 65536)
                    if exited:
                        read_budget -= max(0.0, time.monotonic() - t0)
                    if not chunk:
                        break
                    with stream_lock:
                        if not stream_open[0]:
                            break
                        channel.send(kind, chunk)
                    if exited:
                        post_exit_bytes += len(chunk)
                        if post_exit_bytes >= post_exit_byte_cap:
                            break
            except OSError:
                pass

        t_out = threading.Thread(target=_pump, args=(child.stdout, b"O"), daemon=True)
        t_err = threading.Thread(target=_pump, args=(child.stderr, b"E"), daemon=True)
        t_out.start()
        t_err.start()

        timed_out = False
        rc = 0
        try:
            rc = child.wait(timeout=max(0.01, deadline - time.monotonic()))
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                child.terminate()
            except OSError:
                pass
            try:
                child.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                try:
                    child.kill()
                except OSError:
                    pass
                try:
                    child.wait(timeout=2.0)
                except subprocess.TimeoutExpired:
                    pass

        child_exited.set()
        for thread in (t_out, t_err):
            thread.join(timeout=max(0.0, deadline - time.monotonic()))
        with stream_lock:
            stream_open[0] = False

        try:
            if timed_out:
                channel.send_json(
                    {"type": "timeout", "reason": f"exceeded max_minutes ({max_minutes:g})"}
                )
                channel.send_json({"type": "end"})
            else:
                code = 128 + (-rc) if rc < 0 else rc
                channel.send_json({"type": "exit", "code": code})
                report_dirs = (
                    changed(store.tree_dir, reports_patterns, since_ns)
                    if reports_patterns
                    else []
                )
                channel.send_json({"type": "reports", "dirs": report_dirs})
                if report_dirs:
                    try:
                        _stream_reports(channel, store.tree_dir, report_dirs)
                    except _ReportStreamError as exc:
                        channel.send_json({"type": "reports_error", "reason": str(exc)})
                channel.send_json({"type": "end"})
        except OSError:
            return

        try:
            msg_queue.get(timeout=5.0)
        except queue.Empty:
            pass
        _stop_watching()

        if laid_out and store is not None:
            try:
                remember(store, source, time.time())
            except OSError:
                pass
        if bares and store is not None:
            gc_timeout = max(
                1.0,
                min(max(1.0, deadline - time.monotonic()), max(5.0, silence_val * 2.0)),
            )
            _gc_auto_bares(set(bares.values()), store.root, env=setup_env, timeout=gc_timeout)
    finally:
        _stop_watching()
        watchdog_thread.join(timeout=0.2)
        if child is not None:
            if child.stdout is not None and (t_out is None or not t_out.is_alive()):
                try:
                    child.stdout.close()
                except OSError:
                    pass
            if child.stderr is not None and (t_err is None or not t_err.is_alive()):
                try:
                    child.stderr.close()
                except OSError:
                    pass
        for lock in reversed(locks):
            try:
                lock.release()
            except OSError:
                pass
        try:
            sys.stdout.buffer.flush()
        except OSError:
            pass
        reader_thread.join(timeout=0.05)
        exc_type, exc_val, exc_tb = sys.exc_info()
        unhandled = exc_type is not None and not issubclass(exc_type, SystemExit)
        if (
            reader_thread.is_alive()
            or watchdog_thread.is_alive()
            or (t_out is not None and t_out.is_alive())
            or (t_err is not None and t_err.is_alive())
        ):
            if unhandled:
                if sys.stderr is not None:
                    try:
                        traceback.print_exception(exc_type, exc_val, exc_tb, file=sys.stderr)
                        sys.stderr.flush()
                    except OSError:
                        pass
                os._exit(1)
            os._exit(0)


def main() -> None:
    mode = sys.argv[2] if len(sys.argv) > 2 else ""
    if mode == "probe":
        channel = Channel(sys.stdin.buffer, sys.stdout.buffer)
        frame = channel.receive()
        if frame is None:
            return
        kind, payload = frame
        if kind != b"J":
            raise ValueError(f"expected JSON frame, got {kind!r}")
        request = json.loads(payload.decode("utf-8"))
        if not isinstance(request, dict):
            raise ValueError("probe request must be a JSON object")
        channel.send_json(probe(request))
        return
    if mode == "run":
        _run_mode()
        return
    raise ValueError(f"unknown helper mode: {mode!r}")


if __name__ == "__main__":
    main()
