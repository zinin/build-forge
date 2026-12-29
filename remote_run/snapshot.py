from __future__ import annotations

import hashlib
import os
import shlex
import stat
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from remote_run.worktree import GitError, Worktree, find, git

_MAX_UNTRACKED_BYTES = 256 * 1024 * 1024
_REF_RACE_MARKERS = (
    "reference already exists",
    "cannot lock ref",
    "failed to lock",
)
_PUSH_RETRY_BACKOFFS = (0.1, 0.25)

_SNAPSHOT_IDENTITY = {
    "GIT_AUTHOR_NAME": "remote-run",
    "GIT_AUTHOR_EMAIL": "remote-run@localhost",
    "GIT_COMMITTER_NAME": "remote-run",
    "GIT_COMMITTER_EMAIL": "remote-run@localhost",
}


@dataclass(frozen=True)
class Part:
    path: str
    commit: str
    head: str
    source: Path
    staged_added: tuple[str, ...] = ()
    staged_removed: tuple[str, ...] = ()


@dataclass(frozen=True)
class Snapshot:
    parts: tuple[Part, ...]
    absent: tuple[str, ...]


class Unsupported(Exception):
    pass


@dataclass
class _UntrackedStats:
    total_bytes: int = 0
    largest_bytes: int = -1
    largest_path: str = ""


@dataclass
class _PreparedPart:
    path: str
    worktree: Worktree
    head: str
    head_tree: str
    head_files: set[bytes]
    real_gitlinks: dict[bytes, str]
    real_files: list[bytes]
    children: list[tuple[str, _PreparedPart]]
    absent: list[str]


def _part_dir(store: Path, part_path: str) -> Path:
    if not part_path:
        return store / "root"
    key = hashlib.sha256(
        part_path.encode("utf-8", errors="surrogateescape")
    ).hexdigest()
    return store / "parts" / key


def _alt_object_dir(objects_dir: Path) -> str:
    raw = str(objects_dir)
    if os.pathsep in raw or raw.startswith('"'):
        escaped = raw.replace("\\", "\\\\").replace('"', '\\"')
        return f'"{escaped}"'
    return raw


def _join_rel(prefix: str, rel: str) -> str:
    return f"{prefix}/{rel}" if prefix else rel


def _parse_tree_files(raw: bytes) -> set[bytes]:
    files: set[bytes] = set()
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        meta, path_b = entry.split(b"\t", 1)
        mode_b = meta.split(b" ", 1)[0]
        if mode_b != b"160000":
            files.add(path_b)
    return files


def _parse_index_entries(raw: bytes) -> tuple[dict[bytes, str], list[bytes]]:
    gitlinks: dict[bytes, str] = {}
    files: list[bytes] = []
    seen_files: set[bytes] = set()
    for entry in raw.split(b"\x00"):
        if not entry:
            continue
        meta, path_b = entry.split(b"\t", 1)
        mode_b, oid_b, _stage_b = meta.split(b" ", 2)
        if mode_b == b"160000":
            gitlinks[path_b] = oid_b.decode("ascii")
        elif path_b not in seen_files:
            seen_files.add(path_b)
            files.append(path_b)
    if gitlinks:
        files = [path_b for path_b in files if path_b not in gitlinks]
    return gitlinks, files


def _prepare_part(
    part_worktree: Worktree,
    part_path: str,
    untracked: _UntrackedStats,
) -> _PreparedPart:
    where = part_path or str(part_worktree.root)
    try:
        head = git(
            ["--no-optional-locks", "rev-parse", "--verify", "HEAD^{commit}"],
            part_worktree.root,
        ).decode("ascii").strip()
        head_tree = git(
            ["--no-optional-locks", "rev-parse", "--verify", "HEAD^{tree}"],
            part_worktree.root,
        ).decode("ascii").strip()
    except GitError as exc:
        raise Unsupported(f"repository has no commits ({where})") from exc

    shallow = git(
        ["--no-optional-locks", "rev-parse", "--is-shallow-repository"],
        part_worktree.root,
    ).decode("ascii", errors="replace").strip()
    if shallow == "true":
        raise Unsupported(f"shallow repository ({where})")

    sparse = git(
        [
            "--no-optional-locks",
            "config",
            "--type=bool",
            "--default=false",
            "--get",
            "core.sparseCheckout",
        ],
        part_worktree.root,
    ).decode("ascii", errors="replace").strip()
    if sparse == "true":
        raise Unsupported(f"sparse checkout is enabled ({where})")

    real_index_raw = git(
        ["--no-optional-locks", "-c", "core.fsmonitor=false", "ls-files", "-s", "-z"],
        part_worktree.root,
    )
    real_gitlinks, real_files = _parse_index_entries(real_index_raw)
    head_tree_raw = git(
        ["--no-optional-locks", "ls-tree", "-r", "-z", "HEAD"],
        part_worktree.root,
    )
    head_files = _parse_tree_files(head_tree_raw)

    others_raw = git(
        [
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "ls-files",
            "--others",
            "--exclude-standard",
            "-z",
        ],
        part_worktree.root,
    )
    for raw in others_raw.split(b"\x00"):
        if not raw:
            continue
        if raw.endswith(b"/"):
            rel_b = raw[:-1]
            if rel_b not in real_gitlinks:
                display = _join_rel(part_path, os.fsdecode(rel_b))
                raise Unsupported(f"embedded git repository at {display}")
            continue
        rel_str = os.fsdecode(raw)
        try:
            st = os.lstat(part_worktree.root / rel_str)
        except OSError:
            continue
        if not stat.S_ISREG(st.st_mode):
            continue
        untracked.total_bytes += st.st_size
        if st.st_size > untracked.largest_bytes:
            untracked.largest_bytes = st.st_size
            untracked.largest_path = _join_rel(part_path, rel_str)

    if untracked.total_bytes > _MAX_UNTRACKED_BYTES:
        mib = untracked.total_bytes / (1024 * 1024)
        raise Unsupported(
            f"untracked files exceed 256 MiB ({mib:.1f} MiB; largest: {untracked.largest_path})"
        )

    all_files_raw = git(
        [
            "--no-optional-locks",
            "-c",
            "core.fsmonitor=false",
            "ls-files",
            "--cached",
            "--others",
            "--exclude-standard",
            "-z",
        ],
        part_worktree.root,
    )
    if all_files_raw:
        attrs_raw = git(
            [
                "--no-optional-locks",
                "-c",
                "core.fsmonitor=false",
                "check-attr",
                "-z",
                "--stdin",
                "filter",
            ],
            part_worktree.root,
            input=all_files_raw,
        )
        tokens = attrs_raw.split(b"\x00")
        if tokens and tokens[-1] == b"":
            tokens.pop()
        for idx in range(0, len(tokens) - 2, 3):
            file_b = tokens[idx]
            val_b = tokens[idx + 2]
            if val_b not in (b"unspecified", b"unset"):
                display = _join_rel(part_path, os.fsdecode(file_b))
                val = val_b.decode("utf-8", errors="replace")
                raise Unsupported(f"content filter {val!r} on {display}")

        empty_tree = git(
            ["--no-optional-locks", "hash-object", "-t", "tree", os.devnull],
            part_worktree.root,
        ).decode("ascii").strip()
        info_attrs_raw = git(
            [
                "--no-optional-locks",
                f"--attr-source={empty_tree}",
                "-c",
                f"core.attributesFile={os.devnull}",
                "-c",
                "core.fsmonitor=false",
                "check-attr",
                "-z",
                "--stdin",
                "text",
                "eol",
                "crlf",
                "ident",
                "working-tree-encoding",
                "filter",
            ],
            part_worktree.root,
            env={"GIT_ATTR_NOSYSTEM": "1"},
            input=all_files_raw,
        )
        info_tokens = info_attrs_raw.split(b"\x00")
        if info_tokens and info_tokens[-1] == b"":
            info_tokens.pop()
        for idx in range(0, len(info_tokens) - 2, 3):
            file_b = info_tokens[idx]
            attr_b = info_tokens[idx + 1]
            val_b = info_tokens[idx + 2]
            if val_b not in (b"unspecified", b"unset"):
                display = _join_rel(part_path, os.fsdecode(file_b))
                attr = attr_b.decode("utf-8", errors="replace")
                val = val_b.decode("utf-8", errors="replace")
                raise Unsupported(f"git info/attributes sets {attr}={val!r} on {display}")

    children: list[tuple[str, _PreparedPart]] = []
    absent: list[str] = []
    for rel_b in sorted(real_gitlinks):
        rel_str = os.fsdecode(rel_b)
        full_rel = _join_rel(part_path, rel_str)
        cur = part_worktree.root
        for comp in Path(rel_str).parts:
            cur = cur / comp
            if os.path.islink(cur):
                raise Unsupported(f"submodule path {full_rel} traverses a symlink")
        sub_dir = part_worktree.root / rel_str
        if not os.path.lexists(sub_dir / ".git"):
            absent.append(full_rel)
            continue
        sub_wt = find(sub_dir)
        if sub_wt is None or sub_wt.root != (part_worktree.root / rel_str):
            absent.append(full_rel)
            continue
        prepared_child = _prepare_part(sub_wt, full_rel, untracked)
        children.append((rel_str, prepared_child))
        absent.extend(prepared_child.absent)

    return _PreparedPart(
        path=part_path,
        worktree=part_worktree,
        head=head,
        head_tree=head_tree,
        head_files=head_files,
        real_gitlinks=real_gitlinks,
        real_files=real_files,
        children=children,
        absent=absent,
    )


def _behind_symlink(root: Path, directory: str, known: dict[str, bool]) -> bool:
    """Whether the way to `directory` goes through a symlink: for git the tracked files behind it are deleted."""
    if not directory:
        return False
    if directory not in known:
        parent = os.path.dirname(directory)
        known[directory] = _behind_symlink(root, parent, known) or os.path.islink(root / directory)
    return known[directory]


def _build_part(prepared: _PreparedPart, store: Path) -> list[Part]:
    child_commits: list[tuple[str, str]] = []
    descendant_parts: list[Part] = []
    for child_rel, child_prepared in prepared.children:
        sub_parts = _build_part(child_prepared, store)
        child_commits.append((child_rel, sub_parts[0].commit))
        descendant_parts.extend(sub_parts)

    part_dir = _part_dir(store, prepared.path)
    index_file = part_dir / "index"
    objects_dir = part_dir / "objects"
    objects_dir.mkdir(parents=True, exist_ok=True)
    for stale in (index_file, part_dir / "index.lock"):
        try:
            stale.unlink()
        except FileNotFoundError:
            pass

    empty_tree = git(
        ["--no-optional-locks", "hash-object", "-t", "tree", os.devnull],
        prepared.worktree.root,
    ).decode("ascii").strip()

    part_env = {
        "GIT_ATTR_NOSYSTEM": "1",
        "GIT_INDEX_FILE": str(index_file),
        "GIT_OBJECT_DIRECTORY": str(objects_dir),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": _alt_object_dir(
            prepared.worktree.common_dir / "objects"
        ),
    }
    base_args = [
        f"--attr-source={empty_tree}",
        "-c", f"core.attributesFile={os.devnull}",
        "-c", "core.autocrlf=false",
        "-c", "core.fsmonitor=false",
        "-c", "core.splitIndex=false",
        "-c", "submodule.recurse=false",
        "-c", "commit.gpgsign=false",
    ]

    git([*base_args, "read-tree", "--empty"], prepared.worktree.root, env=part_env)
    git([*base_args, "add", "-A"], prepared.worktree.root, env=part_env)

    temp_index_raw = git(
        [*base_args, "ls-files", "-s", "-z"],
        prepared.worktree.root,
        env=part_env,
    )
    temp_gitlinks, temp_files = _parse_index_entries(temp_index_raw)
    temp_file_set = set(temp_files)
    for rel_b in sorted(temp_gitlinks):
        if rel_b not in prepared.real_gitlinks:
            display = _join_rel(prepared.path, os.fsdecode(rel_b))
            raise Unsupported(f"embedded git repository at {display}")

    existing_real_files: list[bytes] = []
    known_links: dict[str, bool] = {}
    for rel_b in prepared.real_files:
        rel = os.fsdecode(rel_b)
        if _behind_symlink(prepared.worktree.root, os.path.dirname(rel), known_links):
            continue
        try:
            st = os.lstat(prepared.worktree.root / rel)
        except OSError:
            continue
        if not stat.S_ISDIR(st.st_mode):
            existing_real_files.append(rel_b)

    where = prepared.path or str(prepared.worktree.root)
    real_file_set = set(prepared.real_files)
    staged_added_list: list[str] = []
    for rel_b in existing_real_files:
        if rel_b not in prepared.head_files and rel_b not in prepared.real_gitlinks:
            try:
                staged_added_list.append(rel_b.decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise Unsupported(f"non-UTF-8 staged path in {where}") from exc
    staged_removed_list: list[str] = []
    for rel_b in prepared.head_files:
        if (
            rel_b not in real_file_set
            and rel_b not in prepared.real_gitlinks
            and rel_b in temp_file_set
        ):
            try:
                staged_removed_list.append(rel_b.decode("utf-8"))
            except UnicodeDecodeError as exc:
                raise Unsupported(f"non-UTF-8 staged path in {where}") from exc
    staged_added = tuple(sorted(staged_added_list))
    staged_removed = tuple(sorted(staged_removed_list))

    if existing_real_files:
        git(
            [*base_args, "update-index", "--add", "--remove", "-z", "--stdin"],
            prepared.worktree.root,
            env=part_env,
            input=b"\x00".join(existing_real_files) + b"\x00",
        )

    child_commit_by_rel = dict(child_commits)
    for rel_b in sorted(prepared.real_gitlinks):
        rel_str = os.fsdecode(rel_b)
        oid = child_commit_by_rel.get(rel_str, prepared.real_gitlinks[rel_b])
        git(
            [
                *base_args,
                "update-index",
                "--add",
                "--replace",  # stray files in the directory of an uninitialized submodule are not sent
                "--cacheinfo",
                "160000",
                oid,
                rel_str,
            ],
            prepared.worktree.root,
            env=part_env,
        )

    tree_oid = git(
        [*base_args, "write-tree"],
        prepared.worktree.root,
        env=part_env,
    ).decode("ascii").strip()

    if tree_oid == prepared.head_tree:
        commit_oid = prepared.head
    else:
        commit_env = dict(part_env)
        commit_env.update(_SNAPSHOT_IDENTITY)
        commit_oid = git(
            [*base_args, "commit-tree", tree_oid, "-p", prepared.head, "-m", "snapshot"],
            prepared.worktree.root,
            env=commit_env,
        ).decode("ascii").strip()

    part = Part(
        path=prepared.path,
        commit=commit_oid,
        head=prepared.head,
        source=prepared.worktree.root,
        staged_added=staged_added,
        staged_removed=staged_removed,
    )
    return [part, *descendant_parts]


def take(worktree: Worktree, store: Path) -> Snapshot:
    untracked = _UntrackedStats()
    prepared = _prepare_part(worktree, "", untracked)
    parts = _build_part(prepared, store)
    return Snapshot(parts=tuple(parts), absent=tuple(prepared.absent))


def push(
    part: Part,
    store: Path,
    url: str,
    tree: str,
    *,
    ssh: Sequence[str] = ("ssh",),
    timeout: float,
) -> None:
    wt = find(part.source)
    if wt is None or wt.root != part.source.resolve():
        raise GitError(f"not a git worktree: {part.source}")

    part_dir = _part_dir(store, part.path)
    objects_dir = part_dir / "objects"
    objects_dir.mkdir(parents=True, exist_ok=True)

    isolated_env: dict[str, str] = {
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
    }
    obj_env: dict[str, str] = {
        **isolated_env,
        "GIT_OBJECT_DIRECTORY": str(objects_dir),
        "GIT_ALTERNATE_OBJECT_DIRECTORIES": _alt_object_dir(wt.common_dir / "objects"),
    }
    push_env: dict[str, str] = dict(obj_env)
    if ssh:
        push_env["GIT_SSH_COMMAND"] = shlex.join(ssh)

    deadline = time.monotonic() + max(0.0, timeout)

    def _remaining() -> float:
        return max(0.0, deadline - time.monotonic())

    with tempfile.TemporaryDirectory(prefix="push-", dir=part_dir) as push_tmp:
        push_dir = Path(push_tmp)
        git(
            [
                "-c", "init.templateDir=",
                "-c", f"core.hooksPath={os.devnull}",
                "init",
                "--bare",
                "-q",
                str(push_dir),
            ],
            push_dir,
            env=isolated_env,
            timeout=_remaining(),
        )

        tags_raw = git(
            [
                "--no-optional-locks",
                "for-each-ref",
                "--format=%(refname)%00%(objectname)%00",
                "refs/tags",
            ],
            part.source,
            env=isolated_env,
            timeout=_remaining(),
        )
        if tags_raw:
            update_records: list[bytes] = []
            for entry in tags_raw.split(b"\x00\n"):
                if not entry:
                    continue
                refname_b, oid_b = entry.split(b"\x00", 1)
                update_records.append(b"create " + refname_b + b"\x00" + oid_b + b"\x00")
            if update_records:
                git(
                    [f"--git-dir={push_dir}", "update-ref", "--stdin", "-z"],
                    push_dir,
                    env=obj_env,
                    input=b"".join(update_records),
                    timeout=_remaining(),
                )

        protocol_args = (
            ["-c", "protocol.allow=never", "-c", "protocol.file.allow=always"]
            if os.path.isabs(url)
            else ["-c", "protocol.allow=never", "-c", "protocol.ssh.allow=always"]
        )
        push_args = [
            f"--git-dir={push_dir}",
            "--no-optional-locks",
            *protocol_args,
            "-c", "submodule.recurse=false",
            "-c", "core.fsmonitor=false",
            "-c", "push.gpgSign=false",
            "push",
            "-q",
            "--force",
            "--prune",
            "--no-verify",
            "--no-signed",
            "--recurse-submodules=no",
            url,
            f"+{part.commit}:refs/snapshots/{tree}",
            "+refs/tags/*:refs/tags/*",
        ]
        for attempt in range(len(_PUSH_RETRY_BACKOFFS) + 1):
            call_timeout = _remaining()
            try:
                git(
                    push_args,
                    push_dir,
                    env=push_env,
                    timeout=call_timeout,
                )
                return
            except GitError as exc:
                msg = str(exc).lower()
                is_race = any(marker in msg for marker in _REF_RACE_MARKERS)
                if attempt >= len(_PUSH_RETRY_BACKOFFS) or not is_race:
                    raise
                left = deadline - time.monotonic()
                if left <= 0:
                    raise
                time.sleep(min(_PUSH_RETRY_BACKOFFS[attempt], left))
                if deadline - time.monotonic() <= 0:
                    raise
