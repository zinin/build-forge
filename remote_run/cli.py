from __future__ import annotations

import os
import sys
import threading
from pathlib import Path
from typing import Sequence

from remote_run import commands, config, here, machine, worktree
from remote_run.helper import FileLock, is_locked
from remote_run.timing import Timing

_SAY_LOCK = threading.Lock()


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


def _run_here_with_optional_slot(
    lock_path: Path,
    command: commands.Command,
    cwd: Path,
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
        return here.run(command.argv, cwd, timing=timing, say=_say)
    finally:
        if held:
            slot.release()


def main(argv: Sequence[str] | None = None, *, timing: Timing = Timing()) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if args and args[0] == "status":
        return _status(args, timing=timing)

    if "--" not in args:
        _say("usage: remote-run [--here] -- <command> [args...] | remote-run status")
        return _finish(2)

    sep = args.index("--")
    opts = args[:sep]
    cmd_argv = args[sep + 1 :]
    force_here = False
    for opt in opts:
        if opt == "--here":
            force_here = True
        else:
            _say(f"unknown option: {opt}")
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
        _say(f"config error: {exc}")
        _say(f"running here: config error: {exc}")
        return _finish(here.run(command.argv, cwd, timing=timing, say=_say))

    if cfg is None:
        _say("running here: no config")
        return _finish(here.run(command.argv, cwd, timing=timing, say=_say))

    in_exclusive = bool(os.environ.get("HERDR_REVIEW_EXCLUSIVE"))

    if force_here:
        if in_exclusive:
            _say("running here: inside herdr-review exclusive")
            return _finish(here.run(command.argv, cwd, timing=timing, say=_say))
        return _finish(
            _run_here_with_optional_slot(
                cfg.local.lock,
                command,
                cwd,
                reason_if_free="--here",
                reason_if_busy="--here",
                reason_if_error="--here",
                timing=timing,
            )
        )

    repo = cfg.repo_for(wt) if wt is not None else None
    if repo is None:
        _say("running here: this repository is not in the config")
        return _finish(here.run(command.argv, cwd, timing=timing, say=_say))

    verdict = commands.classify(command, repo, cwd, root)
    if not verdict.heavy:
        _say(f"running here: not a heavy command: {verdict.reason}")
        return _finish(here.run(command.argv, cwd, timing=timing, say=_say))

    if in_exclusive:
        _say("running here: inside herdr-review exclusive")
        return _finish(here.run(command.argv, cwd, timing=timing, say=_say))

    return _finish(
        _run_here_with_optional_slot(
            cfg.local.lock,
            command,
            cwd,
            reason_if_free="local slot",
            reason_if_busy="local slot is busy",
            reason_if_error="local lock unavailable",
            timing=timing,
        )
    )
