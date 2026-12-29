from __future__ import annotations

import os
import signal
import sys
import tempfile
import threading
from pathlib import Path
from typing import Any, Sequence

from remote_run import commands, config, here, machine, session, snapshot, worktree
from remote_run.helper import FileLock, is_locked
from remote_run.timing import Timing

_SAY_LOCK = threading.Lock()
_WAIT_SIGNALS = tuple(
    sig
    for name in ("SIGINT", "SIGTERM", "SIGHUP")
    if (sig := getattr(signal, name, None)) is not None
)


class _WaitCancelled(Exception):
    def __init__(self, signum: int) -> None:
        self.signum = signum
        super().__init__(f"cancelled by signal {signum}")


def _say(message: str) -> None:
    with _SAY_LOCK:
        sys.stderr.write(f"remote-run: {message}\n")
        sys.stderr.flush()


def _finish(code: int) -> int:
    _say(f"exit {code}")
    return code


def _local_load() -> tuple[float, int]:
    try:
        load = float(os.getloadavg()[0])
    except OSError:
        load = 0.0
    return load, os.cpu_count() or 1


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
        sys.stdout.flush()
        return 0

    if cfg is None:
        slot_state = "busy" if is_locked(str(config.default_lock_path())) else "free"
        sys.stdout.write(f"local: load {load:.1f} of {cpus}, slot {slot_state}\n")
        sys.stdout.write(f"no config ({config.default_config_path()})\n")
        sys.stdout.flush()
        return 0

    slot_state = "busy" if is_locked(str(cfg.local.lock)) else "free"
    sys.stdout.write(
        f"local: load {load:.1f} of {cpus} (limit {cfg.local.max_load:g}), slot {slot_state}\n"
    )

    if not cfg.machines:
        sys.stdout.write("no machines configured\n")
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
        if reason is None:
            sys.stdout.write(
                f"{item.machine.name}: fits"
                f" (load {item.load:.1f} of {item.cpus},"
                f" {item.memory_gib:.1f} GiB memory,"
                f" {item.disk_gib:.1f} GiB disk,"
                f" {item.slots_free}/{item.machine.slots} slots free)\n"
            )
        else:
            sys.stdout.write(f"{item.machine.name}: {reason}\n")
    sys.stdout.flush()
    return 0


def _acquire_shared_tree_lock(lock: FileLock) -> int | None:
    cancelled: list[int | None] = [None]
    previous_handlers: dict[int, Any] = {}
    is_main = threading.current_thread() is threading.main_thread()

    def _handle(signum: int, _frame: Any) -> None:
        already = cancelled[0] is not None
        cancelled[0] = signum
        if not already:
            raise _WaitCancelled(signum)

    try:
        if is_main:
            for sig in _WAIT_SIGNALS:
                previous_handlers[sig] = signal.getsignal(sig)
                signal.signal(sig, _handle)

        while True:
            if cancelled[0] is not None:
                return cancelled[0]
            try:
                if lock.acquire(shared=True, wait=0.1):
                    break
            except OSError:
                break
    except _WaitCancelled as exc:
        return exc.signum
    finally:
        if is_main:
            for sig, handler in previous_handlers.items():
                signal.signal(sig, handler)

    return cancelled[0]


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
            signum = _acquire_shared_tree_lock(tree_lock)
            if signum is not None:
                return 128 + signum
        return here.run(command.argv, cwd, timing=timing, say=_say)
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
) -> int:
    slot = FileLock(str(lock_path))
    held = False
    try:
        held = slot.acquire(wait=0)
        reason = reason_if_free if held else reason_if_busy
    except OSError as exc:
        _say(f"could not open local lock {lock_path}: {exc}")
        reason = reason_if_error

    try:
        _say(f"running here: {reason}")
        return _run_here(command, cwd, wt, timing=timing)
    finally:
        if held:
            slot.release()


def main(argv: Sequence[str] | None = None, *, timing: Timing = Timing()) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if args and args[0] == "status":
        return _status(args, timing=timing)

    if "--" not in args:
        _say(
            "usage: remote-run [--here | --on NAME] [--fresh] -- <command> [args...]"
            " | remote-run status"
        )
        return _finish(2)

    sep = args.index("--")
    opts = args[:sep]
    cmd_argv = args[sep + 1 :]
    force_here = False
    on_name: str | None = None
    fresh = False
    idx = 0
    while idx < len(opts):
        opt = opts[idx]
        if opt == "--here":
            force_here = True
            idx += 1
        elif opt == "--fresh":
            fresh = True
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
        with tempfile.TemporaryDirectory(prefix="remote-run-snap-") as snap_dir:
            snap_store = Path(snap_dir)
            try:
                snap = snapshot.take(wt, snap_store)
            except (snapshot.Unsupported, worktree.GitError) as exc:
                _say(f'"{target_machine.name}" did not start: {exc}')
                return _finish(75)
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
                return _finish(128 + exc.signum)
        if outcome.state == "finished":
            return _finish(outcome.code)
        if outcome.state == "not started":
            _say(f'"{target_machine.name}" did not start: {outcome.reason}')
            return _finish(75)
        _say(outcome.reason or f'connection to "{target_machine.name}" lost')
        return _finish(75)

    if cfg is None:
        _say("running here: no config")
        return _finish(_run_here(command, cwd, wt, timing=timing))

    in_exclusive = bool(os.environ.get("HERDR_REVIEW_EXCLUSIVE"))

    if force_here:
        if in_exclusive:
            _say("running here: inside herdr-review exclusive")
            return _finish(_run_here(command, cwd, wt, timing=timing))
        return _finish(
            _run_here_with_optional_slot(
                cfg.local.lock,
                command,
                cwd,
                wt,
                reason_if_free="--here",
                reason_if_busy="--here",
                reason_if_error="--here",
                timing=timing,
            )
        )

    repo = cfg.repo_for(wt) if wt is not None else None
    if repo is None:
        _say("running here: this repository is not in the config")
        return _finish(_run_here(command, cwd, wt, timing=timing))

    verdict = commands.classify(command, repo, cwd, root)
    if not verdict.heavy:
        _say(f"running here: not a heavy command: {verdict.reason}")
        return _finish(_run_here(command, cwd, wt, timing=timing))

    if in_exclusive:
        _say("running here: inside herdr-review exclusive")
        return _finish(_run_here(command, cwd, wt, timing=timing))

    return _finish(
        _run_here_with_optional_slot(
            cfg.local.lock,
            command,
            cwd,
            wt,
            reason_if_free="local slot",
            reason_if_busy="local slot is busy",
            reason_if_error="local lock unavailable",
            timing=timing,
        )
    )
