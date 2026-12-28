from __future__ import annotations

import errno
import fcntl
import os
import time
from typing import Optional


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
