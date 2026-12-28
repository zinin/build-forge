from __future__ import annotations

import sys
import threading
from pathlib import Path
from typing import Sequence

from remote_run import commands, config, here, worktree
from remote_run.timing import Timing

_SAY_LOCK = threading.Lock()


def _say(message: str) -> None:
    with _SAY_LOCK:
        sys.stderr.write(f"remote-run: {message}\n")
        sys.stderr.flush()


def _finish(code: int) -> int:
    _say(f"exit {code}")
    return code


def main(argv: Sequence[str] | None = None, *, timing: Timing = Timing()) -> int:
    args = list(sys.argv[1:] if argv is None else argv)

    if "--" not in args:
        _say("usage: remote-run -- <command> [args...]")
        return _finish(2)

    sep = args.index("--")
    opts = args[:sep]
    cmd_argv = args[sep + 1 :]
    if opts:
        _say(f"unknown option: {opts[0]}")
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

    repo = cfg.repo_for(wt) if wt is not None else None
    if repo is None:
        _say("running here: this repository is not in the config")
        return _finish(here.run(command.argv, cwd, timing=timing, say=_say))

    verdict = commands.classify(command, repo, cwd, root)
    if not verdict.heavy:
        _say(f"running here: not a heavy command: {verdict.reason}")
        return _finish(here.run(command.argv, cwd, timing=timing, say=_say))

    _say("running here: local slot")
    code = here.run(command.argv, cwd, timing=timing, say=_say)
    return _finish(code)
