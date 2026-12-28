from __future__ import annotations

import errno
import fcntl
import json
import math
import os
import re
import struct
import subprocess
import sys
import threading
import time
from typing import Any, BinaryIO, Dict, Optional, Tuple


class FileLock:
    def __init__(self, path: str) -> None:
        self.path: str = os.fspath(path)
        self._fd: Optional[int] = None
        self._shared: bool = False

    def acquire(self, *, shared: bool = False, wait: float = 1.0) -> bool:
        if self._fd is not None:
            raise RuntimeError(f"lock already held: {self.path}")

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
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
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


def _disk_free_gib(root: str) -> float:
    try:
        st = os.statvfs(_nearest_existing(root))
        return (st.f_bavail * st.f_frsize) / float(1024 ** 3)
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
    return state in ("running", "degraded")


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
        raise NotImplementedError("run mode not implemented yet")
    raise ValueError(f"unknown helper mode: {mode!r}")


if __name__ == "__main__":
    main()
