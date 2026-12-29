from __future__ import annotations

import json
import os
import stat
from datetime import datetime, timezone
from pathlib import Path
from typing import Mapping

from remote_run import config
from remote_run.helper import FileLock

MAX_BYTES = 1024 * 1024  # 1 MiB
_JOURNAL_NAME = "remote-run.jsonl"
_BACKUP_NAME = "remote-run.jsonl.1"
_LOCK_NAME = "remote-run.jsonl.lock"


def _journal_paths() -> tuple[Path, Path, Path, Path]:
    state = config.state_dir()
    return (
        state,
        state / _JOURNAL_NAME,
        state / _BACKUP_NAME,
        state / _LOCK_NAME,
    )


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("short write to journal")
        written += count


def _read_records(path: Path) -> list[dict]:
    try:
        raw = path.read_bytes()
    except OSError:
        return []
    records: list[dict] = []
    for raw_line in raw.splitlines():
        if not raw_line.strip():
            continue
        try:
            text = raw_line.decode("utf-8", errors="strict")
            obj = json.loads(text)
        except (UnicodeDecodeError, ValueError):
            continue
        if isinstance(obj, dict):
            records.append(obj)
    return records


def append(record: Mapping[str, object]) -> None:
    payload = dict(record)
    if "time" not in payload:
        payload["time"] = (
            datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        )
    line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8", errors="replace")

    state, path, backup, lock_path = _journal_paths()
    os.makedirs(state, mode=0o700, exist_ok=True)

    lock = FileLock(str(lock_path))
    locked = False
    try:
        try:
            locked = lock.acquire(wait=5.0)
        except OSError:
            locked = False

        if locked:
            try:
                st = os.lstat(path)
            except FileNotFoundError:
                st = None
            if (
                st is not None
                and stat.S_ISREG(st.st_mode)
                and st.st_size > 0
                and (st.st_size >= MAX_BYTES or st.st_size + len(line) > MAX_BYTES)
            ):
                try:
                    os.chmod(path, 0o600)
                except OSError:
                    pass
                os.replace(path, backup)

        flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND | os.O_CLOEXEC
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            try:
                os.fchmod(fd, 0o600)
            except OSError:
                pass
            _write_all(fd, line)
        finally:
            os.close(fd)
    finally:
        if locked:
            lock.release()


def last(count: int) -> list[dict]:
    if count <= 0:
        return []
    _state, path, backup, _lock_path = _journal_paths()
    current = _read_records(path)
    if len(current) >= count:
        return current[-count:]
    older = _read_records(backup)
    combined = older + current
    return combined[-count:]
