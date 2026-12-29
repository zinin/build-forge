from __future__ import annotations

import io
import math
import os
import signal
import sys
import tempfile
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Sequence

from remote_run import commands, config, here, hook, journal, machine, session, snapshot, worktree
from remote_run.helper import FileLock, is_locked
from remote_run.timing import Timing

_SAY_LOCK = threading.Lock()
_WAIT_SIGNALS = here.CANCEL_SIGNALS


class _WaitCancelled(Exception):
    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"cancelled by signal {signum}")


def _say(message: str) -> None:
    if "\n" in message or "\r" in message:
        message = "; ".join(line.strip() for line in message.splitlines() if line.strip())
    with _SAY_LOCK:
        if sys.stderr is None:
            return
        try:
            sys.stderr.write(f"remote-run: {message}\n")
            sys.stderr.flush()
        except OSError:
            # Nobody reads stderr any more. The run goes on, and Python's own flush at exit must not fail either
            try:
                target_fd = sys.stderr.fileno()
            except (AttributeError, OSError, io.UnsupportedOperation):
                return
            try:
                devnull = os.open(os.devnull, os.O_WRONLY)
            except OSError:
                return
            try:
                if devnull == target_fd:
                    os.set_inheritable(target_fd, True)
                else:
                    os.dup2(devnull, target_fd)
            except OSError:
                if devnull != target_fd:
                    try:
                        os.close(devnull)
                    except OSError:
                        pass
                return
            if devnull != target_fd:
                try:
                    os.close(devnull)
                except OSError:
                    pass


def _finish(code: int) -> int:
    _say(f"exit {code}")
    return code


def _local_load() -> tuple[float, int]:
    try:
        load = float(os.getloadavg()[0])
    except OSError:
        load = 0.0
    return load, os.cpu_count() or 1


def _probe_summary(probe: machine.Probe) -> str:
    return (
        f"(load {probe.load:.1f} of {probe.cpus},"
        f" {probe.memory_gib:.0f} GiB memory free)"
    )


def _print_recent_runs() -> None:
    recent = journal.last(5)
    if not recent:
        return
    sys.stdout.write("recent runs:\n")
    for entry in recent:
        when = str(entry.get("time") or "?")
        where = str(entry.get("where") or "?")
        raw_tasks = entry.get("tasks")
        if isinstance(raw_tasks, list) and raw_tasks:
            tasks_text = " ".join(str(task) for task in raw_tasks)
        else:
            tasks_text = "-"
        raw_code = entry.get("code")
        code = "?" if raw_code is None else raw_code
        run_sec = entry.get("run_sec")
        if (
            isinstance(run_sec, (int, float))
            and not isinstance(run_sec, bool)
            and math.isfinite(float(run_sec))
        ):
            dur = f" ({float(run_sec):.1f}s)"
        else:
            dur = ""
        sys.stdout.write(f"  {when}  {where}  {tasks_text}  exit {code}{dur}\n")


def _status(args: Sequence[str], *, timing: Timing) -> int:
    if len(args) > 1:
        _say("usage: remote-run status")
        return 2

    load, cpus = _local_load()
    try:
        cfg = config.load()
    except config.ConfigError as exc:
        sys.stdout.write(f"local: load {load:.1f} of {cpus}\n")
        sys.stdout.write(f"config error: {exc}\n")
        _print_recent_runs()
        sys.stdout.flush()
        return 0

    if cfg is None:
        slot_state = "busy" if is_locked(str(config.default_lock_path())) else "free"
        sys.stdout.write(f"local: load {load:.1f} of {cpus}, slot {slot_state}\n")
        sys.stdout.write(f"no config ({config.default_config_path()})\n")
        _print_recent_runs()
        sys.stdout.flush()
        return 0

    slot_state = "busy" if is_locked(str(cfg.local.lock)) else "free"
    sys.stdout.write(
        f"local: load {load:.1f} of {cpus} (limit {cfg.local.max_load:g}), slot {slot_state}\n"
    )

    if not cfg.machines:
        sys.stdout.write("no machines configured\n")
        _print_recent_runs()
        sys.stdout.flush()
        return 0

    wt = worktree.find(Path.cwd())
    repo_slug, tree_slug = worktree.names(wt) if wt is not None else ("", "")
    probes = machine.probe_all(
        cfg.machines,
        repo=repo_slug,
        tree=tree_slug,
        java_home=os.environ.get("JAVA_HOME"),
        timeout=timing.probe,
    )
    for item in probes:
        reason = machine.unfit_reason(item)
        only = (
            f"; takes only {', '.join(str(path) for path in item.machine.repos)}"
            if item.machine.repos is not None
            else ""
        )
        if reason is None:
            sys.stdout.write(
                f"{item.machine.name}: fits"
                f" (load {item.load:.1f} of {item.cpus},"
                f" {item.memory_gib:.1f} GiB memory,"
                f" {item.disk_gib:.1f} GiB disk,"
                f" {item.slots_free}/{item.machine.slots} slots free){only}\n"
            )
        else:
            sys.stdout.write(f"{item.machine.name}: {reason}{only}\n")
    _print_recent_runs()
    sys.stdout.flush()
    return 0


def _acquire_shared_tree_lock(lock: FileLock, timing: Timing = Timing()) -> None:
    cancelled: list[int | None] = [None]
    cleaning_up = False
    previous_handlers: dict[int, Any] = {}
    is_main = threading.current_thread() is threading.main_thread()

    def _handle(signum: int, _frame: Any) -> None:
        already = cancelled[0] is not None
        cancelled[0] = signum
        if not already and not cleaning_up:
            raise _WaitCancelled(signum)

    wait_start = time.monotonic()
    next_notice = wait_start + timing.notice if timing.notice > 0 else float("inf")

    try:
        if is_main:
            for sig in _WAIT_SIGNALS:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle)

        while True:
            if cancelled[0] is not None:
                break
            try:
                if lock.acquire(shared=True, wait=0.1):
                    break
            except OSError:
                break
            now = time.monotonic()
            if now >= next_notice:
                minutes = round((now - wait_start) / 60)
                _say(f"still waiting for worktree lock ({minutes} min)")
                while next_notice <= now:
                    next_notice += timing.notice
    except _WaitCancelled:
        pass
    finally:
        cleaning_up = True
        if is_main:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)

    if cancelled[0] is not None:
        lock.release()
        raise _WaitCancelled(cancelled[0])


def _run_here(
    command: commands.Command,
    cwd: Path,
    wt: worktree.Worktree | None,
    *,
    timing: Timing,
) -> int:
    tree_lock: FileLock | None = None
    if wt is not None:
        _, tree_slug = worktree.names(wt)
        state = config.state_dir()
        try:
            os.makedirs(state, mode=0o700, exist_ok=True)
            tree_lock = FileLock(str(state / "trees" / f"{tree_slug}.lock"))
        except OSError:
            tree_lock = None

    try:
        if tree_lock is not None:
            _acquire_shared_tree_lock(tree_lock, timing=timing)
        return here.run(command.argv, cwd, timing=timing, say=_say)
    except _WaitCancelled as exc:
        return 128 + exc.signum
    finally:
        if tree_lock is not None:
            tree_lock.release()


def _run_here_with_optional_slot(
    lock_path: Path,
    command: commands.Command,
    cwd: Path,
    wt: worktree.Worktree | None,
    *,
    reason_if_free: str,
    reason_if_busy: str,
    reason_if_error: str,
    timing: Timing,
) -> tuple[int, bool, float]:
    slot = FileLock(str(lock_path))
    held = False
    slot_was_busy = False
    try:
        held = slot.acquire(wait=0)
        slot_was_busy = not held
        reason = reason_if_free if held else reason_if_busy
    except OSError as exc:
        _say(f"could not open local lock {lock_path}: {exc}")
        reason = reason_if_error

    try:
        _say(f"running here: {reason}")
        t0 = time.monotonic()
        code = _run_here(command, cwd, wt, timing=timing)
        return code, slot_was_busy, time.monotonic() - t0
    finally:
        if held:
            slot.release()


def _record_journal(
    *,
    wt: worktree.Worktree,
    tasks: Sequence[str],
    where: str,
    reason: str,
    skipped: Sequence[str],
    slot: bool,
    transfer_sec: float,
    run_sec: float,
    code: int,
) -> None:
    repo_slug, tree_slug = worktree.names(wt)
    record: dict[str, object] = {
        "time": (
            datetime.now(timezone.utc)
            .isoformat(timespec="seconds")
            .replace("+00:00", "Z")
        ),
        "repo": repo_slug,
        "tree": tree_slug,
        "tasks": list(tasks),
        "where": where,
        "reason": reason,
        "skipped": list(skipped),
        "slot": slot,
        "transfer_sec": round(transfer_sec, 3),
        "run_sec": round(run_sec, 3),
        "code": code,
    }
    try:
        journal.append(record)
    except Exception as exc:
        _say(f"could not write journal: {exc}")


def main(argv: Sequence[str] | None = None, *, timing: Timing = Timing()) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if args and args[0] == "status":
        return _status(args, timing=timing)

    if args and args[0] == "hook":
        return hook.main(args[1:])

    previous: dict[int, Any] = {}

    def _cancel(signum: int, _frame: Any) -> None:
        for sig in previous:
            signal.signal(sig, signal.SIG_IGN)  # a second signal must not interrupt the cleanup after the first
        raise session.Cancelled(signum)

    try:
        if threading.current_thread() is threading.main_thread():
            for sig in _WAIT_SIGNALS:
                previous[sig] = signal.getsignal(sig)
                signal.signal(sig, _cancel)
        return _run_main(args, timing=timing)
    except session.Cancelled as exc:
        return _finish(128 + exc.signum)
    except KeyboardInterrupt:
        return _finish(130)
    except Exception as exc:
        _say(f"internal error: {type(exc).__name__}: {exc}")
        if sys.stderr is not None:
            try:
                traceback.print_exc()
            except OSError:
                pass
        return _finish(75)  # there is no result; code 1 would read as a failed build
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _run_main(args: list[str], *, timing: Timing) -> int:
    if "--" not in args:
        _say(
            "usage: remote-run [--here | --on NAME] [--fresh] [--explain]"
            " -- <command> [args...] | remote-run status"
        )
        return _finish(2)

    sep = args.index("--")
    opts = args[:sep]
    cmd_argv = args[sep + 1 :]
    force_here = False
    on_name: str | None = None
    fresh = False
    explain = False
    idx = 0
    while idx < len(opts):
        opt = opts[idx]
        if opt == "--here":
            force_here = True
            idx += 1
        elif opt == "--fresh":
            fresh = True
            idx += 1
        elif opt == "--explain":
            explain = True
            idx += 1
        elif opt == "--on":
            if on_name is not None:
                _say("duplicate option: --on")
                return _finish(2)
            if idx + 1 >= len(opts) or not opts[idx + 1]:
                _say("option --on requires a machine name")
                return _finish(2)
            on_name = opts[idx + 1]
            idx += 2
        elif opt.startswith("--on="):
            if on_name is not None:
                _say("duplicate option: --on")
                return _finish(2)
            val = opt.split("=", 1)[1]
            if not val:
                _say("option --on requires a machine name")
                return _finish(2)
            on_name = val
            idx += 1
        else:
            _say(f"unknown option: {opt}")
            return _finish(2)

    if force_here and on_name is not None:
        _say("cannot combine --here and --on")
        return _finish(2)

    cwd = Path.cwd()
    wt = worktree.find(cwd)
    root = wt.root if wt is not None else cwd

    try:
        command = commands.resolve(cmd_argv, cwd, root)
    except commands.Refused as exc:
        _say(f"refused: {exc}")
        return _finish(2)

    try:
        cfg = config.load()
    except config.ConfigError as exc:
        if on_name is not None:
            _say(f"config error: {exc}")
            return _finish(75)
        _say(f"config error: {exc}")
        if explain:
            _say(f"would run here: config error: {exc}")
            return _finish(0)
        _say(f"running here: config error: {exc}")
        return _finish(_run_here(command, cwd, wt, timing=timing))

    if on_name is not None:
        if cfg is None:
            _say(f'unknown machine: "{on_name}"')
            return _finish(2)
        target_machine = next((m for m in cfg.machines if m.name == on_name), None)
        if target_machine is None:
            _say(f'unknown machine: "{on_name}"')
            return _finish(2)
        if wt is None:
            _say(f'"{target_machine.name}" did not start: not inside a git worktree')
            return _finish(75)
        repo = cfg.repo_for(wt)
        if repo is None:
            _say(
                f'"{target_machine.name}" did not start:'
                " this repository is not in the config"
            )
            return _finish(75)
        if not target_machine.takes(repo):
            _say(
                f'"{target_machine.name}" did not start:'
                " it does not take this repository (repos of this machine in the config)"
            )
            return _finish(75)

        verdict = commands.classify(command, repo, cwd, root)
        repo_slug, tree_slug = worktree.names(wt)
        slot_busy = is_locked(str(cfg.local.lock))
        (probe_res,) = machine.probe_all(
            [target_machine],
            repo=repo_slug,
            tree=tree_slug,
            java_home=os.environ.get("JAVA_HOME") if command.tool == "gradle" else None,
            timeout=timing.probe,
        )
        unfit = machine.unfit_reason(probe_res)
        if unfit is not None:
            msg = f"{target_machine.name}: {unfit}"
            _say(msg)
            if not explain and verdict.heavy:
                _record_journal(
                    wt=wt,
                    tasks=verdict.tasks,
                    where=target_machine.name,
                    reason=unfit,
                    skipped=[msg],
                    slot=slot_busy,
                    transfer_sec=0.0,
                    run_sec=0.0,
                    code=75,
                )
            return _finish(75)

        if explain:
            _say(
                f'would run on "{target_machine.name}": --on'
                f" {_probe_summary(probe_res)}"
            )
            return _finish(0)

        snap_tmp: tempfile.TemporaryDirectory[str] | None = None
        try:
            try:
                snap_tmp = tempfile.TemporaryDirectory(prefix="remote-run-snap-")
                snap_store = Path(snap_tmp.name)
                snap = snapshot.take(wt, snap_store)
            except (snapshot.Unsupported, worktree.GitError, OSError) as exc:
                refusal = f'"{target_machine.name}" did not start: {exc}'
                _say(refusal)
                if verdict.heavy:
                    _record_journal(
                        wt=wt,
                        tasks=verdict.tasks,
                        where=target_machine.name,
                        reason=str(exc),
                        skipped=[refusal],
                        slot=slot_busy,
                        transfer_sec=0.0,
                        run_sec=0.0,
                        code=75,
                    )
                return _finish(75)

            _say(
                f'sending the tree to "{target_machine.name}": --on'
                f" {_probe_summary(probe_res)}"
            )
            job = session.Job(
                worktree=wt,
                repo=repo,
                command=command,
                cwd=cwd,
                snapshot=snap,
                store=snap_store,
                fresh=fresh,
            )
            try:
                outcome = session.run_on(target_machine, job, timing, _say)
            except session.Cancelled as exc:
                code = 128 + exc.signum
                if verdict.heavy:
                    _record_journal(
                        wt=wt,
                        tasks=verdict.tasks,
                        where=target_machine.name,
                        reason="--on",
                        skipped=[],
                        slot=slot_busy,
                        transfer_sec=0.0,
                        run_sec=0.0,
                        code=code,
                    )
                return _finish(code)
        finally:
            if snap_tmp is not None:
                snap_tmp.cleanup()

        if outcome.state == "finished":
            if verdict.heavy:
                _record_journal(
                    wt=wt,
                    tasks=verdict.tasks,
                    where=target_machine.name,
                    reason="--on",
                    skipped=[],
                    slot=slot_busy,
                    transfer_sec=outcome.transfer_sec,
                    run_sec=outcome.run_sec,
                    code=outcome.code,
                )
            return _finish(outcome.code)
        if outcome.state == "not started":
            refusal = f'"{target_machine.name}" did not start: {outcome.reason}'
            _say(refusal)
            if verdict.heavy:
                journal_reason = outcome.journal_reason or outcome.reason
                journal_refusal = f'"{target_machine.name}" did not start: {journal_reason}'
                _record_journal(
                    wt=wt,
                    tasks=verdict.tasks,
                    where=target_machine.name,
                    reason=journal_reason,
                    skipped=[journal_refusal],
                    slot=slot_busy,
                    transfer_sec=outcome.transfer_sec,
                    run_sec=outcome.run_sec,
                    code=75,
                )
            return _finish(75)
        lost_msg = outcome.reason or f'connection to "{target_machine.name}" lost'
        _say(lost_msg)
        if verdict.heavy:
            _record_journal(
                wt=wt,
                tasks=verdict.tasks,
                where=target_machine.name,
                reason=lost_msg,
                skipped=[],
                slot=slot_busy,
                transfer_sec=outcome.transfer_sec,
                run_sec=outcome.run_sec,
                code=75,
            )
        return _finish(75)

    if cfg is None:
        if explain:
            _say("would run here: no config")
            return _finish(0)
        _say("running here: no config")
        return _finish(_run_here(command, cwd, wt, timing=timing))

    in_exclusive = bool(os.environ.get("HERDR_REVIEW_EXCLUSIVE"))
    repo = cfg.repo_for(wt) if wt is not None else None
    verdict = commands.classify(command, repo, cwd, root) if repo is not None else None

    if force_here:
        if in_exclusive:
            if explain:
                _say("would run here: inside herdr-review exclusive")
                return _finish(0)
            slot_busy = is_locked(str(cfg.local.lock))
            _say("running here: inside herdr-review exclusive")
            t0 = time.monotonic()
            code = _run_here(command, cwd, wt, timing=timing)
            run_sec = time.monotonic() - t0
            if wt is not None and verdict is not None and verdict.heavy:
                _record_journal(
                    wt=wt,
                    tasks=verdict.tasks,
                    where="here",
                    reason="inside herdr-review exclusive",
                    skipped=[],
                    slot=slot_busy,
                    transfer_sec=0.0,
                    run_sec=run_sec,
                    code=code,
                )
            return _finish(code)
        if explain:
            _say("would run here: --here")
            return _finish(0)
        code, slot_was_busy, run_sec = _run_here_with_optional_slot(
            cfg.local.lock,
            command,
            cwd,
            wt,
            reason_if_free="--here",
            reason_if_busy="--here",
            reason_if_error="--here",
            timing=timing,
        )
        if wt is not None and verdict is not None and verdict.heavy:
            _record_journal(
                wt=wt,
                tasks=verdict.tasks,
                where="here",
                reason="--here",
                skipped=[],
                slot=slot_was_busy,
                transfer_sec=0.0,
                run_sec=run_sec,
                code=code,
            )
        return _finish(code)

    if repo is None:
        if explain:
            _say("would run here: this repository is not in the config")
            return _finish(0)
        _say("running here: this repository is not in the config")
        return _finish(_run_here(command, cwd, wt, timing=timing))

    assert wt is not None and verdict is not None
    if not verdict.heavy:
        if explain:
            _say(f"would run here: not a heavy command: {verdict.reason}")
            return _finish(0)
        _say(f"running here: not a heavy command: {verdict.reason}")
        return _finish(_run_here(command, cwd, wt, timing=timing))

    if in_exclusive:
        if explain:
            _say("would run here: inside herdr-review exclusive")
            return _finish(0)
        slot_busy = is_locked(str(cfg.local.lock))
        _say("running here: inside herdr-review exclusive")
        t0 = time.monotonic()
        code = _run_here(command, cwd, wt, timing=timing)
        run_sec = time.monotonic() - t0
        _record_journal(
            wt=wt,
            tasks=verdict.tasks,
            where="here",
            reason="inside herdr-review exclusive",
            skipped=[],
            slot=slot_busy,
            transfer_sec=0.0,
            run_sec=run_sec,
            code=code,
        )
        return _finish(code)

    # Step 2: Local slot & load check
    load, cpus = _local_load()
    load_ratio = load / max(cpus, 1)
    if not cfg.local.keep_first:
        offload_reason = "keep_first is false"
        slot_busy = is_locked(str(cfg.local.lock))
    elif load_ratio >= cfg.local.max_load:
        offload_reason = f"local load {load:.1f} of {cpus} (limit {cfg.local.max_load:g})"
        slot_busy = is_locked(str(cfg.local.lock))
    elif explain:
        if not is_locked(str(cfg.local.lock)):
            _say("would run here: local slot is free")
            return _finish(0)
        offload_reason = "local slot is busy"
        slot_busy = True
    else:
        local_slot = FileLock(str(cfg.local.lock))
        try:
            held = local_slot.acquire(wait=0)
        except OSError as exc:
            _say(f"could not open local lock {cfg.local.lock}: {exc}")
            _say("running here: local lock unavailable")
            t0 = time.monotonic()
            code = _run_here(command, cwd, wt, timing=timing)
            run_sec = time.monotonic() - t0
            _record_journal(
                wt=wt,
                tasks=verdict.tasks,
                where="here",
                reason="local lock unavailable",
                skipped=[],
                slot=False,
                transfer_sec=0.0,
                run_sec=run_sec,
                code=code,
            )
            return _finish(code)
        if held:
            try:
                _say("running here: local slot")
                t0 = time.monotonic()
                code = _run_here(command, cwd, wt, timing=timing)
                run_sec = time.monotonic() - t0
            finally:
                local_slot.release()
            _record_journal(
                wt=wt,
                tasks=verdict.tasks,
                where="here",
                reason="local slot",
                skipped=[],
                slot=False,
                transfer_sec=0.0,
                run_sec=run_sec,
                code=code,
            )
            return _finish(code)
        offload_reason = "local slot is busy"
        slot_busy = True

    # Step 3: Probe the machines that take this repository concurrently
    skipped: list[str] = []
    candidates: list[machine.Probe] = []
    fallback_reason = "no machines configured"
    if cfg.machines:
        takers: list[config.Machine] = []
        for target in cfg.machines:
            if target.takes(repo):
                takers.append(target)
                continue
            msg = f"{target.name}: does not take this repository"
            _say(msg)
            skipped.append(msg)
        repo_slug, tree_slug = worktree.names(wt)
        probes = machine.probe_all(
            takers,
            repo=repo_slug,
            tree=tree_slug,
            java_home=os.environ.get("JAVA_HOME") if command.tool == "gradle" else None,
            timeout=timing.probe,
        )
        for probe_res in probes:
            unfit = machine.unfit_reason(probe_res)
            if unfit is not None:
                msg = f"{probe_res.machine.name}: {unfit}"
                _say(msg)
                skipped.append(msg)
            else:
                candidates.append(probe_res)
        fallback_reason = "no machine fit"

    if explain:
        if candidates:
            first = candidates[0]
            _say(
                f'would run on "{first.machine.name}": {offload_reason}'
                f" {_probe_summary(first)}"
            )
        else:
            _say(f"would run here: {fallback_reason}")
        return _finish(0)

    # Step 4: Snapshot once when at least one candidate fits, then try candidates in config order
    total_transfer_sec = 0.0
    if candidates:
        snap_tmp_auto: tempfile.TemporaryDirectory[str] | None = None
        try:
            snap_auto: snapshot.Snapshot | None = None
            snap_store_auto: Path | None = None
            try:
                snap_tmp_auto = tempfile.TemporaryDirectory(prefix="remote-run-snap-")
                snap_store_auto = Path(snap_tmp_auto.name)
                snap_auto = snapshot.take(wt, snap_store_auto)
            except snapshot.Unsupported as exc:
                fallback_reason = f"snapshot unsupported: {exc}"
            except (worktree.GitError, OSError) as exc:
                fallback_reason = f"snapshot failed: {exc}"

            if snap_auto is not None:
                assert snap_store_auto is not None
                for probe_res in candidates:
                    target = probe_res.machine
                    _say(
                        f'sending the tree to "{target.name}": {offload_reason}'
                        f" {_probe_summary(probe_res)}"
                    )
                    job = session.Job(
                        worktree=wt,
                        repo=repo,
                        command=command,
                        cwd=cwd,
                        snapshot=snap_auto,
                        store=snap_store_auto,
                        fresh=fresh,
                    )
                    try:
                        outcome = session.run_on(target, job, timing, _say)
                    except session.Cancelled as exc:
                        code = 128 + exc.signum
                        _record_journal(
                            wt=wt,
                            tasks=verdict.tasks,
                            where=target.name,
                            reason=offload_reason,
                            skipped=skipped,
                            slot=slot_busy,
                            transfer_sec=total_transfer_sec,
                            run_sec=0.0,
                            code=code,
                        )
                        return _finish(code)

                    if outcome.state == "finished":
                        _record_journal(
                            wt=wt,
                            tasks=verdict.tasks,
                            where=target.name,
                            reason=offload_reason,
                            skipped=skipped,
                            slot=slot_busy,
                            transfer_sec=outcome.transfer_sec,
                            run_sec=outcome.run_sec,
                            code=outcome.code,
                        )
                        return _finish(outcome.code)

                    if outcome.state == "lost":
                        lost_msg = outcome.reason or f'connection to "{target.name}" lost'
                        _say(lost_msg)
                        _record_journal(
                            wt=wt,
                            tasks=verdict.tasks,
                            where=target.name,
                            reason=lost_msg,
                            skipped=skipped,
                            slot=slot_busy,
                            transfer_sec=outcome.transfer_sec,
                            run_sec=outcome.run_sec,
                            code=75,
                        )
                        return _finish(75)

                    # outcome.state == "not started" -> record refusal and try next fitting machine
                    total_transfer_sec += outcome.transfer_sec
                    refusal = f'"{target.name}" did not start: {outcome.reason}'
                    _say(refusal)
                    journal_reason = outcome.journal_reason or outcome.reason
                    skipped.append(f'"{target.name}" did not start: {journal_reason}')
                fallback_reason = "no machine could start the run"
        finally:
            if snap_tmp_auto is not None:
                snap_tmp_auto.cleanup()

    # Step 5: Automatic fallback here (try acquiring local slot in case it freed up meanwhile)
    code, slot_was_busy, run_sec = _run_here_with_optional_slot(
        cfg.local.lock,
        command,
        cwd,
        wt,
        reason_if_free=fallback_reason,
        reason_if_busy=fallback_reason,
        reason_if_error=fallback_reason,
        timing=timing,
    )
    _record_journal(
        wt=wt,
        tasks=verdict.tasks,
        where="here",
        reason=fallback_reason,
        skipped=skipped,
        slot=slot_was_busy,
        transfer_sec=total_transfer_sec,
        run_sec=run_sec,
        code=code,
    )
    return _finish(code)
