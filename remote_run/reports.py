from __future__ import annotations

import os
import re
import stat
import tarfile
import time
import zlib
from pathlib import Path
from typing import BinaryIO, Sequence

from remote_run import worktree as worktree_mod
from remote_run.helper import FileLock, rmtree_writable
from remote_run.worktree import Worktree

_ASIDE_MAX_AGE_SECONDS = 7 * 86400


class ReportError(Exception):
    pass


def _assert_strictly_inside(path: Path, base: Path) -> None:
    abs_base = os.path.abspath(base)
    abs_path = os.path.abspath(path)
    if not abs_base or abs_base == os.path.sep:
        raise ReportError(f"unsafe base directory: {base}")
    try:
        common = os.path.commonpath([abs_base, abs_path])
    except ValueError as exc:
        raise ReportError(f"path {path} escapes {base}") from exc
    if common != abs_base or abs_path == abs_base:
        raise ReportError(f"path {path} is not inside {base}")

    real_base = os.path.realpath(abs_base)
    if os.path.islink(abs_path):
        parent_real = os.path.realpath(os.path.dirname(abs_path))
        if os.path.commonpath([real_base, parent_real]) != real_base:
            raise ReportError(f"symlink {path} escapes {base}")
    else:
        real_path = os.path.realpath(abs_path)
        if os.path.commonpath([real_base, real_path]) != real_base or real_path == real_base:
            raise ReportError(f"resolved path {path} escapes {base}")


def _rmtree_force(path: Path, *, within: Path) -> None:
    _assert_strictly_inside(path, within)
    if not os.path.lexists(path):
        return
    if os.path.islink(path) or not os.path.isdir(path):
        os.unlink(path)
        return

    rmtree_writable(str(path), str(within))


def _cleanup_old_aside(aside: Path, now: float) -> None:
    reports_root = aside.parent
    try:
        root_st = os.lstat(reports_root)
    except OSError:
        return
    if stat.S_ISLNK(root_st.st_mode) or not stat.S_ISDIR(root_st.st_mode):
        return
    try:
        entries = list(os.scandir(reports_root))
    except OSError:
        return
    for entry in entries:
        if entry.name == aside.name:
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        if now - st.st_mtime > _ASIDE_MAX_AGE_SECONDS:
            try:
                _rmtree_force(Path(entry.path), within=reports_root)
            except (OSError, ReportError):
                pass


def _validate_dirs(dirs: Sequence[str]) -> list[tuple[str, tuple[str, ...]]]:
    result: list[tuple[str, tuple[str, ...]]] = []
    seen: set[tuple[str, ...]] = set()
    for raw in dirs:
        if not isinstance(raw, str) or "\x00" in raw or "\\" in raw:
            raise ReportError(f"invalid report directory: {raw!r}")
        if raw.startswith("/"):
            raise ReportError(f"report directory must be relative: {raw!r}")
        stripped = raw.rstrip("/")
        if not stripped:
            raise ReportError(f"empty report directory: {raw!r}")
        comps = tuple(stripped.split("/"))
        if any(comp in ("", ".", "..", ".git") for comp in comps):
            raise ReportError(f"unsafe report directory: {raw!r}")
        if comps in seen:
            continue
        seen.add(comps)
        result.append(("/".join(comps), comps))

    for idx, (rel_a, comps_a) in enumerate(result):
        for jdx, (rel_b, comps_b) in enumerate(result):
            if idx != jdx and len(comps_a) < len(comps_b) and comps_b[: len(comps_a)] == comps_a:
                raise ReportError(f"overlapping report directories: {rel_a!r} and {rel_b!r}")
    return result


def _is_git_ignored(cwd: Path, rel_paths: Sequence[str]) -> bool:
    payload = ("\x00".join(rel_paths) + "\x00").encode("utf-8", errors="surrogateescape")
    try:
        out = worktree_mod.git(["check-ignore", "-z", "--stdin"], cwd, input=payload)
    except worktree_mod.GitError:
        return False
    matched = {item for item in os.fsdecode(out).split("\x00") if item}
    return all(path in matched for path in rel_paths)


def _is_safe_worktree_target(
    root: Path,
    comps: tuple[str, ...],
    staging_name: str,
    backup_name: str,
) -> bool:
    cur = root
    for comp in comps[:-1]:
        cur = cur / comp
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            continue
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False

    parent = cur
    target = parent / comps[-1]
    try:
        st = os.lstat(target)
    except FileNotFoundError:
        pass
    except OSError:
        return False
    else:
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            return False

    try:
        resolved_target = target.resolve()
        if resolved_target == root or not resolved_target.is_relative_to(root):
            return False
    except OSError:
        return False

    check_cwd = parent
    while check_cwd != root:
        try:
            cst = os.lstat(check_cwd)
        except FileNotFoundError:
            check_cwd = check_cwd.parent
            continue
        except OSError:
            return False
        if stat.S_ISLNK(cst.st_mode) or not stat.S_ISDIR(cst.st_mode):
            return False
        break

    staging = parent / staging_name
    backup = parent / backup_name
    try:
        rel_target = target.relative_to(check_cwd).as_posix() + "/"
        rel_staging = staging.relative_to(check_cwd).as_posix() + "/"
        rel_backup = backup.relative_to(check_cwd).as_posix() + "/"
    except ValueError:
        return False

    return _is_git_ignored(check_cwd, (rel_target, rel_staging, rel_backup))


def _parse_member_comps(raw_name: str) -> tuple[str, ...] | None:
    if not isinstance(raw_name, str) or "\x00" in raw_name or "\\" in raw_name:
        return None
    if raw_name.startswith("/"):
        return None
    name = raw_name
    while name.startswith("./"):
        name = name[2:]
    name = name.rstrip("/")
    if not name:
        return None
    comps = tuple(name.split("/"))
    if any(comp in ("", ".", "..", ".git") for comp in comps):
        return None
    return comps


def _ensure_parent_dirs(
    base: Path,
    parts: tuple[str, ...],
    created: list[Path],
    *,
    mode: int = 0o755,
) -> Path:
    cur = base
    for part in parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            os.mkdir(cur, mode)
            created.append(cur)
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            raise ReportError(f"cannot create directory over non-directory: {cur}")
    return cur


def _cleanup_stale_worktree_dirs(
    parent: Path,
    leaf: str,
    keep_names: set[str],
    root: Path,
) -> None:
    try:
        parent_st = os.lstat(parent)
    except OSError:
        return
    if stat.S_ISLNK(parent_st.st_mode) or not stat.S_ISDIR(parent_st.st_mode):
        return
    pattern = re.compile(
        rf"^\.{re.escape(leaf)}\.remote-run-\d+-[0-9a-f]{{8}}(-old)?\Z"
    )
    try:
        entries = list(os.scandir(parent))
    except OSError:
        return
    for entry in entries:
        if entry.name in keep_names or not pattern.fullmatch(entry.name):
            continue
        try:
            st = entry.stat(follow_symlinks=False)
        except OSError:
            continue
        if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
            continue
        candidate = Path(entry.path)
        try:
            _assert_strictly_inside(candidate, root)
            _rmtree_force(candidate, within=root)
        except (OSError, ReportError):
            pass


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    written = 0
    while written < len(view):
        count = os.write(fd, view[written:])
        if count <= 0:
            raise OSError("short write")
        written += count


def receive(
    stream: BinaryIO,
    dirs: Sequence[str],
    worktree: Worktree,
    lock: FileLock,
    aside: Path,
    *,
    copied_out: list[str] | None = None,
) -> list[str]:
    _cleanup_old_aside(aside, time.time())

    validated = _validate_dirs(dirs)
    if not validated:
        return []

    root = worktree.root.resolve()
    run_id = f"{os.getpid()}-{os.urandom(4).hex()}"

    lock_held = False
    try:
        lock_held = lock.acquire(shared=False, wait=0)
    except OSError:
        lock_held = False

    safe_targets: dict[str, tuple[tuple[str, ...], Path, Path, Path]] = {}
    unsafe_targets: dict[str, tuple[tuple[str, ...], Path]] = {}

    try:
        for rel, comps in validated:
            leaf = comps[-1]
            staging_name = f".{leaf}.remote-run-{run_id}"
            backup_name = f".{leaf}.remote-run-{run_id}-old"
            if lock_held and _is_safe_worktree_target(root, comps, staging_name, backup_name):
                parent = root.joinpath(*comps[:-1]) if len(comps) > 1 else root
                _cleanup_stale_worktree_dirs(
                    parent, leaf, {staging_name, backup_name}, root
                )
                safe_targets[rel] = (
                    comps,
                    parent / leaf,
                    parent / staging_name,
                    parent / backup_name,
                )
            else:
                unsafe_targets[rel] = (comps, aside.joinpath(*comps))

        created_parents: list[Path] = []
        created_aside_root = False
        created_stages: dict[str, tuple[Path, Path]] = {}
        populated: set[str] = set()
        open_flags = os.O_CREAT | os.O_EXCL | os.O_WRONLY | getattr(os, "O_NOFOLLOW", 0) | os.O_CLOEXEC

        def _ensure_stage(rel: str) -> Path:
            nonlocal created_aside_root
            if rel in created_stages:
                return created_stages[rel][0]
            if rel in safe_targets:
                comps, _target, stage_dir, _backup = safe_targets[rel]
                _ensure_parent_dirs(root, comps[:-1], created_parents, mode=0o755)
                os.mkdir(stage_dir, 0o755)
                created_stages[rel] = (stage_dir, root)
                return stage_dir
            comps, stage_dir = unsafe_targets[rel]
            os.makedirs(aside.parent, mode=0o700, exist_ok=True)
            if not os.path.lexists(aside):
                os.mkdir(aside, 0o700)
                created_aside_root = True
            else:
                ast = os.lstat(aside)
                if stat.S_ISLNK(ast.st_mode) or not stat.S_ISDIR(ast.st_mode):
                    raise ReportError(f"unsafe aside directory: {aside}")
            _ensure_parent_dirs(aside, comps[:-1], created_parents, mode=0o700)
            os.mkdir(stage_dir, 0o700)
            created_stages[rel] = (stage_dir, aside)
            return stage_dir

        def _rollback() -> None:
            for stage_dir, within in list(created_stages.values()):
                if os.path.lexists(stage_dir):
                    try:
                        _rmtree_force(stage_dir, within=within)
                    except (OSError, ReportError):
                        pass
            created_stages.clear()
            for pdir in reversed(created_parents):
                try:
                    os.rmdir(pdir)
                except OSError:
                    pass
            created_parents.clear()
            if created_aside_root:
                try:
                    os.rmdir(aside)
                except OSError:
                    pass

        try:
            with tarfile.open(fileobj=stream, mode="r|*") as tar:
                for member in tar:
                    if not (member.isreg() or member.isdir()):
                        continue
                    if member.issym() or member.islnk():
                        continue
                    comps = _parse_member_comps(member.name)
                    if comps is None:
                        continue

                    matched_rel: str | None = None
                    matched_prefix_len = 0
                    for rel, d_comps in validated:
                        if len(comps) >= len(d_comps) and comps[: len(d_comps)] == d_comps:
                            matched_rel = rel
                            matched_prefix_len = len(d_comps)
                            break
                    if matched_rel is None:
                        continue

                    rel_tail = comps[matched_prefix_len:]
                    if not rel_tail:
                        if member.isdir():
                            _ensure_stage(matched_rel)
                            populated.add(matched_rel)
                        continue

                    stage_dir = _ensure_stage(matched_rel)
                    populated.add(matched_rel)

                    if member.isdir():
                        dir_mode = (member.mode & 0o755) | 0o700
                        _ensure_parent_dirs(stage_dir, rel_tail, [], mode=dir_mode)
                        continue

                    parent_dir = _ensure_parent_dirs(stage_dir, rel_tail[:-1], [], mode=0o755)
                    dest = parent_dir / rel_tail[-1]
                    _assert_strictly_inside(dest, stage_dir)

                    src = tar.extractfile(member)
                    if src is None:
                        raise ReportError(f"cannot read archive member: {member.name!r}")

                    file_mode = (member.mode & 0o755) | 0o600
                    try:
                        fd = os.open(dest, open_flags, file_mode)
                    except FileExistsError:
                        st = os.lstat(dest)
                        if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
                            raise ReportError(f"cannot replace non-file entry: {member.name!r}")
                        os.unlink(dest)
                        fd = os.open(dest, open_flags, file_mode)

                    total_written = 0
                    try:
                        with src:
                            while True:
                                chunk = src.read(65536)
                                if not chunk:
                                    break
                                _write_all(fd, chunk)
                                total_written += len(chunk)
                    finally:
                        os.close(fd)

                    if total_written != member.size:
                        raise ReportError("truncated report archive")

            # Drain any trailing tar padding or framing EOF before committing swaps
            while stream.read(65536):
                pass
        except (tarfile.TarError, EOFError, zlib.error, OSError) as exc:
            _rollback()
            raise ReportError(str(exc) or "corrupt report archive") from exc
        except BaseException:
            _rollback()
            raise

        # All archive data received cleanly: atomically swap each populated safe target
        swapped: set[str] = set()
        def _cleanup_unswapped() -> None:
            for rel, (stage_dir, within) in list(created_stages.items()):
                if rel not in swapped and os.path.lexists(stage_dir):
                    try:
                        _rmtree_force(stage_dir, within=within)
                    except (OSError, ReportError):
                        pass
            created_stages.clear()
            for pdir in reversed(created_parents):
                try:
                    os.rmdir(pdir)
                except OSError:
                    pass
            created_parents.clear()
            if created_aside_root:
                try:
                    os.rmdir(aside)
                except OSError:
                    pass

        try:
            for rel, (_comps, target, stage_dir, backup) in safe_targets.items():
                if rel not in populated:
                    continue
                had_existing = os.path.lexists(target)
                moved_existing = False
                if had_existing:
                    st = os.lstat(target)
                    if stat.S_ISLNK(st.st_mode) or not stat.S_ISDIR(st.st_mode):
                        raise ReportError(f"report target changed unexpectedly: {rel}")
                    os.rename(target, backup)
                    moved_existing = True
                try:
                    os.rename(stage_dir, target)
                except BaseException:
                    if moved_existing:
                        try:
                            os.rename(backup, target)
                        except OSError:
                            pass
                    raise
                swapped.add(rel)
                created_stages.pop(rel, None)
                if moved_existing:
                    try:
                        _rmtree_force(backup, within=root)
                    except (OSError, ReportError):
                        pass
        except OSError as exc:
            _cleanup_unswapped()
            raise ReportError(f"could not place reports: {exc}") from exc
        except BaseException:
            _cleanup_unswapped()
            raise
        finally:
            if copied_out is not None:
                copied_out.extend(rel for rel, _comps in validated if rel in swapped)

        return [rel for rel, _comps in validated if rel in unsafe_targets and rel in populated]
    finally:
        if lock_held:
            lock.release()
