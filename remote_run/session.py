from __future__ import annotations

import io
import json
import os
import signal
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from remote_run import config, helper, machine as machine_mod, reports, snapshot, worktree
from remote_run.commands import Command
from remote_run.config import Machine, Repo
from remote_run.helper import Channel, FileLock
from remote_run.here import CANCEL_SIGNALS
from remote_run.snapshot import Snapshot
from remote_run.timing import Timing
from remote_run.worktree import GitError, Worktree

_EXACT_FORWARDED = frozenset(
    {
        "JAVA_HOME",
        "LANG",
        "LC_ALL",
        "TZ",
        "GRADLE_OPTS",
        "JAVA_TOOL_OPTIONS",
        "RUSTFLAGS",
        "RUSTUP_TOOLCHAIN",
    }
)
_FORWARDED_PREFIXES = (
    "ORG_GRADLE_PROJECT_",
    "CARGO_",
    "RUST_",
    "RUSTC",
    "RUSTDOC",
)
_EXCLUDED_CACHE_VARS = frozenset(
    {
        "CARGO_HOME",
        "CARGO_TARGET_DIR",
        "CARGO_BUILD_TARGET_DIR",
        "CARGO_INSTALL_ROOT",
        "RUSTUP_HOME",
    }
)
_SECRET_WORDS = (
    "TOKEN",
    "PASSWORD",
    "PASSWD",
    "PASSPHRASE",
    "SECRET",
    "CREDENTIAL",
    "PRIVATE",
    "APIKEY",
    "ACCESSKEY",
)


@dataclass(frozen=True)
class Job:
    worktree: Worktree
    repo: Repo
    command: Command
    cwd: Path
    snapshot: Snapshot
    store: Path
    fresh: bool


@dataclass(frozen=True)
class Outcome:
    state: str
    code: int = 75
    reason: str = ""
    journal_reason: str = ""
    transfer_sec: float = 0.0
    run_sec: float = 0.0


class Cancelled(Exception):
    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"cancelled by signal {signum}")


def _is_allowed_env(name: str) -> bool:
    if name in _EXACT_FORWARDED:
        return True
    return any(name.startswith(prefix) for prefix in _FORWARDED_PREFIXES)


def _is_secret_env(name: str) -> bool:
    normalized = name.upper().replace("_", "").replace("-", "")
    if any(word in normalized for word in _SECRET_WORDS):
        return True
    return "SIGNING" in normalized and "KEY" in normalized


def forwarded(
    environ: Mapping[str, str],
    pass_env: Sequence[str],
    tool: str | None = None,
) -> tuple[dict[str, str], list[str]]:
    explicit = frozenset(pass_env)
    values: dict[str, str] = {}
    held_back: list[str] = []
    for name in sorted(environ):
        value = environ[name]
        if name in explicit:
            values[name] = value
            continue
        if name in _EXCLUDED_CACHE_VARS:
            continue
        if tool == "cargo" and name == "JAVA_HOME":
            continue
        if not _is_allowed_env(name):
            continue
        if _is_secret_env(name):
            held_back.append(name)
            continue
        values[name] = value
    return values, held_back


class _PathRewriter:
    def __init__(self, needle: bytes, replacement: bytes) -> None:
        self._needle = needle
        self._replacement = replacement
        self._tail = b""

    def feed(self, chunk: bytes) -> bytes:
        if not chunk:
            return b""
        if not self._needle or self._needle == self._replacement:
            return chunk
        data = self._tail + chunk
        self._tail = b""
        needle = self._needle
        nlen = len(needle)
        out: list[bytes] = []
        pos = 0
        while True:
            idx = data.find(needle, pos)
            if idx == -1:
                break
            out.append(data[pos:idx])
            out.append(self._replacement)
            pos = idx + nlen
        rest = data[pos:]
        max_k = min(len(rest), nlen - 1)
        keep = 0
        for k in range(max_k, 0, -1):
            if rest.endswith(needle[:k]):
                keep = k
                break
        if keep:
            out.append(rest[:-keep])
            self._tail = rest[-keep:]
        else:
            out.append(rest)
        return b"".join(out)

    def flush(self) -> bytes:
        tail = self._tail
        self._tail = b""
        return tail


class _TarFrameStream(io.RawIOBase):
    def __init__(self, recv: Callable[[], tuple[bytes, bytes] | None]) -> None:
        self._recv = recv
        self._buf = bytearray()
        self._ended = False
        self._error: str | None = None

    @property
    def ended(self) -> bool:
        return self._ended

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        if not self._buf:
            if self._ended:
                return 0
            if self._error is not None:
                raise OSError(self._error)
            while True:
                frame = self._recv()
                if frame is None:
                    self._error = "connection lost"
                    raise OSError(self._error)
                kind, payload = frame
                if kind == b"T":
                    if payload:
                        self._buf.extend(payload)
                        break
                    continue
                if kind == b"J":
                    try:
                        msg = json.loads(payload.decode("utf-8"))
                    except (ValueError, UnicodeDecodeError):
                        self._error = "invalid helper message during reports"
                        raise OSError(self._error)
                    if isinstance(msg, dict) and msg.get("type") == "end":
                        self._ended = True
                        return 0
                    if isinstance(msg, dict) and msg.get("type") == "reports_error":
                        self._error = str(msg.get("reason") or "remote report read failed")
                        raise OSError(self._error)
                    self._error = f"unexpected helper message: {msg.get('type')!r}" if isinstance(msg, dict) else "unexpected helper message"
                    raise OSError(self._error)
                continue
        n = min(len(b), len(self._buf))
        b[:n] = self._buf[:n]
        del self._buf[:n]
        return n


def _write_bytes(stream: Any, data: bytes) -> None:
    if not data or stream is None:
        return
    buf = getattr(stream, "buffer", stream)
    try:
        fd = buf.fileno()
    except (AttributeError, OSError, io.UnsupportedOperation):
        buf.write(data)
        buf.flush()
        return
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise BrokenPipeError("short write")
        written += count


def _collapse_stderr(raw: bytes) -> str:
    text = raw.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    return "; ".join(line.strip() for line in text.splitlines() if line.strip())


def _terminate_proc(proc: subprocess.Popen[bytes], *, grace: float = 0.3) -> None:
    if proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        try:
            proc.wait(timeout=max(0.0, grace))
        except subprocess.TimeoutExpired:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass


def _close_streams(proc: subprocess.Popen[bytes]) -> None:
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except (OSError, ValueError):
                pass


def _service_prefix(machine: Machine, unit: str) -> tuple[str, ...]:
    runtime_max = max(1, int(round(machine.max_minutes * 60)) + 15)
    return (
        "systemd-run",
        "--user",
        "--pipe",
        "--wait",
        "--collect",
        "--quiet",
        f"--unit={unit}",
        "-p",
        "TimeoutStopSec=10",
        "-p",
        "Nice=10",
        "-p",
        "CPUWeight=30",
        "-p",
        f"RuntimeMaxSec={runtime_max}",
        "--",
    )


def _format_env_summary(passed: Mapping[str, str], held_back: Sequence[str]) -> str | None:
    parts: list[str] = []
    if passed:
        parts.append(f"passing {', '.join(sorted(passed))}")
    if held_back:
        parts.append(f"held back: {', '.join(sorted(held_back))}")
    return "; ".join(parts) if parts else None


def run_on(
    machine: Machine,
    job: Job,
    timing: Timing,
    say: Callable[[str], None],
) -> Outcome:
    repo_slug, tree_slug = worktree.names(job.worktree)
    try:
        rel_cwd = job.cwd.resolve().relative_to(job.worktree.root.resolve()).as_posix()
    except (OSError, ValueError):
        return Outcome(
            state="not started",
            reason=f"working directory {job.cwd} is outside worktree {job.worktree.root}",
        )
    cwd_rel = "" if rel_cwd == "." else rel_cwd

    try:
        local_tc = helper.toolchain(
            job.command.tool,
            job.command.argv,
            str(job.cwd),
            os.environ,
        )
    except helper.NotStarted:
        local_tc = None

    fwd_env, held_back = forwarded(os.environ, job.repo.pass_env, tool=job.command.tool)

    unit = f"build-forge-{tree_slug}-{os.urandom(4).hex()}"
    service = _service_prefix(machine, unit)

    cancelled: list[int | None] = [None]
    cleaning_up = False
    previous_handlers: dict[int, Any] = {}
    is_main = threading.current_thread() is threading.main_thread()

    def _handle_signal(signum: int, _frame: Any) -> None:
        already = cancelled[0] is not None
        cancelled[0] = signum
        if not already and not cleaning_up:
            raise Cancelled(signum)

    proc: subprocess.Popen[bytes] | None = None
    proc_lock = threading.Lock()
    ready_done = threading.Event()
    ready_timed_out = [False]
    ready_thread: threading.Thread | None = None
    ready_timeout = (
        max(0.0, timing.probe) + max(0.0, timing.stop_wait) + max(0.0, timing.silence)
    )
    ready_timeout_msg = f"helper did not become ready in {ready_timeout:g} s"
    stderr_buf = bytearray()
    stderr_thread: threading.Thread | None = None

    hb_cond = threading.Condition()
    hb_state: dict[str, Any] = {
        "stop": False,
        "started_at": None,
    }
    hb_thread: threading.Thread | None = None
    clean_exit = False

    def _is_ready_timed_out() -> bool:
        with proc_lock:
            return ready_timed_out[0]

    def _stop_ready_watchdog() -> None:
        with proc_lock:
            ready_done.set()
        if ready_thread is not None:
            ready_thread.join(timeout=1.0)

    def _stop_heartbeat() -> None:
        with hb_cond:
            hb_state["stop"] = True
            hb_cond.notify_all()

    def _stop_and_terminate(grace: float = 0.3) -> None:
        _stop_heartbeat()
        if hb_thread is not None:
            hb_thread.join(timeout=0.1)
        if proc is not None:
            _terminate_proc(proc, grace=grace)
        if hb_thread is not None:
            hb_thread.join(timeout=1.0)

    def _drain_stderr(stream: Any) -> None:
        try:
            while True:
                chunk = stream.read(4096)
                if not chunk:
                    break
                if len(stderr_buf) < 16384:
                    stderr_buf.extend(chunk[: 16384 - len(stderr_buf)])
        except (OSError, ValueError):
            pass

    def _stderr_detail(default: str) -> str:
        if stderr_thread is not None:
            stderr_thread.join(timeout=0.5)
        detail = _collapse_stderr(bytes(stderr_buf))
        if detail:
            return detail
        if proc is not None and proc.poll() not in (None, 0):
            return f"ssh exited with status {proc.returncode}"
        return default

    try:
        if is_main:
            for sig in CANCEL_SIGNALS:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle_signal)

        if cancelled[0] is not None:
            raise Cancelled(cancelled[0])

        def _on_spawn(spawned: subprocess.Popen[bytes]) -> None:
            nonlocal proc
            should_kill = False
            with proc_lock:
                proc = spawned
                should_kill = ready_timed_out[0]
            if should_kill:
                _terminate_proc(spawned, grace=0.2)

        def _ready_watchdog() -> None:
            if ready_done.wait(timeout=ready_timeout):
                return
            with proc_lock:
                if ready_done.is_set():
                    return
                ready_timed_out[0] = True
                target_proc = proc
            if target_proc is not None:
                _terminate_proc(target_proc, grace=0.2)

        ready_thread = threading.Thread(target=_ready_watchdog, daemon=True)
        ready_thread.start()

        try:
            spawned_proc = machine_mod.open_helper(
                machine, "run", service=service, on_spawn=_on_spawn
            )
            with proc_lock:
                proc = spawned_proc
        except OSError as exc:
            _stop_ready_watchdog()
            if _is_ready_timed_out():
                _stop_and_terminate()
                return Outcome(state="not started", reason=ready_timeout_msg)
            return Outcome(state="not started", reason=str(exc))

        if _is_ready_timed_out():
            _stop_ready_watchdog()
            _stop_and_terminate()
            return Outcome(state="not started", reason=ready_timeout_msg)

        assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
        stderr_thread = threading.Thread(target=_drain_stderr, args=(proc.stderr,), daemon=True)
        stderr_thread.start()

        channel = Channel(proc.stdout, proc.stdin)

        def _recv() -> tuple[bytes, bytes] | None:
            try:
                return channel.receive()
            except OSError:
                return None

        run_msg = {
            "type": "run",
            "root": machine.root,
            "repo": repo_slug,
            "tree": tree_slug,
            "slots": machine.slots,
            "unit": unit,
            "stop_wait": timing.stop_wait,
            "min_free_bytes": int(round(machine.min_free_disk_gib * (1024**3))),
            "fresh": job.fresh,
            "silence": timing.silence,
            "max_minutes": machine.max_minutes,
            "part_paths": [part.path for part in job.snapshot.parts],
            "machine_env": dict(machine.env),
        }
        try:
            channel.send_json(run_msg)
        except (BrokenPipeError, OSError):
            _stop_ready_watchdog()
            _stop_and_terminate()
            if _is_ready_timed_out():
                return Outcome(state="not started", reason=ready_timeout_msg)
            return Outcome(state="not started", reason=_stderr_detail("helper closed connection"))

        def _heartbeat_loop() -> None:
            prep_start = time.monotonic()
            next_hb = (
                prep_start + timing.heartbeat if timing.heartbeat > 0 else float("inf")
            )
            next_notice = (
                prep_start + timing.notice if timing.notice > 0 else float("inf")
            )
            running_armed = False
            while True:
                now = time.monotonic()
                with hb_cond:
                    if hb_state["stop"]:
                        return
                    started_at = hb_state["started_at"]
                    if started_at is not None and not running_armed:
                        running_armed = True
                        if timing.notice > 0:
                            next_notice = started_at + timing.notice
                    wake_at = min(next_hb, next_notice)
                    if wake_at == float("inf"):
                        hb_cond.wait()
                        continue
                    wait_sec = wake_at - now
                    if wait_sec > 0:
                        hb_cond.wait(timeout=wait_sec)
                        continue
                now = time.monotonic()
                if now >= next_hb:
                    try:
                        channel.send(b"H")
                    except (BrokenPipeError, OSError, ValueError):
                        next_hb = float("inf")
                    else:
                        while next_hb <= now:
                            next_hb += timing.heartbeat
                if now >= next_notice:
                    with hb_cond:
                        if hb_state["stop"]:
                            return
                        started_at = hb_state["started_at"]
                        if started_at is not None and not running_armed:
                            running_armed = True
                            if timing.notice > 0:
                                next_notice = started_at + timing.notice
                            continue
                    if started_at is None:
                        minutes = round((now - prep_start) / 60)
                        say(f'still preparing on "{machine.name}" ({minutes} min)')
                    else:
                        minutes = round((now - started_at) / 60)
                        say(f'still running on "{machine.name}" ({minutes} min)')
                    while next_notice <= now:
                        next_notice += timing.notice

        hb_thread = threading.Thread(target=_heartbeat_loop, daemon=True)
        hb_thread.start()

        def _finish_refused(
            reason: str,
            *,
            journal_reason: str = "",
            t_sec: float = 0.0,
        ) -> Outcome:
            nonlocal clean_exit
            _stop_heartbeat()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
            if proc.stdin is not None and (hb_thread is None or not hb_thread.is_alive()):
                try:
                    proc.stdin.close()
                except (OSError, ValueError):
                    pass
            try:
                proc.wait(timeout=1.0)
            except subprocess.TimeoutExpired:
                pass
            else:
                clean_exit = True
            return Outcome(
                state="not started",
                reason=reason or "refused",
                journal_reason=journal_reason,
                transfer_sec=t_sec,
            )

        # Wait for ready / refused
        ready_msg: dict[str, Any] | None = None
        while True:
            frame = _recv()
            if frame is None:
                _stop_ready_watchdog()
                _stop_and_terminate()
                if _is_ready_timed_out():
                    return Outcome(state="not started", reason=ready_timeout_msg)
                return Outcome(
                    state="not started",
                    reason=_stderr_detail("helper closed connection before ready"),
                )
            kind, payload = frame
            if kind != b"J":
                continue
            try:
                msg = json.loads(payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError) as exc:
                _stop_ready_watchdog()
                return Outcome(state="not started", reason=f"invalid helper message: {exc}")
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "refused":
                _stop_ready_watchdog()
                return _finish_refused(
                    str(msg.get("reason") or "refused"),
                    journal_reason=str(msg.get("journal_reason") or ""),
                )
            if mtype == "ready":
                _stop_ready_watchdog()
                if _is_ready_timed_out():
                    _stop_and_terminate()
                    return Outcome(state="not started", reason=ready_timeout_msg)
                ready_msg = msg
                break

        remote_tree_dir = str(ready_msg.get("tree_dir") or "")
        bares = ready_msg.get("bares")
        if not isinstance(bares, dict):
            return Outcome(state="not started", reason="helper did not return bare repository paths")

        # Push snapshot parts within timing.transfer budget
        transfer_start = time.monotonic()
        transfer_deadline = transfer_start + max(0.0, timing.transfer)
        for part in job.snapshot.parts:
            remaining = transfer_deadline - time.monotonic()
            if remaining <= 0:
                return Outcome(
                    state="not started",
                    reason=f"transfer exceeded {timing.transfer:g} s",
                    transfer_sec=time.monotonic() - transfer_start,
                )
            bare_path = bares.get(part.path)
            if not isinstance(bare_path, str) or not bare_path:
                return Outcome(
                    state="not started",
                    reason=f"missing bare repository path for part {part.path!r}",
                    transfer_sec=time.monotonic() - transfer_start,
                )
            url = f"{machine.ssh}:{bare_path}"
            try:
                snapshot.push(
                    part,
                    job.store,
                    url,
                    tree_slug,
                    ssh=machine_mod.SSH,
                    timeout=remaining,
                )
            except GitError as exc:
                return Outcome(
                    state="not started",
                    reason=f"push failed: {exc}",
                    transfer_sec=time.monotonic() - transfer_start,
                )
        transfer_sec = time.monotonic() - transfer_start

        summary = _format_env_summary(fwd_env, held_back)
        if summary is not None:
            say(summary)

        go_msg = {
            "type": "go",
            "parts": [
                {
                    "path": part.path,
                    "commit": part.commit,
                    "head": part.head,
                    "staged_added": list(part.staged_added),
                    "staged_removed": list(part.staged_removed),
                }
                for part in job.snapshot.parts
            ],
            "absent": list(job.snapshot.absent),
            "cwd_rel": cwd_rel,
            "tool": job.command.tool,
            "argv": list(job.command.argv),
            "program": job.command.program,
            "env": fwd_env,
            "machine_env": dict(machine.env),
            "keep": list(job.repo.keep),
            "before": list(job.repo.before),
            "reports": list(job.repo.reports),
            "local_toolchain": local_tc,
            "source": str(job.worktree.root),
        }
        try:
            channel.send_json(go_msg)
        except (BrokenPipeError, OSError):
            _stop_and_terminate()
            return Outcome(
                state="not started",
                reason=_stderr_detail("helper closed connection before go"),
                transfer_sec=transfer_sec,
            )

        try:
            sys.stdout.flush()
        except OSError:
            pass
        if sys.stderr is not None:
            try:
                sys.stderr.flush()
            except OSError:
                pass

        needle = remote_tree_dir.encode("utf-8", errors="surrogateescape")
        replacement = str(job.worktree.root).encode("utf-8", errors="surrogateescape")
        out_rewriter = _PathRewriter(needle, replacement)
        err_rewriter = _PathRewriter(needle, replacement)

        launch_sent = False
        started = False
        run_start = 0.0
        run_sec = 0.0
        exit_code: int | None = None
        timeout_reason: str | None = None
        reports_handled = False

        def _flush_rewriters() -> None:
            out_tail = out_rewriter.flush()
            if out_tail:
                try:
                    _write_bytes(sys.stdout, out_tail)
                except BrokenPipeError as exc:
                    raise Cancelled(signal.SIGPIPE) from exc
            err_tail = err_rewriter.flush()
            if err_tail:
                try:
                    _write_bytes(sys.stderr, err_tail)
                except OSError:
                    pass

        def _finish_on_end() -> Outcome:
            nonlocal clean_exit
            _flush_rewriters()
            _stop_heartbeat()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
            try:
                channel.send_json({"type": "done"})
            except (BrokenPipeError, OSError):
                pass
            try:
                proc.wait(timeout=max(5.0, timing.stop_wait, timing.silence * 2.0))
            except subprocess.TimeoutExpired:
                _terminate_proc(proc)
            clean_exit = True
            if exit_code is not None:
                if job.repo.reports and not reports_handled:
                    say("reports were not delivered: missing reports frame")
                say("built files here are the old ones")
                return Outcome(
                    state="finished",
                    code=exit_code,
                    transfer_sec=transfer_sec,
                    run_sec=run_sec,
                )
            if timeout_reason is not None:
                return Outcome(
                    state="lost",
                    code=75,
                    reason=timeout_reason,
                    transfer_sec=transfer_sec,
                    run_sec=run_sec,
                )
            return Outcome(
                state="lost" if (started or launch_sent) else "not started",
                code=75,
                reason="helper ended without exit status",
                transfer_sec=transfer_sec,
                run_sec=time.monotonic() - run_start if started else 0.0,
            )

        while True:
            frame = _recv()
            if frame is None:
                _flush_rewriters()
                if exit_code is not None:
                    if job.repo.reports and not reports_handled:
                        say("reports were not delivered: connection lost")
                    say("built files here are the old ones")
                    return Outcome(
                        state="finished",
                        code=exit_code,
                        transfer_sec=transfer_sec,
                        run_sec=run_sec,
                    )
                if not started:
                    _stop_and_terminate()
                    if launch_sent:
                        return Outcome(
                            state="lost",
                            code=75,
                            reason=_stderr_detail("connection lost after launch permission"),
                            transfer_sec=transfer_sec,
                        )
                    return Outcome(
                        state="not started",
                        reason=_stderr_detail("helper closed connection before start"),
                        transfer_sec=transfer_sec,
                    )
                _stop_and_terminate()
                return Outcome(
                    state="lost",
                    code=75,
                    reason=_stderr_detail("connection lost"),
                    transfer_sec=transfer_sec,
                    run_sec=time.monotonic() - run_start,
                )

            kind, payload = frame
            if kind == b"O":
                chunk = out_rewriter.feed(payload)
                if chunk:
                    try:
                        _write_bytes(sys.stdout, chunk)
                    except BrokenPipeError as exc:
                        raise Cancelled(signal.SIGPIPE) from exc
                continue
            if kind == b"E":
                chunk = err_rewriter.feed(payload)
                if chunk:
                    try:
                        _write_bytes(sys.stderr, chunk)
                    except OSError:
                        pass
                continue
            if kind == b"T":
                continue
            if kind != b"J":
                continue

            try:
                msg = json.loads(payload.decode("utf-8"))
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(msg, dict):
                continue
            mtype = msg.get("type")
            if mtype == "refused" and not started:
                return _finish_refused(
                    str(msg.get("reason") or "refused"),
                    journal_reason=str(msg.get("journal_reason") or ""),
                    t_sec=transfer_sec,
                )
            if mtype == "rebuilt":
                reason = str(msg.get("reason") or "")
                if reason:
                    say(f'rebuilt worktree on "{machine.name}": {reason}')
                continue
            if mtype == "prepared":
                if not launch_sent and not started:
                    launch_sent = True
                    try:
                        channel.send_json({"type": "launch"})
                    except (BrokenPipeError, OSError):
                        _stop_and_terminate()
                        return Outcome(
                            state="lost",
                            code=75,
                            reason=_stderr_detail("connection lost after launch permission"),
                            transfer_sec=transfer_sec,
                        )
                continue
            if mtype == "started":
                if not started:
                    started = True
                    run_start = time.monotonic()
                    with hb_cond:
                        hb_state["started_at"] = run_start
                        hb_cond.notify_all()
                    say(f'running on "{machine.name}"')
                continue
            if mtype == "exit":
                _flush_rewriters()
                exit_code = int(msg.get("code", 1))
                run_sec = time.monotonic() - run_start if started else 0.0
                continue
            if mtype == "timeout":
                _flush_rewriters()
                timeout_reason = str(
                    msg.get("reason") or f"exceeded max_minutes ({machine.max_minutes:g})"
                )
                run_sec = time.monotonic() - run_start if started else 0.0
                continue
            if mtype == "reports":
                if exit_code is None:
                    continue
                raw_dirs = msg.get("dirs")
                if not isinstance(raw_dirs, list) or not all(
                    isinstance(item, str) for item in raw_dirs
                ):
                    say("reports were not delivered: invalid report directory list")
                    reports_handled = True
                    continue
                if not raw_dirs:
                    reports_handled = True
                    continue
                tar_raw = _TarFrameStream(_recv)
                tar_stream = io.BufferedReader(tar_raw, buffer_size=65536)
                state = config.state_dir()
                try:
                    os.makedirs(state, mode=0o700, exist_ok=True)
                except OSError:
                    pass
                tree_lock = FileLock(str(state / "trees" / f"{tree_slug}.lock"))
                aside = state / "reports" / f"{tree_slug}-{os.urandom(4).hex()}"
                copied: list[str] = []
                try:
                    left_aside = reports.receive(
                        tar_stream,
                        raw_dirs,
                        job.worktree,
                        tree_lock,
                        aside,
                        copied_out=copied,
                    )
                except reports.ReportError as exc:
                    if copied:
                        say(
                            f"reports were not delivered: {exc}"
                            f" (already copied: {', '.join(copied)})"
                        )
                    else:
                        say(f"reports were not delivered: {exc}")
                    reports_handled = True
                    if tar_raw.ended:
                        return _finish_on_end()
                    _stop_and_terminate()
                    say("built files here are the old ones")
                    return Outcome(
                        state="finished",
                        code=exit_code,
                        transfer_sec=transfer_sec,
                        run_sec=run_sec,
                    )
                reports_handled = True
                if copied:
                    say("reports copied into this worktree")
                if left_aside:
                    say(f"reports kept aside in {aside}")
                if tar_raw.ended:
                    return _finish_on_end()
                continue
            if mtype == "end":
                return _finish_on_end()
    finally:
        cleaning_up = True
        _stop_ready_watchdog()
        _stop_heartbeat()
        if hb_thread is not None:
            hb_thread.join(timeout=0.1)
        if proc is not None:
            if not clean_exit or (hb_thread is not None and hb_thread.is_alive()):
                _terminate_proc(proc, grace=0.3)
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
            if stderr_thread is not None:
                stderr_thread.join(timeout=0.5)
            _close_streams(proc)
        else:
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
            if stderr_thread is not None:
                stderr_thread.join(timeout=0.5)
        if is_main:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)
