from __future__ import annotations

import math
import posixpath
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Mapping

from remote_run import worktree as worktree_mod
from remote_run.worktree import Worktree

try:
    import tomllib
except ImportError:
    tomllib = None  # type: ignore[assignment]

_EMPTY_ENV: Mapping[str, str] = MappingProxyType({})


def _empty_env() -> Mapping[str, str]:
    return _EMPTY_ENV

_TOP_KEYS = frozenset({"local", "machine", "repo"})
_LOCAL_KEYS = frozenset({"keep_first", "max_load", "lock"})
_MACHINE_KEYS = frozenset(
    {
        "name",
        "ssh",
        "root",
        "slots",
        "max_load",
        "min_free_memory_gib",
        "min_free_disk_gib",
        "max_minutes",
        "env",
        "repos",
    }
)
_REPO_KEYS = frozenset(
    {
        "path",
        "gradle",
        "gradle_with",
        "cargo",
        "local_if",
        "reports",
        "keep",
        "pass_env",
        "before",
    }
)


def state_dir() -> Path:
    return Path.home() / ".local" / "state" / "build-forge"


def default_lock_path() -> Path:
    return state_dir() / "slot.lock"


def default_config_path() -> Path:
    return Path.home() / ".config" / "build-forge" / "remote.toml"


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Local:
    keep_first: bool = True
    max_load: float = 0.75
    lock: Path = field(default_factory=default_lock_path)


@dataclass(frozen=True)
class Machine:
    name: str
    ssh: str
    root: str
    slots: int = 1
    max_load: float = 0.5
    min_free_memory_gib: float = 0.0
    min_free_disk_gib: float = 0.0
    max_minutes: float = 60.0
    env: Mapping[str, str] = field(default_factory=_empty_env)
    repos: tuple[Path, ...] | None = None  # None: takes every configured repository

    def __post_init__(self) -> None:
        if not isinstance(self.env, MappingProxyType):
            object.__setattr__(self, "env", MappingProxyType(dict(self.env)))

    def takes(self, repo: Repo) -> bool:
        return self.repos is None or repo.path in self.repos


@dataclass(frozen=True)
class Repo:
    path: Path
    gradle: tuple[str, ...] = ()
    gradle_with: tuple[str, ...] = ()
    cargo: tuple[str, ...] = ()
    local_if: tuple[re.Pattern[str], ...] = ()
    reports: tuple[str, ...] = ()
    keep: tuple[str, ...] = ()
    pass_env: tuple[str, ...] = ()
    before: tuple[str, ...] = ()


@dataclass(frozen=True)
class Config:
    local: Local = field(default_factory=Local)
    machines: tuple[Machine, ...] = ()
    repos: tuple[Repo, ...] = ()

    def repo_for(self, worktree: Worktree) -> Repo | None:
        for repo in self.repos:
            if not repo.path.is_dir():
                continue
            repo_wt = worktree_mod.find(repo.path)
            if repo_wt is not None and repo_wt.common_dir == worktree.common_dir:
                return repo
        return None


def _check_unknown_keys(table: Mapping[str, object], allowed: frozenset[str], prefix: str) -> None:
    for key in table:
        if key not in allowed:
            where = f"{prefix}.{key}" if prefix else key
            raise ConfigError(f"{where}: unknown key")


def _require_bool(value: object, key: str) -> bool:
    if not isinstance(value, bool):
        raise ConfigError(f"{key}: expected a boolean")
    return value


def _require_int(value: object, key: str, *, minimum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"{key}: expected an integer")
    if minimum is not None and value < minimum:
        raise ConfigError(f"{key}: must be >= {minimum}")
    return value


def _require_number(
    value: object,
    key: str,
    *,
    minimum: float | None = None,
    strictly_positive: bool = False,
) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ConfigError(f"{key}: expected a number")
    try:
        result = float(value)
    except OverflowError as exc:
        raise ConfigError(f"{key}: must be a finite number") from exc
    if not math.isfinite(result):
        raise ConfigError(f"{key}: must be a finite number")
    if strictly_positive and result <= 0:
        raise ConfigError(f"{key}: must be > 0")
    if minimum is not None and result < minimum:
        raise ConfigError(f"{key}: must be >= {minimum}")
    return result


def _require_nonempty_str(value: object, key: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ConfigError(f"{key}: expected a non-empty string")
    if "\x00" in value or "\n" in value or "\r" in value:
        raise ConfigError(f"{key}: contains disallowed control characters")
    return value


def _norm_abs_posix(path: str) -> str:
    return posixpath.normpath("/" + path.lstrip("/"))


def _parse_local_path(value: object, key: str, *, allow_root: bool = True) -> Path:
    text = _require_nonempty_str(value, key)
    if not (text.startswith("/") or text.startswith("~")):
        raise ConfigError(f"{key}: must be an absolute path")
    try:
        expanded = Path(text).expanduser()
    except RuntimeError as exc:
        raise ConfigError(f"{key}: cannot expand path {text!r}: {exc}") from exc
    if not expanded.is_absolute():
        raise ConfigError(f"{key}: must be an absolute path")
    if not allow_root:
        norm = _norm_abs_posix(str(expanded))
        try:
            home_path = Path.home()
        except RuntimeError as exc:
            raise ConfigError(f"{key}: cannot determine home directory: {exc}") from exc
        home = _norm_abs_posix(str(home_path))
        home_resolved = _norm_abs_posix(str(home_path.resolve()))
        if norm == "/":
            raise ConfigError(f"{key}: must name a file, not '/'")
        if norm in (home, home_resolved):
            raise ConfigError(f"{key}: must name a file, not '~'")
    return expanded


def _validate_remote_root(value: object, key: str) -> str:
    text = _require_nonempty_str(value, key)
    if text.startswith("~"):
        if not text.startswith("~/"):
            raise ConfigError(f"{key}: must start with '~/' and name a subdirectory")
        rest = text[2:]
        if not rest or rest.startswith("/"):
            raise ConfigError(f"{key}: must be a subdirectory under '~/', not {text!r}")
        norm_rest = posixpath.normpath(rest)
        if norm_rest in ("", ".", "/") or norm_rest == ".." or norm_rest.startswith("../"):
            raise ConfigError(f"{key}: must be a subdirectory under home, not '~'")
        return text
    if text.startswith("/"):
        if _norm_abs_posix(text) == "/":
            raise ConfigError(f"{key}: must be a subdirectory, not '/'")
        return text
    raise ConfigError(f"{key}: must be an absolute or '~/' path")


def _require_str_tuple(value: object, key: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        raise ConfigError(f"{key}: expected a list of strings")
    return tuple(value)


def _parse_env(value: object, key: str) -> Mapping[str, str]:
    if not isinstance(value, dict):
        raise ConfigError(f"{key}: expected a table of string values")
    parsed: dict[str, str] = {}
    for env_name, env_val in value.items():
        if not isinstance(env_name, str) or not env_name or "=" in env_name or "\x00" in env_name:
            raise ConfigError(f"{key}: invalid environment variable name {env_name!r}")
        if not isinstance(env_val, str) or "\x00" in env_val:
            raise ConfigError(f"{key}.{env_name}: expected a string value")
        parsed[env_name] = env_val
    return MappingProxyType(parsed)


def _parse_machine_repos(value: object, key: str) -> tuple[Path, ...]:
    paths = tuple(_parse_local_path(item, key) for item in _require_str_tuple(value, key))
    if not paths:
        raise ConfigError(f"{key}: name at least one repository, or drop the key to take all of them")
    return paths


def _check_machine_repos(machines: tuple[Machine, ...], repos: tuple[Repo, ...]) -> None:
    known = {repo.path for repo in repos}
    for idx, machine in enumerate(machines):
        for path in machine.repos or ():
            if path not in known:
                raise ConfigError(f"machine[{idx}].repos: no [[repo]] has the path {str(path)!r}")


def _parse_local(raw: object) -> Local:
    if not isinstance(raw, dict):
        raise ConfigError("local: expected a table")
    _check_unknown_keys(raw, _LOCAL_KEYS, "local")

    keep_first = _require_bool(raw["keep_first"], "local.keep_first") if "keep_first" in raw else True
    max_load = (
        _require_number(raw["max_load"], "local.max_load", minimum=0.0)
        if "max_load" in raw
        else 0.75
    )
    lock = (
        _parse_local_path(raw["lock"], "local.lock", allow_root=False)
        if "lock" in raw
        else default_lock_path()
    )
    return Local(keep_first=keep_first, max_load=max_load, lock=lock)


def _validate_ssh(value: object, key: str) -> str:
    ssh = _require_nonempty_str(value, key)
    invalid = (
        ssh.startswith("-")
        or any(ch.isspace() for ch in ssh)
        or any(ch in ssh for ch in (":", "/", "\\", "[", "]"))
    )
    if not invalid and "@" in ssh:
        parts = ssh.split("@")
        if len(parts) != 2 or not parts[0] or not parts[1] or parts[1].startswith("-"):
            invalid = True
    if invalid:
        raise ConfigError(
            f"{key}: invalid ssh destination {ssh!r};"
            " use a host name, user@host, or an alias in ~/.ssh/config (no ':', '/' or '\\')"
        )
    return ssh


def _parse_machines(raw: object) -> tuple[Machine, ...]:
    if not isinstance(raw, list):
        raise ConfigError("machine: expected an array of tables")
    machines: list[Machine] = []
    seen_names: set[str] = set()
    for idx, entry in enumerate(raw):
        prefix = f"machine[{idx}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{prefix}: expected a table")
        _check_unknown_keys(entry, _MACHINE_KEYS, prefix)
        for req in ("name", "ssh", "root"):
            if req not in entry:
                raise ConfigError(f"{prefix}: missing required key {req!r}")

        name = _require_nonempty_str(entry["name"], f"{prefix}.name")
        if name in seen_names:
            raise ConfigError(f"{prefix}.name: duplicate machine name {name!r}")
        seen_names.add(name)

        ssh = _validate_ssh(entry["ssh"], f"{prefix}.ssh")
        root = _validate_remote_root(entry["root"], f"{prefix}.root")
        slots = _require_int(entry["slots"], f"{prefix}.slots", minimum=1) if "slots" in entry else 1
        max_load = (
            _require_number(entry["max_load"], f"{prefix}.max_load", minimum=0.0)
            if "max_load" in entry
            else 0.5
        )
        min_free_memory_gib = (
            _require_number(
                entry["min_free_memory_gib"],
                f"{prefix}.min_free_memory_gib",
                minimum=0.0,
            )
            if "min_free_memory_gib" in entry
            else 0.0
        )
        min_free_disk_gib = (
            _require_number(
                entry["min_free_disk_gib"],
                f"{prefix}.min_free_disk_gib",
                minimum=0.0,
            )
            if "min_free_disk_gib" in entry
            else 0.0
        )
        max_minutes = (
            _require_number(
                entry["max_minutes"],
                f"{prefix}.max_minutes",
                strictly_positive=True,
            )
            if "max_minutes" in entry
            else 60.0
        )
        env = _parse_env(entry["env"], f"{prefix}.env") if "env" in entry else _EMPTY_ENV
        repos = _parse_machine_repos(entry["repos"], f"{prefix}.repos") if "repos" in entry else None
        machines.append(
            Machine(
                name=name,
                ssh=ssh,
                root=root,
                slots=slots,
                max_load=max_load,
                min_free_memory_gib=min_free_memory_gib,
                min_free_disk_gib=min_free_disk_gib,
                max_minutes=max_minutes,
                env=env,
                repos=repos,
            )
        )
    return tuple(machines)


def _parse_repos(raw: object) -> tuple[Repo, ...]:
    if not isinstance(raw, list):
        raise ConfigError("repo: expected an array of tables")
    repos: list[Repo] = []
    for idx, entry in enumerate(raw):
        prefix = f"repo[{idx}]"
        if not isinstance(entry, dict):
            raise ConfigError(f"{prefix}: expected a table")
        _check_unknown_keys(entry, _REPO_KEYS, prefix)
        if "path" not in entry:
            raise ConfigError(f"{prefix}: missing required key 'path'")

        path = _parse_local_path(entry["path"], f"{prefix}.path")
        gradle = _require_str_tuple(entry["gradle"], f"{prefix}.gradle") if "gradle" in entry else ()
        gradle_with = (
            _require_str_tuple(entry["gradle_with"], f"{prefix}.gradle_with")
            if "gradle_with" in entry
            else ()
        )
        cargo = _require_str_tuple(entry["cargo"], f"{prefix}.cargo") if "cargo" in entry else ()
        raw_local_if = (
            _require_str_tuple(entry["local_if"], f"{prefix}.local_if")
            if "local_if" in entry
            else ()
        )
        compiled_local_if: list[re.Pattern[str]] = []
        for pattern in raw_local_if:
            try:
                compiled_local_if.append(re.compile(pattern))
            except re.error as exc:
                raise ConfigError(f"{prefix}.local_if: invalid regex {pattern!r}: {exc}") from exc

        reports = _require_str_tuple(entry["reports"], f"{prefix}.reports") if "reports" in entry else ()
        for pattern in reports:
            if "\x00" in pattern or "\\" in pattern or "\n" in pattern or "\r" in pattern:
                raise ConfigError(f"{prefix}.reports: invalid report pattern {pattern!r}")
            norm = pattern.strip()
            while norm.startswith("./"):
                norm = norm[2:]
            norm = norm.rstrip("/")
            if not norm or norm.startswith("/") or any(
                part in ("", ".", "..", ".git") for part in norm.split("/")
            ):
                raise ConfigError(f"{prefix}.reports: invalid report pattern {pattern!r}")
        keep = _require_str_tuple(entry["keep"], f"{prefix}.keep") if "keep" in entry else ()
        pass_env = (
            _require_str_tuple(entry["pass_env"], f"{prefix}.pass_env")
            if "pass_env" in entry
            else ()
        )
        before = _require_str_tuple(entry["before"], f"{prefix}.before") if "before" in entry else ()

        repos.append(
            Repo(
                path=path,
                gradle=gradle,
                gradle_with=gradle_with,
                cargo=cargo,
                local_if=tuple(compiled_local_if),
                reports=reports,
                keep=keep,
                pass_env=pass_env,
                before=before,
            )
        )
    return tuple(repos)


def load(path: Path | None = None) -> Config | None:
    target = default_config_path() if path is None else Path(path)
    try:
        raw = target.read_bytes()
    except FileNotFoundError:
        if target.is_symlink():
            raise ConfigError(f"config file {target} is a broken symlink") from None
        return None
    except OSError as exc:
        raise ConfigError(f"cannot read config file {target}: {exc}") from exc

    if tomllib is None:
        raise ConfigError("remote-run requires Python 3.11+ (tomllib is unavailable)")
    if sys.platform != "linux":
        raise ConfigError(f"remote-run requires Linux (current platform: {sys.platform})")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ConfigError(f"invalid UTF-8 in {target}: {exc}") from exc

    try:
        data = tomllib.loads(text)
    except (tomllib.TOMLDecodeError, RecursionError, ValueError) as exc:
        raise ConfigError(f"invalid TOML in {target}: {exc}") from exc

    _check_unknown_keys(data, _TOP_KEYS, "")
    local = _parse_local(data["local"]) if "local" in data else Local()
    machines = _parse_machines(data["machine"]) if "machine" in data else ()
    repos = _parse_repos(data["repo"]) if "repo" in data else ()
    _check_machine_repos(machines, repos)
    return Config(local=local, machines=machines, repos=repos)
