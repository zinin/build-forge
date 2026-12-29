from __future__ import annotations

import os
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Sequence

if TYPE_CHECKING:
    from remote_run.config import Repo


@dataclass(frozen=True)
class Command:
    tool: str
    argv: tuple[str, ...]
    program: str


@dataclass(frozen=True)
class Verdict:
    heavy: bool
    reason: str
    tasks: tuple[str, ...]


class Refused(Exception):
    pass


_GRADLE_TOGGLE_OPTS = (
    "continue",
    "parallel",
    "build-cache",
    "configuration-cache",
    "configure-on-demand",
    "daemon",
    "scan",
    "watch-fs",
)
_GRADLE_NO_VALUE_OPTS = frozenset(
    {
        *(f"--{name}" for name in _GRADLE_TOGGLE_OPTS),
        *(f"--no-{name}" for name in _GRADLE_TOGGLE_OPTS),
        "--rerun",
        "--rerun-tasks",
        "--refresh-dependencies",
        "--stacktrace",
        "--full-stacktrace",
        "--info",
        "--debug",
        "--quiet",
        "--warn",
        "--profile",
        "-s",
        "-S",
        "-i",
        "-d",
        "-q",
        "-w",
    }
)
_GRADLE_LONG_VALUE_OPTS = frozenset(
    {
        "--console",
        "--warning-mode",
        "--max-workers",
        "--priority",
        "--configuration-cache-problems",
        "--project-dir",
        "--project-prop",
        "--system-prop",
    }
)
_GRADLE_SHORT_VALUE_OPTS = ("-p", "-P", "-D")

_CARGO_NO_VALUE_OPTS = frozenset(
    {
        "--workspace",
        "--all",
        "--all-targets",
        "--all-features",
        "--no-default-features",
        "--release",
        "-r",
        "--locked",
        "--no-fail-fast",
        "--keep-going",
        "--verbose",
        "-v",
        "-vv",
        "--quiet",
        "-q",
        "--no-deps",
    }
)
_CARGO_LONG_VALUE_OPTS = frozenset(
    {
        "--features",
        "--profile",
        "--jobs",
        "--color",
        "--message-format",
        "--exclude",
    }
)
_CARGO_SHORT_VALUE_OPTS = ("-F", "-j")
_CARGO_GLOBAL_NO_VALUE_OPTS = frozenset({"--locked", "--verbose", "-v", "-vv", "--quiet", "-q"})
_CARGO_GLOBAL_LONG_VALUE_OPTS = frozenset({"--color"})
_LIBTEST_VALUE_OPTS = frozenset(
    {"--test-threads", "--skip", "--logfile", "--format", "--color", "--shuffle-seed", "-Z"}
)
_LIBTEST_NON_HEAVY_FLAGS = frozenset({"--list", "--help", "-h"})
_GRADLE_PROJECT_SYSPROP_PREFIX = "org.gradle.project."


def resolve(argv: Sequence[str], cwd: Path, root: Path) -> Command:
    args = tuple(argv)
    if not args or not args[0]:
        raise Refused("no command given")

    prog = args[0]
    if prog in ("gradle", "cargo"):
        return Command(tool=prog, argv=args, program=prog)

    if os.sep not in prog or os.path.basename(prog) != "gradlew":
        raise Refused(f"command {prog!r} is not an allowed build tool")

    try:
        real_root = root.resolve()
        real_prog = (cwd / prog).resolve()
        if not real_prog.is_relative_to(real_root):
            raise Refused(f"{prog!r} resolves outside {real_root}")
        is_file = real_prog.is_file()
    except (OSError, RuntimeError, ValueError) as exc:
        raise Refused(f"cannot resolve {prog!r}: {exc}") from exc

    if not is_file:
        raise Refused(f"{prog!r} is not an existing file")

    rel = real_prog.relative_to(real_root).as_posix()
    return Command(tool="gradle", argv=args, program=rel)


def _check_local_if(args: Sequence[str], patterns: Sequence[re.Pattern[str]]) -> str | None:
    for arg in args:
        for pattern in patterns:
            if pattern.search(arg):
                return f"argument {arg!r} matches local_if {pattern.pattern!r}"
    return None


def _path_candidates(arg: str, short_value_prefixes: tuple[str, ...]) -> list[str]:
    candidates = [arg]
    if not arg.startswith("--") and len(arg) > 2 and arg[:2] in short_value_prefixes:
        tail = arg[2:]
        candidates.append(tail)
        if tail.startswith("=") and len(tail) > 1:
            candidates.append(tail[1:])
    pos = arg.find("=")
    while pos != -1:
        candidates.append(arg[pos + 1 :])
        pos = arg.find("=", pos + 1)
    return candidates


def _stays_lexically_inside_root(value: str, real_cwd: Path, real_root: Path) -> bool:
    if not real_cwd.is_relative_to(real_root):
        return False
    depth = len(real_cwd.relative_to(real_root).parts)
    for part in PurePosixPath(value).parts:
        if part == "..":
            depth -= 1
            if depth < 0:
                return False
        elif part not in ("", "."):
            depth += 1
    return True


def _check_path_value(
    value: str,
    token: str,
    real_cwd: Path,
    real_root: Path,
    *,
    check_inside_root: bool = False,
) -> str | None:
    if not value:
        return None
    if value.startswith("/") or value.startswith("~"):
        return f"argument {token!r} references external path {value!r}"
    has_parent = ".." in PurePosixPath(value).parts
    if has_parent and not _stays_lexically_inside_root(value, real_cwd, real_root):
        return f"argument {token!r} leaves the repository root"
    if has_parent or check_inside_root:
        try:
            resolved = (real_cwd / value).resolve()
            inside = resolved.is_relative_to(real_root)
        except (OSError, RuntimeError, ValueError):
            inside = False
        if not inside:
            return f"argument {token!r} leaves the repository root"
    return None


def _check_all_paths(
    args: Sequence[str],
    short_value_prefixes: tuple[str, ...],
    real_cwd: Path,
    real_root: Path,
) -> str | None:
    for arg in args:
        for candidate in _path_candidates(arg, short_value_prefixes):
            problem = _check_path_value(candidate, arg, real_cwd, real_root)
            if problem is not None:
                return problem
    return None


def _has_ancestor_cargo_toml(real_cwd: Path, real_root: Path) -> bool:
    if not real_cwd.is_relative_to(real_root):
        return False
    cur = real_cwd
    manifest_dir: Path | None = None
    while True:
        if (cur / "Cargo.toml").is_file():
            manifest_dir = cur
            break
        if cur == real_root or cur == cur.parent:
            break
        cur = cur.parent
    if manifest_dir is None or manifest_dir == real_root:
        return False
    cur = manifest_dir.parent
    while True:
        if (cur / "Cargo.toml").is_file():
            return True
        if cur == real_root or cur == cur.parent:
            return False
        cur = cur.parent


def _gradle_local_if_candidates(args: Sequence[str]) -> list[str]:
    candidates = list(args)
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "-P" and i + 1 < len(args):
            candidates.append(f"-P{args[i + 1]}")
            i += 2
            continue
        if arg.startswith("-P=") and len(arg) > 3:
            candidates.append(f"-P{arg[3:]}")
            i += 1
            continue
        if arg == "--project-prop" and i + 1 < len(args):
            candidates.append(f"-P{args[i + 1]}")
            i += 2
            continue
        if arg.startswith("--project-prop="):
            candidates.append(f"-P{arg.split('=', 1)[1]}")
            i += 1
            continue
        if arg == "-D" and i + 1 < len(args):
            val = args[i + 1]
            if val.startswith(_GRADLE_PROJECT_SYSPROP_PREFIX):
                candidates.append(f"-P{val[len(_GRADLE_PROJECT_SYSPROP_PREFIX):]}")
            i += 2
            continue
        if arg.startswith("-D") and len(arg) > 2:
            tail = arg[2:]
            val = tail[1:] if tail.startswith("=") else tail
            if val.startswith(_GRADLE_PROJECT_SYSPROP_PREFIX):
                candidates.append(f"-P{val[len(_GRADLE_PROJECT_SYSPROP_PREFIX):]}")
            i += 1
            continue
        if arg == "--system-prop" and i + 1 < len(args):
            val = args[i + 1]
            if val.startswith(_GRADLE_PROJECT_SYSPROP_PREFIX):
                candidates.append(f"-P{val[len(_GRADLE_PROJECT_SYSPROP_PREFIX):]}")
            i += 2
            continue
        if arg.startswith("--system-prop="):
            val = arg.split("=", 1)[1]
            if val.startswith(_GRADLE_PROJECT_SYSPROP_PREFIX):
                candidates.append(f"-P{val[len(_GRADLE_PROJECT_SYSPROP_PREFIX):]}")
            i += 1
            continue
        if arg in _GRADLE_LONG_VALUE_OPTS or arg in _GRADLE_SHORT_VALUE_OPTS:
            i += 2
            continue
        i += 1
    return candidates


def _classify_gradle(
    args: Sequence[str],
    repo: Repo,
    real_cwd: Path,
    real_root: Path,
) -> Verdict:
    local_reason = _check_local_if(_gradle_local_if_candidates(args), repo.local_if)
    if local_reason is not None:
        return Verdict(heavy=False, reason=local_reason, tasks=())

    path_reason = _check_all_paths(args, _GRADLE_SHORT_VALUE_OPTS, real_cwd, real_root)
    if path_reason is not None:
        return Verdict(heavy=False, reason=path_reason, tasks=())

    tasks: list[str] = []
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in _GRADLE_NO_VALUE_OPTS:
            i += 1
            continue

        if arg.startswith("--"):
            if "=" in arg:
                opt, val = arg.split("=", 1)
                if opt not in _GRADLE_LONG_VALUE_OPTS:
                    return Verdict(heavy=False, reason=f"option {arg!r} is not allowed", tasks=tuple(tasks))
                if opt == "--project-dir":
                    if not val:
                        return Verdict(heavy=False, reason=f"option {opt!r} has an empty path", tasks=tuple(tasks))
                    problem = _check_path_value(val, arg, real_cwd, real_root, check_inside_root=True)
                    if problem is not None:
                        return Verdict(heavy=False, reason=problem, tasks=tuple(tasks))
                i += 1
                continue
            if arg in _GRADLE_LONG_VALUE_OPTS:
                if i + 1 >= len(args):
                    return Verdict(heavy=False, reason=f"option {arg!r} is missing a value", tasks=tuple(tasks))
                val = args[i + 1]
                if arg == "--project-dir":
                    if not val:
                        return Verdict(heavy=False, reason=f"option {arg!r} has an empty path", tasks=tuple(tasks))
                    problem = _check_path_value(val, val, real_cwd, real_root, check_inside_root=True)
                    if problem is not None:
                        return Verdict(heavy=False, reason=problem, tasks=tuple(tasks))
                i += 2
                continue
            return Verdict(heavy=False, reason=f"option {arg!r} is not allowed", tasks=tuple(tasks))

        if arg.startswith("-"):
            if arg in _GRADLE_SHORT_VALUE_OPTS:
                if i + 1 >= len(args):
                    return Verdict(heavy=False, reason=f"option {arg!r} is missing a value", tasks=tuple(tasks))
                val = args[i + 1]
                if arg == "-p":
                    if not val:
                        return Verdict(heavy=False, reason="option '-p' has an empty path", tasks=tuple(tasks))
                    problem = _check_path_value(val, val, real_cwd, real_root, check_inside_root=True)
                    if problem is not None:
                        return Verdict(heavy=False, reason=problem, tasks=tuple(tasks))
                i += 2
                continue
            if len(arg) > 2 and arg[:2] in _GRADLE_SHORT_VALUE_OPTS:
                opt = arg[:2]
                tail = arg[2:]
                val = tail[1:] if tail.startswith("=") else tail
                if opt == "-p":
                    if not val:
                        return Verdict(heavy=False, reason="option '-p' has an empty path", tasks=tuple(tasks))
                    problem = _check_path_value(val, arg, real_cwd, real_root, check_inside_root=True)
                    if problem is not None:
                        return Verdict(heavy=False, reason=problem, tasks=tuple(tasks))
                i += 1
                continue
            return Verdict(heavy=False, reason=f"option {arg!r} is not allowed", tasks=tuple(tasks))

        tasks.append(arg)
        i += 1

    if not tasks:
        return Verdict(heavy=False, reason="no Gradle tasks specified", tasks=())

    heavy_tasks = frozenset(repo.gradle)
    allowed_tasks = heavy_tasks | frozenset(repo.gradle_with)
    for task in tasks:
        short_name = task.rsplit(":", 1)[-1]
        if short_name not in allowed_tasks:
            return Verdict(
                heavy=False,
                reason=f"task {task!r} is not allowed for remote runs",
                tasks=tuple(tasks),
            )

    if not any(task.rsplit(":", 1)[-1] in heavy_tasks for task in tasks):
        return Verdict(
            heavy=False,
            reason=f"no heavy Gradle task ({', '.join(tasks)})",
            tasks=tuple(tasks),
        )

    return Verdict(heavy=True, reason=f"heavy Gradle tasks: {', '.join(tasks)}", tasks=tuple(tasks))


def _libtest_local_reason(args: Sequence[str]) -> str | None:
    """Why arguments after `--` keep `cargo test` local (a test name or query flag), or None."""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg in _LIBTEST_VALUE_OPTS:
            i += 2
        elif arg in _LIBTEST_NON_HEAVY_FLAGS:
            return f"option {arg!r} does not run tests"
        elif arg.startswith("-"):
            i += 1
        else:
            return f"test name {arg!r} narrows cargo test"
    return None


def _classify_cargo(
    args: Sequence[str],
    repo: Repo,
    real_cwd: Path,
    real_root: Path,
) -> Verdict:
    local_reason = _check_local_if(args, repo.local_if)
    if local_reason is not None:
        return Verdict(heavy=False, reason=local_reason, tasks=())

    path_reason = _check_all_paths(args, _CARGO_SHORT_VALUE_OPTS, real_cwd, real_root)
    if path_reason is not None:
        return Verdict(heavy=False, reason=path_reason, tasks=())

    i = 0
    if i < len(args) and args[i].startswith("+"):
        if len(args[i]) == 1:
            return Verdict(heavy=False, reason="invalid toolchain selector '+'", tasks=())
        i += 1

    subcommand: str | None = None
    has_workspace = False

    while i < len(args):
        arg = args[i]
        if arg == "--":
            if subcommand is None:
                return Verdict(heavy=False, reason="no cargo subcommand specified", tasks=())
            if subcommand == "test":
                reason = _libtest_local_reason(args[i + 1 :])
                if reason is not None:
                    return Verdict(
                        heavy=False,
                        reason=reason,
                        tasks=(subcommand,),
                    )
            break

        if subcommand is None:
            if arg in _CARGO_GLOBAL_NO_VALUE_OPTS:
                i += 1
                continue
            if arg.startswith("--"):
                if "=" in arg:
                    opt, _ = arg.split("=", 1)
                    if opt not in _CARGO_GLOBAL_LONG_VALUE_OPTS:
                        return Verdict(heavy=False, reason=f"option {arg!r} is not allowed", tasks=())
                    i += 1
                    continue
                if arg in _CARGO_GLOBAL_LONG_VALUE_OPTS:
                    if i + 1 >= len(args):
                        return Verdict(heavy=False, reason=f"option {arg!r} is missing a value", tasks=())
                    i += 2
                    continue
                return Verdict(heavy=False, reason=f"option {arg!r} is not allowed", tasks=())
            if arg.startswith("-"):
                return Verdict(heavy=False, reason=f"option {arg!r} is not allowed", tasks=())
            subcommand = arg
            i += 1
            continue

        if arg in _CARGO_NO_VALUE_OPTS:
            if arg in ("--workspace", "--all"):
                has_workspace = True
            i += 1
            continue

        if arg.startswith("--"):
            if "=" in arg:
                opt, _ = arg.split("=", 1)
                if opt not in _CARGO_LONG_VALUE_OPTS:
                    return Verdict(
                        heavy=False,
                        reason=f"option {arg!r} is not allowed",
                        tasks=(subcommand,),
                    )
                i += 1
                continue
            if arg in _CARGO_LONG_VALUE_OPTS:
                if i + 1 >= len(args):
                    return Verdict(
                        heavy=False,
                        reason=f"option {arg!r} is missing a value",
                        tasks=(subcommand,),
                    )
                i += 2
                continue
            return Verdict(heavy=False, reason=f"option {arg!r} is not allowed", tasks=(subcommand,))

        if arg.startswith("-"):
            if arg in _CARGO_SHORT_VALUE_OPTS:
                if i + 1 >= len(args):
                    return Verdict(
                        heavy=False,
                        reason=f"option {arg!r} is missing a value",
                        tasks=(subcommand,),
                    )
                i += 2
                continue
            if len(arg) > 2 and arg[:2] in _CARGO_SHORT_VALUE_OPTS:
                i += 1
                continue
            return Verdict(heavy=False, reason=f"option {arg!r} is not allowed", tasks=(subcommand,))

        return Verdict(
            heavy=False,
            reason=f"positional argument {arg!r} narrows cargo {subcommand}",
            tasks=(subcommand,),
        )

    if subcommand is None:
        return Verdict(heavy=False, reason="no cargo subcommand specified", tasks=())

    if subcommand not in repo.cargo:
        return Verdict(
            heavy=False,
            reason=f"cargo subcommand {subcommand!r} is not in cargo list",
            tasks=(subcommand,),
        )

    if not has_workspace and _has_ancestor_cargo_toml(real_cwd, real_root):
        return Verdict(
            heavy=False,
            reason=f"cargo {subcommand} inside a member crate without --workspace",
            tasks=(subcommand,),
        )

    return Verdict(heavy=True, reason=f"heavy cargo command: {subcommand}", tasks=(subcommand,))


def classify(command: Command, repo: Repo, cwd: Path, root: Path) -> Verdict:
    try:
        real_cwd = cwd.resolve()
        real_root = root.resolve()
    except OSError as exc:
        return Verdict(heavy=False, reason=f"cannot resolve path: {exc}", tasks=())

    args = command.argv[1:]
    if command.tool == "gradle":
        return _classify_gradle(args, repo, real_cwd, real_root)
    if command.tool == "cargo":
        return _classify_cargo(args, repo, real_cwd, real_root)
    return Verdict(heavy=False, reason=f"unsupported tool {command.tool!r}", tasks=())
