from __future__ import annotations

import functools
import os
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import MappingProxyType
from typing import Mapping, Sequence

_EMPTY_ENV: Mapping[str, str] = MappingProxyType({})


@dataclass(frozen=True)
class Worktree:
    root: Path
    common_dir: Path


class GitError(Exception):
    pass


@functools.lru_cache(maxsize=1)
def _local_env_vars() -> frozenset[str]:
    clean_env = {key: value for key, value in os.environ.items() if not key.startswith("GIT_")}
    try:
        proc = subprocess.run(
            ["git", "rev-parse", "--local-env-vars"],
            env=clean_env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
    except OSError as exc:
        raise GitError(str(exc)) from exc
    if proc.returncode != 0:
        raise GitError(proc.stderr.decode("utf-8", errors="replace").strip())
    return frozenset(
        line for line in proc.stdout.decode("utf-8", errors="replace").splitlines() if line
    )


def git(
    args: Sequence[str],
    cwd: Path,
    *,
    env: Mapping[str, str] = _EMPTY_ENV,
    input: bytes | None = None,
    timeout: float | None = None,
) -> bytes:
    strip = _local_env_vars()
    child_env = {key: value for key, value in os.environ.items() if key not in strip}
    child_env.update(env)
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=cwd,
            env=child_env,
            input=input,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=timeout,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise GitError(f"git timed out after {timeout} s") from exc
    except OSError as exc:
        raise GitError(str(exc)) from exc
    if proc.returncode != 0:
        raise GitError(proc.stderr.decode("utf-8", errors="replace").strip())
    return proc.stdout


def find(cwd: Path) -> Worktree | None:
    try:
        out = git(
            ["rev-parse", "--path-format=absolute", "--show-toplevel", "--git-common-dir"],
            cwd,
        )
    except GitError:
        return None
    lines = os.fsdecode(out).splitlines()
    if len(lines) != 2:
        return None
    return Worktree(root=Path(lines[0]).resolve(), common_dir=Path(lines[1]).resolve())
