from __future__ import annotations

import json
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable, Sequence

from remote_run.config import Machine
from remote_run.helper import Channel

SSH: tuple[str, ...] = (
    "ssh",
    "-T",
    "-o",
    "BatchMode=yes",
    "-o",
    "ConnectTimeout=5",
    "-o",
    "ControlMaster=no",
    "-o",
    "ControlPath=none",
    "-o",
    "ClearAllForwardings=yes",
    "-o",
    "ForwardAgent=no",
    "-o",
    "RemoteCommand=none",
    "-o",
    "ServerAliveInterval=15",
    "-o",
    "ServerAliveCountMax=4",
    "-o",
    "Compression=yes",
)

_BOOTSTRAP = (
    'import sys;n=int(sys.argv[1]);'
    'exec(compile(sys.stdin.buffer.read(n),"remote-run-helper","exec"))'
)

_MIN_GIT_VERSION = (2, 41)


def open_helper(
    machine: Machine,
    mode: str,
    *,
    service: Sequence[str] = (),
    on_spawn: Callable[[subprocess.Popen[bytes]], None] | None = None,
) -> subprocess.Popen[bytes]:
    helper_bytes = Path(__file__).with_name("helper.py").read_bytes()
    remote_cmd = shlex.join(
        [*service, "python3", "-I", "-c", _BOOTSTRAP, str(len(helper_bytes)), mode]
    )
    proc = subprocess.Popen(
        [*SSH, "--", machine.ssh, remote_cmd],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    if on_spawn is not None:
        on_spawn(proc)
    assert proc.stdin is not None
    try:
        proc.stdin.write(helper_bytes)
        proc.stdin.flush()
    except (BrokenPipeError, OSError):
        pass
    return proc


@dataclass(frozen=True)
class Probe:
    machine: Machine
    error: str | None = None
    load: float = 0.0
    cpus: int = 1
    memory_gib: float = 0.0
    disk_gib: float = 0.0
    reclaimable_gib: float = 0.0
    discharging: bool = False
    slots_free: int = 0
    tree_busy: bool = False
    java_ok: bool = True
    service_ok: bool = True
    git: str = ""


class _SlotProc:
    def __init__(self, proc: subprocess.Popen[bytes]) -> None:
        self.proc = proc
        self._lock = threading.Lock()

    def poll(self) -> int | None:
        with self._lock:
            return self.proc.poll()

    def terminate_if_alive(self) -> bool:
        with self._lock:
            if self.proc.poll() is not None:
                return False
            try:
                self.proc.terminate()
            except OSError:
                return False
            return True

    def kill_if_alive(self) -> bool:
        with self._lock:
            if self.proc.poll() is not None:
                return False
            try:
                self.proc.kill()
            except OSError:
                return False
            return True

    def wait_until(self, deadline: float) -> int | None:
        while True:
            rc = self.poll()
            if rc is not None:
                return rc
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return None
            time.sleep(min(0.01, remaining))

    def terminate(self) -> None:
        _terminate_many((self,))


def _wait_all(slots: Sequence[_SlotProc], timeout: float) -> list[_SlotProc]:
    pending = list(slots)
    deadline = time.monotonic() + max(0.0, timeout)
    while pending:
        pending = [slot for slot in pending if slot.poll() is None]
        if not pending:
            return []
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return pending
        time.sleep(min(0.01, remaining))
    return []


def _terminate_many(slots: Sequence[_SlotProc]) -> None:
    alive = [slot for slot in slots if slot.terminate_if_alive()]
    if not alive:
        return
    survivors = _wait_all(alive, 0.2)
    if not survivors:
        return
    killed = [slot for slot in survivors if slot.kill_if_alive()]
    if killed:
        _wait_all(killed, 1.0)


def _close_streams(proc: subprocess.Popen[bytes]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except OSError:
                pass


def _collapse_stderr(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    return "; ".join(line.strip() for line in text.splitlines() if line.strip())


def probe_all(
    machines: Sequence[Machine],
    *,
    repo: str = "",
    tree: str = "",
    java_home: str | None = None,
    timeout: float,
) -> list[Probe]:
    if not machines:
        return []

    timeout_msg = f"no answer in {timeout:g} s"
    deadline = time.monotonic() + max(0.0, timeout)
    count = len(machines)
    results: list[Probe | None] = [None] * count
    slots: list[_SlotProc | None] = [None] * count
    timed_out: list[bool] = [False] * count
    state_lock = threading.Lock()

    def _probe_one(idx: int, machine: Machine) -> None:
        slot: _SlotProc | None = None
        def _register(proc: subprocess.Popen[bytes]) -> None:
            nonlocal slot
            new_slot = _SlotProc(proc)
            slot = new_slot
            with state_lock:
                if timed_out[idx]:
                    new_slot.kill_if_alive()
                else:
                    slots[idx] = new_slot

        try:
            try:
                proc = open_helper(machine, "probe", on_spawn=_register)
            except OSError as exc:
                results[idx] = Probe(machine=machine, error=str(exc))
                return

            with state_lock:
                if timed_out[idx]:
                    results[idx] = Probe(machine=machine, error=timeout_msg)
                    return

            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            channel = Channel(proc.stdout, proc.stdin)
            request = {
                "root": machine.root,
                "slots": machine.slots,
                "repo": repo,
                "tree": tree,
                "java_home": java_home,
                "env": dict(machine.env),
            }
            try:
                channel.send_json(request)
            except BrokenPipeError:
                pass

            try:
                frame = channel.receive()
            except OSError:
                frame = None
            try:
                proc.stdin.close()
            except OSError:
                pass

            if frame is not None:
                kind, payload = frame
                if kind != b"J":
                    results[idx] = Probe(
                        machine=machine, error=f"unexpected helper frame {kind!r}"
                    )
                else:
                    try:
                        data = json.loads(payload.decode("utf-8"))
                        if not isinstance(data, dict):
                            raise TypeError("probe reply is not an object")
                        results[idx] = Probe(
                            machine=machine,
                            error=None,
                            load=float(data.get("load", 0.0)),
                            cpus=max(1, int(data.get("cpus", 1))),
                            memory_gib=float(data.get("memory_gib", 0.0)),
                            disk_gib=float(data.get("disk_gib", 0.0)),
                            reclaimable_gib=float(data.get("reclaimable_gib", 0.0)),
                            discharging=bool(data.get("discharging", False)),
                            slots_free=int(data.get("slots_free", 0)),
                            tree_busy=bool(data.get("tree_busy", False)),
                            java_ok=bool(data.get("java_ok", True)),
                            service_ok=bool(data.get("service_ok", True)),
                            git=str(data.get("git", "")),
                        )
                    except (ValueError, TypeError, KeyError) as exc:
                        results[idx] = Probe(
                            machine=machine, error=f"invalid probe response: {exc}"
                        )
                grace = min(1.0, max(0.2, deadline - time.monotonic()))
                if slot.wait_until(time.monotonic() + grace) is None:
                    slot.terminate()
                return

            with state_lock:
                if timed_out[idx]:
                    results[idx] = Probe(machine=machine, error=timeout_msg)
                    return

            rc = slot.wait_until(deadline)
            if rc is None:
                slot.terminate()
                results[idx] = Probe(machine=machine, error=timeout_msg)
                return

            with state_lock:
                if timed_out[idx]:
                    results[idx] = Probe(machine=machine, error=timeout_msg)
                    return

            try:
                err_bytes = proc.stderr.read()
            except OSError:
                err_bytes = b""
            err_text = _collapse_stderr(err_bytes)
            if err_text:
                results[idx] = Probe(machine=machine, error=err_text)
            elif rc != 0:
                results[idx] = Probe(
                    machine=machine, error=f"ssh exited with status {rc}"
                )
            else:
                results[idx] = Probe(
                    machine=machine, error="helper closed connection without answering"
                )
        finally:
            if slot is not None:
                slot.terminate()
                _close_streams(slot.proc)

    threads = [
        threading.Thread(target=_probe_one, args=(idx, machine), daemon=True)
        for idx, machine in enumerate(machines)
    ]
    try:
        for thread in threads:
            thread.start()

        for thread in threads:
            remaining = max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
    finally:
        to_kill: list[_SlotProc] = []
        with state_lock:
            for idx, thread in enumerate(threads):
                if thread.is_alive():
                    timed_out[idx] = True
                    slot = slots[idx]
                    if slot is not None:
                        to_kill.append(slot)
                elif thread.ident is None:
                    timed_out[idx] = True

        _terminate_many(to_kill)

        for thread in threads:
            if thread.ident is not None:
                thread.join(timeout=2.0)

    final: list[Probe] = []
    for idx, machine in enumerate(machines):
        res = results[idx]
        if res is None:
            final.append(Probe(machine=machine, error=timeout_msg))
        else:
            final.append(res)
    return final


def _parse_git_version(version: str) -> tuple[int, int] | None:
    match = re.search(r"(\d+)\.(\d+)", version)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)))


def unfit_reason(probe: Probe) -> str | None:
    if probe.error:
        return probe.error
    if not probe.service_ok:
        return "systemd user manager is not running"
    git_ver = _parse_git_version(probe.git)
    if git_ver is None:
        return "git 2.41+ is required (git version unknown)"
    if git_ver < _MIN_GIT_VERSION:
        return f"git {probe.git} is older than 2.41"
    if probe.discharging:
        return "running on battery"
    if probe.tree_busy:
        return "worktree is already busy"
    if probe.slots_free <= 0:
        return "no free slot"
    if not probe.java_ok:
        return "JAVA_HOME is missing on the machine"
    cpus = max(probe.cpus, 1)
    if probe.load / cpus >= probe.machine.max_load:
        return f"load {probe.load:.1f} of {cpus} (limit {probe.machine.max_load:g})"
    if probe.memory_gib < probe.machine.min_free_memory_gib:
        return (
            f"free memory {probe.memory_gib:.1f} GiB"
            f" < {probe.machine.min_free_memory_gib:g} GiB"
        )
    available_disk = probe.disk_gib + probe.reclaimable_gib
    if available_disk < probe.machine.min_free_disk_gib:
        return (
            f"free disk {available_disk:.1f} GiB"
            f" < {probe.machine.min_free_disk_gib:g} GiB"
        )
    return None
