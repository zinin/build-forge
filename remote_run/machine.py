from __future__ import annotations

import json
import re
import shlex
import subprocess
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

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
    assert proc.stdin is not None
    try:
        proc.stdin.write(helper_bytes)
        proc.stdin.flush()
    except BrokenPipeError:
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


def _terminate_many(procs: Sequence[subprocess.Popen[bytes]]) -> None:
    alive = [proc for proc in procs if proc.poll() is None]
    if not alive:
        return
    for proc in alive:
        try:
            proc.terminate()
        except OSError:
            pass
    grace = time.monotonic() + 0.2
    for proc in alive:
        if proc.poll() is None:
            remaining = max(0.0, grace - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                pass
    for proc in alive:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
    for proc in alive:
        if proc.poll() is None:
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass


def _terminate_proc(proc: subprocess.Popen[bytes]) -> None:
    _terminate_many((proc,))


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
    procs: list[subprocess.Popen[bytes] | None] = [None] * count
    timed_out: list[bool] = [False] * count
    state_lock = threading.Lock()

    def _probe_one(idx: int, machine: Machine) -> None:
        proc: subprocess.Popen[bytes] | None = None
        try:
            try:
                proc = open_helper(machine, "probe")
            except OSError as exc:
                results[idx] = Probe(machine=machine, error=str(exc))
                return

            with state_lock:
                if timed_out[idx]:
                    _terminate_proc(proc)
                    results[idx] = Probe(machine=machine, error=timeout_msg)
                    return
                procs[idx] = proc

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
                try:
                    proc.wait(timeout=min(1.0, max(0.2, deadline - time.monotonic())))
                except subprocess.TimeoutExpired:
                    _terminate_proc(proc)
                return

            with state_lock:
                if timed_out[idx]:
                    results[idx] = Probe(machine=machine, error=timeout_msg)
                    return

            remaining = max(0.0, deadline - time.monotonic())
            try:
                proc.wait(timeout=remaining)
            except subprocess.TimeoutExpired:
                _terminate_proc(proc)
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
            elif proc.returncode not in (0, None):
                results[idx] = Probe(
                    machine=machine, error=f"ssh exited with status {proc.returncode}"
                )
            else:
                results[idx] = Probe(
                    machine=machine, error="helper closed connection without answering"
                )
        finally:
            if proc is not None:
                _terminate_proc(proc)
                _close_streams(proc)

    threads = [
        threading.Thread(target=_probe_one, args=(idx, machine), daemon=True)
        for idx, machine in enumerate(machines)
    ]
    for thread in threads:
        thread.start()

    for thread in threads:
        remaining = max(0.0, deadline - time.monotonic())
        thread.join(timeout=remaining)

    to_kill: list[subprocess.Popen[bytes]] = []
    with state_lock:
        for idx, thread in enumerate(threads):
            if thread.is_alive():
                timed_out[idx] = True
                proc = procs[idx]
                if proc is not None:
                    to_kill.append(proc)

    _terminate_many(to_kill)

    for thread in threads:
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
    if probe.slots_free <= 0:
        return "no free slot"
    if probe.tree_busy:
        return "worktree is already busy"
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
