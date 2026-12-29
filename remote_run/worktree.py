from __future__ import annotations

import functools
import hashlib
import os
import re
import subprocess
from dataclasses import dataclass
from pathlib import Path, PurePath
from types import MappingProxyType
from typing import Mapping, Sequence

_EMPTY_ENV: Mapping[str, str] = MappingProxyType({})
_SLUG_INVALID = re.compile(r"[^A-Za-z0-9_-]+")


@dataclass(frozen=True)
class Worktree:
    root: Path
    common_dir: Path


class GitError(Exception):
    pass


def _collapse_stderr(raw: bytes) -> str:
    return "; ".join(
        line.strip()
        for line in raw.decode("utf-8", errors="replace").splitlines()
        if line.strip()
    )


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
        raise GitError(_collapse_stderr(proc.stderr))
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
        raise GitError(_collapse_stderr(proc.stderr))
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


def _build_slug(raw_name: str, full_path: PurePath, fallback: str) -> str:
    cleaned = _SLUG_INVALID.sub("-", raw_name).strip("-")
    cleaned = cleaned[:40].rstrip("-")
    if not cleaned:
        cleaned = fallback
    digest = hashlib.sha256(
        str(full_path).encode("utf-8", errors="surrogateescape")
    ).hexdigest()[:8]
    return f"{cleaned}-{digest}"


def slug(path: PurePath) -> str:
    return _build_slug(path.name, path, fallback="tree")


def names(worktree: Worktree) -> tuple[str, str]:
    common = worktree.common_dir
    repo_name = common.parent.name if common.name == ".git" else common.name
    return (_build_slug(repo_name, common, fallback="repo"), slug(worktree.root))
