from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from remote_run import helper, snapshot, worktree
from remote_run.helper import (
    FileLock,
    Store,
    NotStarted,
    lay_out,
    make_room,
    probe,
    remember,
    reserve,
)
from tests.remote_fakes import REPO_ROOT, Sandbox

NOW = 1_800_000_000.0


def _init_sub_origin(box: Sandbox, path: Path, files: dict[str, str]) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    box.git("init", "-q", cwd=path)
    box.git("config", "user.name", "Test", cwd=path)
    box.git("config", "user.email", "test@example.com", cwd=path)
    box.git("config", "commit.gpgsign", "false", cwd=path)
    for rel, text in files.items():
        dest = path / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        dest.write_text(text, encoding="utf-8")
    box.git("add", "-A", cwd=path)
    box.git("commit", "-qm", "sub base", cwd=path)
    return path


class TreeTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)

        there_bin = self.box.there / "bin"
        env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.box.there),
                "PATH": f"{there_bin}{os.pathsep}{os.environ.get('PATH', '')}",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self._held_locks: list[FileLock] = []
        self.addCleanup(self._release_locks)

        self.remote_root = self.box.there / "cache"
        self.snap_store = self.box.here / "snap-store"
        self.keep: tuple[str, ...] = ("build", ".gradle", ".kotlin", "target")

        wt = worktree.find(self.box.repo)
        assert wt is not None
        self.repo_slug, self.tree_slug = worktree.names(wt)
        self._current_store = Store(str(self.remote_root), self.repo_slug, self.tree_slug)
        self.tree = Path(self._current_store.tree_dir)

    def _release_locks(self) -> None:
        for lock in reversed(self._held_locks):
            try:
                lock.release()
            except OSError:
                pass
        self._held_locks.clear()

    def _hold(self, locks: list[FileLock]) -> list[FileLock]:
        self._held_locks.extend(locks)
        return locks

    def store(self, tree: str, *, repo: str | None = None) -> Store:
        return Store(str(self.remote_root), self.repo_slug if repo is None else repo, tree)

    def unit(self, name: str) -> Path:
        path = self.box.there / "units" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def lock_file(self, tree: str) -> Path:
        path = self.remote_root / "locks" / f"tree-{self.repo_slug}-{tree}.lock"
        path.parent.mkdir(parents=True, exist_ok=True)
        return path

    def _add_submodule_lib(self) -> Path:
        origin = _init_sub_origin(
            self.box,
            self.box.there / "lib-origin",
            {"sub.txt": "base\n"},
        )
        self.box.git(
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(origin),
            "lib",
        )
        self.box.git("commit", "-qm", "add lib")
        return origin

    def transfer(self, *, keep: tuple[str, ...] | None = None) -> str | None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        repo_slug, tree_slug = worktree.names(wt)
        self.repo_slug, self.tree_slug = repo_slug, tree_slug
        st = Store(str(self.remote_root), repo_slug, tree_slug)
        self._current_store = st
        self.tree = Path(st.tree_dir)

        snap = snapshot.take(wt, self.snap_store)
        part_dicts: list[dict[str, object]] = []
        for part in snap.parts:
            bare_path = st.bare(part.path)
            snapshot.push(part, self.snap_store, bare_path, tree_slug, timeout=20)
            part_dicts.append(
                {
                    "path": part.path,
                    "commit": part.commit,
                    "head": part.head,
                    "staged_added": list(part.staged_added),
                    "staged_removed": list(part.staged_removed),
                }
            )
        return lay_out(st, part_dicts, snap.absent, self.keep if keep is None else keep)

    def files(
        self,
        root: Path,
        *,
        skip: str | tuple[str, ...] = ("build",),
    ) -> dict[str, bytes]:
        skip_names = {skip} if isinstance(skip, str) else set(skip)
        skip_names.add(".git")
        result: dict[str, bytes] = {}
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            dirnames[:] = sorted(d for d in dirnames if d not in skip_names)
            for fname in sorted(filenames):
                if fname in skip_names:
                    continue
                full = Path(dirpath) / fname
                rel = full.relative_to(root).as_posix()
                if full.is_symlink():
                    result[rel] = os.readlink(full).encode("utf-8")
                else:
                    result[rel] = full.read_bytes()
        return result

    def nothing(self) -> None:
        pass

    def only_a_new_file(self) -> None:
        self.box.write("brand-new.txt", "hello\n")

    def edits_deletion_crlf_and_dirty_submodule(self) -> None:
        new_file = self.box.repo / "brand-new.txt"
        if new_file.exists():
            new_file.unlink()
        self.box.write("tracked.txt", "original\n")
        self.box.write("gone.txt", "bye\n")
        self.box.write("crlf.txt", "one\r\ntwo\r\n")
        self.box.git("add", "tracked.txt", "gone.txt", "crlf.txt")
        self.box.git("commit", "-qm", "add base files")
        self._add_submodule_lib()

        self.box.write("tracked.txt", "edited\n")
        (self.box.repo / "gone.txt").unlink()
        self.box.write("crlf.txt", "three\r\nfour\r\n")
        self.box.write("extra-crlf.txt", "five\r\nsix\r\n")
        (self.box.repo / "lib" / "sub.txt").write_text("dirty\n", encoding="utf-8")
        (self.box.repo / "lib" / "extra.txt").write_text("sub-new\n", encoding="utf-8")

    def line_endings_against_gitattributes(self) -> None:
        self.box.write(".gitattributes", "* text=auto\n*.bat text eol=crlf\n")
        self.box.git("add", ".gitattributes")
        self.box.git("commit", "-qm", "attributes")
        self.box.write("new-crlf.txt", "seven\r\neight\r\n")
        self.box.write("new-lf.bat", "nine\nten\n")

    def leave_traces(self) -> None:
        self.box.write(".gitignore", "build/\n*.tmp\n")
        self.box.git("add", ".gitignore")
        self.box.git("commit", "-qm", "ignore tmp")
        self.transfer()

        # Edited tracked file in remote tree
        (self.tree / "gradlew").write_text("corrupted\n", encoding="utf-8")
        # Ignored stale file in remote tree
        (self.tree / "stale.tmp").write_text("stale\n", encoding="utf-8")
        # Nested git repository in remote tree
        nested = self.tree / "nested-repo"
        nested.mkdir(parents=True, exist_ok=True)
        self.box.git("init", "-q", cwd=nested)
        (nested / "inside.txt").write_text("nested\n", encoding="utf-8")
        # Build cache that must stay
        (self.tree / "build").mkdir(parents=True, exist_ok=True)
        (self.tree / "build" / "cache").write_text("cached\n", encoding="utf-8")

    def repository_above(self) -> Path:
        above = self.box.there / "above"
        above.mkdir(parents=True, exist_ok=True)
        self.box.git("init", "-q", cwd=above)
        self.box.git("config", "user.name", "Test", cwd=above)
        self.box.git("config", "user.email", "test@example.com", cwd=above)
        self.box.git("config", "commit.gpgsign", "false", cwd=above)
        (above / "keep.txt").write_text("base\n", encoding="utf-8")
        self.box.git("add", "keep.txt", cwd=above)
        self.box.git("commit", "-qm", "above base", cwd=above)
        (above / "keep.txt").write_text("edited-above\n", encoding="utf-8")
        (above / "untracked-above.txt").write_text("new-above\n", encoding="utf-8")
        self.remote_root = above / "cache"
        return above

    def assert_reserve(self, tree: str, word: str | None) -> None:
        if word is None:
            self._hold(reserve(self.store(tree), 2, f"u-{tree}", 0))
            return
        with self.assertRaisesRegex(NotStarted, word):
            reserve(self.store(tree), 2, f"u-{tree}", 0)

    def _populate_room_fixture(self) -> None:
        ages = {"8d": 8 * 86400, "2d": 2 * 86400, "1d": 1 * 86400, "current": 0}
        wt = worktree.find(self.box.repo)
        assert wt is not None
        snap = snapshot.take(wt, self.snap_store)
        for name, age in ages.items():
            st = self.store(name)
            bare_path = st.bare("")
            snapshot.push(snap.parts[0], self.snap_store, bare_path, name, timeout=20)
            Path(st.tree_dir).mkdir(parents=True, exist_ok=True)
            (Path(st.tree_dir) / "data.bin").write_bytes(b"x" * 4096)
            remember(st, str(self.box.repo), NOW - age)
            # Ensure lock file exists for every folder
            lock_p = self.lock_file(name)
            lock_p.touch()

        # Lock "2d" so it is busy
        busy = FileLock(str(self.lock_file("2d")))
        self.assertTrue(busy.acquire(wait=0))
        self._hold([busy])

    def folders(self, *, repo: str | None = None) -> list[str]:
        trees_dir = self.remote_root / (self.repo_slug if repo is None else repo) / "trees"
        if not trees_dir.exists():
            return []
        return sorted(p.name for p in trees_dir.iterdir() if p.is_dir())

    def snapshot_refs(self, *, repo: str | None = None, part: str = "") -> list[str]:
        st = self.store("current", repo=repo)
        bare_path = Path(st.bare(part))
        out = self.box.git("for-each-ref", "--format=%(refname)", "refs/snapshots/", cwd=bare_path)
        prefix = "refs/snapshots/"
        return sorted(
            line[len(prefix) :] for line in out.splitlines() if line.startswith(prefix)
        )

    # --- 9 required tests from the brief ---

    def test_status_and_version_are_the_same_as_here(self) -> None:
        for prepare in (
            self.nothing,
            self.only_a_new_file,
            self.edits_deletion_crlf_and_dirty_submodule,
            self.line_endings_against_gitattributes,
        ):
            with self.subTest(state=prepare.__name__):
                prepare()
                self.transfer()
                self.assertEqual(self.files(self.tree), self.files(self.box.repo))
                for command in (
                    ["status", "--porcelain"],
                    ["describe", "--tags", "--dirty"],
                    ["rev-parse", "HEAD"],
                ):
                    self.assertEqual(
                        self.box.git(*command, cwd=self.tree),
                        self.box.git(*command),
                    )
                if (self.box.repo / "lib").is_dir():
                    self.assertEqual(
                        self.box.git("status", "--porcelain", cwd=self.tree / "lib"),
                        self.box.git("status", "--porcelain", cwd=self.box.repo / "lib"),
                    )

    def test_leftovers_go_and_caches_stay(self) -> None:
        self.transfer()
        self.leave_traces()
        self.transfer()
        self.assertEqual(self.files(self.tree), self.files(self.box.repo))
        self.assertTrue((self.tree / "build/cache").exists())

    def test_file_unchanged_between_runs_keeps_its_time(self) -> None:
        self.box.write("a", "edited")
        self.transfer()
        before = (self.tree / "a").stat().st_mtime_ns
        time.sleep(0.02)
        self.box.write("b", "edited")
        self.transfer()
        self.assertEqual((self.tree / "a").stat().st_mtime_ns, before)

    def test_interrupted_transfer_heals_itself(self) -> None:
        self.transfer()
        (self.tree / "build").mkdir(exist_ok=True)
        (self.tree / "build/cache").touch()
        (self.tree / ".git/index.lock").touch()
        self.assertIsNone(self.transfer())
        self.assertTrue((self.tree / "build/cache").exists())
        (self.tree / ".git/HEAD").unlink()
        self.assertIsNotNone(self.transfer())
        self.assertEqual(self.files(self.tree), self.files(self.box.repo))

    def test_damaged_folder_never_reaches_a_repository_above(self) -> None:
        above = self.repository_above()
        before = self.files(above, skip="cache")
        self.transfer()
        (self.tree / ".git/HEAD").unlink()
        self.transfer()
        self.assertEqual(self.files(above, skip="cache"), before)

    def test_submodule_dropped_here_disappears_there(self) -> None:
        self._add_submodule_lib()
        self.transfer()
        self.assertTrue((self.tree / "lib" / "sub.txt").exists())
        self.box.git("submodule", "deinit", "-f", "lib")
        self.transfer()
        self.assertEqual(os.listdir(self.tree / "lib"), [])

    def test_one_worktree_one_run(self) -> None:
        self._hold(reserve(self.store("a"), 2, "u1", 0))
        for tree, word in (("a", "worktree"), ("b", None), ("c", "slot")):
            with self.subTest(tree=tree):
                self.assert_reserve(tree, word)

    def test_waits_until_the_previous_service_is_gone(self) -> None:
        self.unit("old").touch()
        self.lock_file("a").write_text("old", encoding="utf-8")
        with self.assertRaisesRegex(NotStarted, "previous run"):
            reserve(self.store("a"), 1, "new", 0.3)
        # Lock file must still record "old" after refusal
        self.assertEqual(self.lock_file("a").read_text(encoding="utf-8").strip(), "old")
        self.unit("old").unlink()
        locks = self._hold(reserve(self.store("a"), 1, "new", 0.3))
        self.assertEqual(len(locks), 2)
        for lock in locks:
            self.assertEqual(lock.read().strip(), "new")

    def test_old_folders_go_first_and_busy_ones_stay(self) -> None:
        self._populate_room_fixture()
        make_room(self.store("current"), 0, NOW)
        self.assertEqual(self.folders(), ["1d", "2d", "current"])
        self.assertFalse((self.remote_root / self.repo_slug / "trees" / "8d.json").exists())
        self.assertFalse(self.lock_file("8d").exists())

        with self.assertRaisesRegex(NotStarted, "disk"):
            make_room(self.store("current"), 10**18, NOW)
        self.assertEqual(
            (self.folders(), self.snapshot_refs()),
            (["2d", "current"], ["2d", "current"]),
        )
        self.assertFalse((self.remote_root / self.repo_slug / "trees" / "1d.json").exists())
        self.assertFalse(self.lock_file("1d").exists())

    # --- Additional edge-case tests ---

    def test_bare_config_and_idempotency(self) -> None:
        st = self.store("t1")
        root_bare = Path(st.bare(""))
        sub_bare = Path(st.bare("lib"))
        self.assertNotEqual(root_bare, sub_bare)
        self.assertEqual(st.bare(""), str(root_bare))
        for bare in (root_bare, sub_bare):
            self.assertTrue((bare / "HEAD").is_file())
            self.assertEqual(
                self.box.git("config", "--get", "core.hooksPath", cwd=bare).strip(),
                "/dev/null",
            )
            self.assertEqual(
                self.box.git("config", "--get", "receive.autogc", cwd=bare).strip(),
                "false",
            )

    def test_remember_writes_metadata_and_integrates_with_probe(self) -> None:
        self.transfer()
        st = self._current_store
        remember(st, str(self.box.repo), NOW)
        meta_path = self.remote_root / self.repo_slug / "trees" / f"{self.tree_slug}.json"
        self.assertTrue(meta_path.is_file())
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
        self.assertEqual(meta["path"], str(self.box.repo))
        self.assertEqual(meta["used"], NOW)
        self.assertIsInstance(meta["bytes"], int)
        self.assertGreater(meta["bytes"], 0)

        # Visible to probe() as reclaimable for another tree
        other_probe = probe(
            {
                "root": str(self.remote_root),
                "repo": self.repo_slug,
                "tree": "other-tree",
                "slots": 1,
            }
        )
        self.assertAlmostEqual(
            other_probe["reclaimable_gib"],
            meta["bytes"] / float(1024**3),
            places=9,
        )

    def test_reserve_waits_for_slot_unit_and_succeeds_when_it_exits_mid_wait(self) -> None:
        slot_lock = self.remote_root / "locks" / "slot-0.lock"
        slot_lock.parent.mkdir(parents=True, exist_ok=True)
        slot_lock.write_text("prev-slot-unit", encoding="utf-8")
        unit_file = self.unit("prev-slot-unit")
        unit_file.touch()

        def _stop_soon() -> None:
            time.sleep(0.1)
            unit_file.unlink()

        t = threading.Thread(target=_stop_soon)
        t.start()
        try:
            locks = self._hold(reserve(self.store("a"), 1, "u-next", 1.5))
        finally:
            t.join(timeout=2.0)
        self.assertEqual([lk.read().strip() for lk in locks], ["u-next", "u-next"])

    def test_lay_out_raises_not_started_when_rebuild_fails_and_rejects_escape(self) -> None:
        st = self.store("broken")
        st.bare("")
        with self.assertRaises(NotStarted):
            lay_out(
                st,
                [{"path": "", "commit": "0" * 40, "head": "0" * 40}],
                [],
                self.keep,
            )

        outside = self.box.there / "do-not-delete"
        outside.mkdir()
        (outside / "safe.txt").write_text("safe", encoding="utf-8")
        with self.assertRaises(NotStarted):
            lay_out(
                st,
                [{"path": "../escape", "commit": "0" * 40, "head": "0" * 40}],
                [],
                self.keep,
            )
        with self.assertRaises(NotStarted):
            lay_out(
                st,
                [{"path": "", "commit": "0" * 40, "head": "0" * 40}],
                ["../escape"],
                self.keep,
            )
        self.assertTrue((outside / "safe.txt").exists())

    def test_make_room_cleans_across_repos_and_submodule_bares(self) -> None:
        self._add_submodule_lib()
        wt = worktree.find(self.box.repo)
        assert wt is not None
        snap = snapshot.take(wt, self.snap_store)

        other_repo = "other-repo-12345678"
        old_store = self.store("ancient", repo=other_repo)
        for part in snap.parts:
            bare = old_store.bare(part.path)
            snapshot.push(part, self.snap_store, bare, "ancient", timeout=20)
        Path(old_store.tree_dir).mkdir(parents=True, exist_ok=True)
        (Path(old_store.tree_dir) / "f").write_text("old", encoding="utf-8")
        remember(old_store, "/some/other/repo", NOW - 9 * 86400)

        make_room(self.store("current"), 0, NOW)
        self.assertEqual(self.folders(repo=other_repo), [])
        self.assertEqual(self.snapshot_refs(repo=other_repo, part=""), [])
        self.assertEqual(self.snapshot_refs(repo=other_repo, part="lib"), [])

    def test_lay_out_ignores_host_git_env_and_prunes_deleted_tags(self) -> None:
        other = self.box.here / "unrelated-repo"
        other.mkdir()
        self.box.git("init", "-q", cwd=other)
        (other / "x").write_text("x", encoding="utf-8")
        self.box.git("add", "-A", cwd=other)
        self.box.git("commit", "-qm", "other", cwd=other)

        with mock.patch.dict(
            os.environ,
            {
                "GIT_DIR": str(other / ".git"),
                "GIT_INDEX_FILE": str(other / ".git" / "index"),
                "GIT_WORK_TREE": str(other),
            },
        ):
            self.assertIsNone(self.transfer())
            self.assertEqual(
                self.box.git("describe", "--tags", "--dirty", cwd=self.tree).strip(),
                "v1",
            )
            self.box.git("tag", "-d", "v1")
            self.assertIsNone(self.transfer())
            self.assertEqual(self.box.git("tag", cwd=self.tree).strip(), "")

    def test_reserve_treats_deactivating_and_activating_as_active(self) -> None:
        self.lock_file("a").write_text("old", encoding="utf-8")
        for state in ("activating", "deactivating", "reloading"):
            with self.subTest(state=state):
                fake_proc = mock.Mock(returncode=3, stdout=f"{state}\n".encode("utf-8"), stderr=b"")
                with mock.patch("remote_run.helper.subprocess.run", return_value=fake_proc):
                    with self.assertRaisesRegex(NotStarted, "previous run"):
                        reserve(self.store("a"), 1, "new", 0.05)

    def test_damaged_submodule_and_readonly_files_heal_on_retry(self) -> None:
        self._add_submodule_lib()
        self.assertIsNone(self.transfer())
        # Break submodule .git/HEAD and make a file read-only inside tree
        (self.tree / "lib" / ".git" / "HEAD").unlink()
        ro_file = self.tree / "lib" / "sub.txt"
        ro_file.chmod(0o444)
        reason = self.transfer()
        self.assertIsNotNone(reason)
        self.assertEqual(self.files(self.tree), self.files(self.box.repo))

    def test_store_rejects_unsafe_roots_and_slugs(self) -> None:
        for bad_root in ("", "/", "~", str(self.box.there)):
            with self.subTest(root=bad_root), self.assertRaises(ValueError):
                Store(bad_root, "repo-1", "tree-1")
        for bad_slug in ("", ".", "..", "a/b", "a\\b"):
            with self.subTest(slug=bad_slug):
                with self.assertRaises(ValueError):
                    Store(str(self.remote_root), bad_slug, "tree-1")
                with self.assertRaises(ValueError):
                    Store(str(self.remote_root), "repo-1", bad_slug)

    def test_lay_out_symlink_at_part_and_tree_heals_without_touching_outside(self) -> None:
        self._add_submodule_lib()
        self.assertIsNone(self.transfer())

        outside = self.box.there / "outside-target"
        outside.mkdir()
        (outside / "sentinel.txt").write_text("untouched", encoding="utf-8")

        # (a1) Symlink at <tree_dir>/<part_rel> pointing outside store.root
        wt = worktree.find(self.box.repo)
        assert wt is not None
        snap = snapshot.take(wt, self.snap_store)
        lib_part = next(p for p in snap.parts if p.path == "lib")
        shutil.rmtree(self.tree / "lib")
        os.symlink(str(outside), str(self.tree / "lib"))
        reason = lay_out(
            self._current_store,
            [{"path": lib_part.path, "commit": lib_part.commit, "head": lib_part.head}],
            [],
            self.keep,
        )
        self.assertIsNotNone(reason)
        self.assertFalse((outside / ".git").exists())
        self.assertEqual((outside / "sentinel.txt").read_text(encoding="utf-8"), "untouched")
        self.assertTrue((self.tree / "lib" / "sub.txt").is_file())
        self.assertFalse((self.tree / "lib").is_symlink())

        # (a2) Damaged store.tree_dir replaced by a symlink pointing outside store.root
        shutil.rmtree(self.tree)
        os.symlink(str(outside), str(self.tree))
        reason2 = self.transfer()
        self.assertIsNotNone(reason2)
        self.assertFalse((outside / ".git").exists())
        self.assertEqual((outside / "sentinel.txt").read_text(encoding="utf-8"), "untouched")
        self.assertFalse(self.tree.is_symlink())
        self.assertEqual(self.files(self.tree), self.files(self.box.repo))

    def test_lay_out_replaces_tracked_symlink_with_dir_and_submodule(self) -> None:
        outside = self.box.there / "outside-sub"
        outside.mkdir()
        (outside / "keep.txt").write_text("safe", encoding="utf-8")

        # Commit 1: tracked symlink "sub" pointing outside
        os.symlink(str(outside), str(self.box.repo / "sub"))
        self.box.git("add", "sub")
        self.box.git("commit", "-qm", "add symlink sub")
        self.assertIsNone(self.transfer())
        self.assertTrue((self.tree / "sub").is_symlink())

        # Commit 2: replace symlink "sub" with directory containing submodule "sub/lib"
        (self.box.repo / "sub").unlink()
        origin = _init_sub_origin(
            self.box,
            self.box.there / "sub-lib-origin",
            {"nested.txt": "nested\n"},
        )
        self.box.git(
            "-c",
            "protocol.file.allow=always",
            "submodule",
            "add",
            "-q",
            str(origin),
            "sub/lib",
        )
        self.box.git("commit", "-qm", "replace symlink with sub/lib")

        # Should not fail upfront on existing on-disk symlink; must lay out cleanly
        self.transfer()
        self.assertFalse((self.tree / "sub").is_symlink())
        self.assertTrue((self.tree / "sub" / "lib" / "nested.txt").is_file())
        self.assertFalse((outside / "lib").exists())
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "safe")

        # Also test replacing symlink with absent submodule path
        self.box.git("submodule", "deinit", "-f", "sub/lib")
        shutil.rmtree(self.tree / "sub")
        os.symlink(str(outside), str(self.tree / "sub"))
        self.transfer()
        self.assertFalse((self.tree / "sub").is_symlink())
        self.assertEqual(os.listdir(self.tree / "sub" / "lib"), [])
        self.assertEqual((outside / "keep.txt").read_text(encoding="utf-8"), "safe")

    def test_lay_out_sorts_parts_parent_before_child(self) -> None:
        self.box.write("lib", "regular-file\n")
        self.box.git("add", "lib")
        self.box.git("commit", "-qm", "lib as file")
        self.assertIsNone(self.transfer())
        (self.tree / "build").mkdir(exist_ok=True)
        (self.tree / "build" / "cache").write_text("keep", encoding="utf-8")

        (self.box.repo / "lib").unlink()
        self.box.git("rm", "-q", "lib")
        self._add_submodule_lib()

        wt = worktree.find(self.box.repo)
        assert wt is not None
        snap = snapshot.take(wt, self.snap_store)
        st = self._current_store
        part_dicts: list[dict[str, str]] = []
        for part in snap.parts:
            bare_path = st.bare(part.path)
            snapshot.push(part, self.snap_store, bare_path, self.tree_slug, timeout=20)
            part_dicts.append({"path": part.path, "commit": part.commit, "head": part.head})

        # Pass child ("lib") before parent ("")
        reversed_parts = list(reversed(part_dicts))
        self.assertEqual(reversed_parts[0]["path"], "lib")
        reason = lay_out(st, reversed_parts, snap.absent, self.keep)
        self.assertIsNone(reason)
        self.assertTrue((self.tree / "build" / "cache").exists())
        self.assertEqual(self.files(self.tree), self.files(self.box.repo))

    def test_make_room_cleans_orphan_tree_dirs_without_json(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        snap = snapshot.take(wt, self.snap_store)

        trees_dir = self.remote_root / self.repo_slug / "trees"
        for name, age in (
            ("orphan-old", 8 * 86400),
            ("orphan-busy", 8 * 86400),
            ("orphan-recent", 1 * 86400),
        ):
            st = self.store(name)
            bare_path = st.bare("")
            snapshot.push(snap.parts[0], self.snap_store, bare_path, name, timeout=20)
            tdir = Path(st.tree_dir)
            tdir.mkdir(parents=True, exist_ok=True)
            (tdir / "data").write_text("x", encoding="utf-8")
            ts = NOW - age
            os.utime(tdir, (ts, ts))
            self.lock_file(name).touch()
            self.assertFalse(Path(st.meta_path).exists())

        dot_dir = trees_dir / ".tmp-keep"
        dot_dir.mkdir(parents=True, exist_ok=True)
        os.utime(dot_dir, (NOW - 9 * 86400, NOW - 9 * 86400))

        busy = FileLock(str(self.lock_file("orphan-busy")))
        self.assertTrue(busy.acquire(wait=0))
        self._hold([busy])

        make_room(self.store("current"), 0, NOW)
        self.assertEqual(self.folders(), [".tmp-keep", "orphan-busy", "orphan-recent"])
        self.assertEqual(self.snapshot_refs(), ["orphan-busy", "orphan-recent"])
        self.assertFalse(self.lock_file("orphan-old").exists())

        with self.assertRaisesRegex(NotStarted, "disk"):
            make_room(self.store("current"), 10**18, NOW)
        self.assertEqual(self.folders(), [".tmp-keep", "orphan-busy"])
        self.assertEqual(self.snapshot_refs(), ["orphan-busy"])
        self.assertFalse(self.lock_file("orphan-recent").exists())

    def test_local_git_env_vars_falls_back_on_error_or_empty(self) -> None:
        helper._local_git_env_vars.cache_clear()
        try:
            for fake in (
                mock.Mock(returncode=1, stdout=b"", stderr=b"err"),
                mock.Mock(returncode=0, stdout=b"\n", stderr=b""),
            ):
                helper._local_git_env_vars.cache_clear()
                with mock.patch("remote_run.helper.subprocess.run", return_value=fake):
                    got = helper._local_git_env_vars()
                self.assertIn("GIT_DIR", got)
                self.assertIn("GIT_INDEX_FILE", got)
        finally:
            helper._local_git_env_vars.cache_clear()

    def test_unit_is_active_fails_closed_on_empty_or_unexpected_output(self) -> None:
        self.lock_file("a").write_text("old", encoding="utf-8")
        for rc, out in ((1, b""), (1, b"error\n"), (2, b"")):
            with self.subTest(rc=rc, out=out):
                fake = mock.Mock(returncode=rc, stdout=out, stderr=b"Failed to connect to bus\n")
                with mock.patch("remote_run.helper.subprocess.run", return_value=fake):
                    with self.assertRaisesRegex(NotStarted, "previous run"):
                        reserve(self.store("a"), 1, "new", 0.05)

        for rc, out in ((3, b"inactive\n"), (3, b"failed\n"), (4, b"unknown\n")):
            with self.subTest(inactive_state=out):
                self.lock_file("a").write_text("old", encoding="utf-8")
                fake = mock.Mock(returncode=rc, stdout=out, stderr=b"")
                with mock.patch("remote_run.helper.subprocess.run", return_value=fake):
                    locks = reserve(self.store("a"), 1, "new", 0.05)
                for lk in locks:
                    lk.release()

    def test_lay_out_verification_detects_untracked_even_with_show_untracked_no(self) -> None:
        gitconfig = self.box.there / "custom.gitconfig"
        gitconfig.write_text("[status]\n\tshowUntrackedFiles = no\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(gitconfig)}):
            self.assertIsNone(self.transfer())
            real_run_git = helper._run_git
            injected = False

            def _inject_after_clean(*args: object, **kwargs: object) -> bytes:
                nonlocal injected
                out = real_run_git(*args, **kwargs)  # type: ignore[arg-type]
                if not injected and kwargs.get("label") == "clean":
                    injected = True
                    (self.tree / "stray-outside-keep.txt").write_text("stray", encoding="utf-8")
                return out

            with mock.patch.object(helper, "_run_git", side_effect=_inject_after_clean):
                reason = self.transfer()
            self.assertTrue(injected)
            self.assertIsNotNone(reason)
            self.assertFalse((self.tree / "stray-outside-keep.txt").exists())

    def test_symlinked_store_root_allowed_for_safe_target_and_rejected_for_unsafe(self) -> None:
        home_link = self.box.there / "home-link"
        slash_link = self.box.there / "slash-link"
        os.symlink(str(self.box.there), str(home_link))
        os.symlink(os.path.sep, str(slash_link))
        for bad in (home_link, slash_link):
            with self.subTest(bad=str(bad)), self.assertRaises(ValueError):
                Store(str(bad), "repo-1", "tree-1")

        real_cache = self.box.there / "real-cache"
        real_cache.mkdir()
        cache_link = self.box.there / "cache-link"
        os.symlink(str(real_cache), str(cache_link))

        old_st = Store(str(cache_link), self.repo_slug, "8d")
        Path(old_st.tree_dir).mkdir(parents=True, exist_ok=True)
        (Path(old_st.tree_dir) / "f").write_text("old", encoding="utf-8")
        remember(old_st, str(self.box.repo), NOW - 8 * 86400)

        cur_st = Store(str(cache_link), self.repo_slug, "current")
        make_room(cur_st, 0, NOW)
        self.assertFalse(Path(old_st.tree_dir).exists())
        self.assertFalse(Path(old_st.meta_path).exists())

    def test_make_room_skips_tree_with_active_previous_unit(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        snap = snapshot.take(wt, self.snap_store)

        st = self.store("dying")
        bare = st.bare("")
        snapshot.push(snap.parts[0], self.snap_store, bare, "dying", timeout=20)
        Path(st.tree_dir).mkdir(parents=True, exist_ok=True)
        (Path(st.tree_dir) / "f").write_text("data", encoding="utf-8")
        remember(st, str(self.box.repo), NOW - 8 * 86400)
        self.lock_file("dying").write_text("unit-dying", encoding="utf-8")
        self.unit("unit-dying").touch()

        make_room(self.store("current"), 0, NOW)
        self.assertEqual(self.folders(), ["dying"])
        self.assertEqual(self.snapshot_refs(), ["dying"])
        self.assertTrue(Path(st.meta_path).exists())
        self.assertTrue(self.lock_file("dying").exists())

        self.unit("unit-dying").unlink()
        make_room(self.store("current"), 0, NOW)
        self.assertEqual(self.folders(), [])
        self.assertEqual(self.snapshot_refs(), [])
        self.assertFalse(Path(st.meta_path).exists())
        self.assertFalse(self.lock_file("dying").exists())

    def test_gc_is_over_when_make_room_returns(self) -> None:
        # Left in the background it dies with the service, and the bare repositories only grow
        self._populate_room_fixture()
        bare = Path(self.store("current").bare(""))
        self.box.git("config", "gc.auto", "1", cwd=bare)
        # git judges by the number of objects in objects/17
        bait = (text for text in map(str, range(10**6)) if hashlib.sha1(f"blob {len(text)}\0{text}".encode()).hexdigest().startswith("17"))
        for idx in range(3):
            path = self.box.root / f"bait-{idx}"
            path.write_text(next(bait), encoding="utf-8")
            self.box.git("hash-object", "-w", str(path), cwd=bare)
        self.assertIn("\npacks: 0\n", self.box.git("count-objects", "-v", cwd=bare))
        make_room(self.store("current"), 0, NOW)
        self.assertNotIn("\npacks: 0\n", self.box.git("count-objects", "-v", cwd=bare))

    def test_old_folder_that_cannot_be_deleted_is_skipped(self) -> None:
        # Files a container left as root: one such folder must not close the machine for every run
        self._populate_room_fixture()
        real = shutil.rmtree

        def _refuse(path: object, *args: object, **kwargs: object) -> None:
            if Path(str(path)).name == "8d":
                raise PermissionError(errno.EACCES, "Permission denied", str(path))
            real(path, *args, **kwargs)  # type: ignore[arg-type]

        with mock.patch.object(helper.shutil, "rmtree", side_effect=_refuse):
            make_room(self.store("current"), 0, NOW)
            with self.assertRaisesRegex(NotStarted, "not enough free disk space"):
                make_room(self.store("current"), 10**18, NOW)
        self.assertEqual(self.folders(), ["2d", "8d", "current"])
        # Its metadata stays, so the next run tries again
        self.assertTrue(Path(self.store("8d").meta_path).exists())
        make_room(self.store("current"), 0, NOW)
        self.assertEqual(self.folders(), ["2d", "current"])

    def test_directory_without_permissions_is_deleted(self) -> None:
        self._populate_room_fixture()
        locked = Path(self.store("8d").tree_dir) / "build" / "locked"
        (locked / "inner").mkdir(parents=True)
        (locked / "inner" / "file").touch()
        locked.chmod(0)
        make_room(self.store("current"), 0, NOW)
        self.assertEqual(self.folders(), ["1d", "2d", "current"])

    def test_store_bare_rejects_leaf_symlink_and_safe_delete_unlinks_it(self) -> None:
        ext_bare = self.box.there / "external-bare.git"
        ext_bare.mkdir()
        self.box.git("init", "--bare", "-q", str(ext_bare), cwd=self.box.there)

        st = self.store("t-sym")
        Path(st.git_dir).mkdir(parents=True, exist_ok=True)
        root_git = Path(st.bare_path(""))
        root_git.symlink_to(ext_bare)

        with self.assertRaises(ValueError):
            st.bare("")

        # Safe removal helpers still unlink a leaf symlink without touching its target
        helper._safe_rmtree(str(root_git), within=st.root)
        self.assertFalse(root_git.is_symlink())
        self.assertTrue((ext_bare / "HEAD").is_file())

    def test_bare_initialization_is_safe_under_concurrent_threads(self) -> None:
        fresh_root = self.box.there / "concurrent-bare-root"
        threads_n = 8
        barrier = threading.Barrier(threads_n)
        results: list[str] = []
        errors: list[BaseException] = []
        res_lock = threading.Lock()

        def _worker(idx: int) -> None:
            try:
                st = Store(str(fresh_root), "concurrent-repo", f"tree-{idx}")
                barrier.wait()
                bare_dir = st.bare("")
                with res_lock:
                    results.append(bare_dir)
            except BaseException as exc:
                with res_lock:
                    errors.append(exc)

        threads = [threading.Thread(target=_worker, args=(i,)) for i in range(threads_n)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=20.0)

        self.assertEqual(errors, [])
        self.assertEqual(len(results), threads_n)
        self.assertEqual(len(set(results)), 1)
        bare_path = Path(results[0])
        self.assertTrue((bare_path / "HEAD").is_file())
        self.assertEqual(
            self.box.git("config", "--get", "core.hooksPath", cwd=bare_path).strip(),
            "/dev/null",
        )
        self.assertEqual(
            self.box.git("config", "--get", "receive.autogc", cwd=bare_path).strip(),
            "false",
        )

    def test_make_room_cleans_orphaned_snapshot_ref_without_trees_dir(self) -> None:
        self._add_submodule_lib()
        wt = worktree.find(self.box.repo)
        assert wt is not None
        snap = snapshot.take(wt, self.snap_store)

        orphan_repo = "orphan-only-repo-12345678"
        st_abandoned = self.store("abandoned", repo=orphan_repo)
        for part in snap.parts:
            bare = st_abandoned.bare(part.path)
            snapshot.push(part, self.snap_store, bare, "abandoned", timeout=20)
            snapshot.push(part, self.snap_store, bare, "recent-orphan", timeout=20)

        # Ensure <repo>/trees/ does not exist at all
        trees_dir = self.remote_root / orphan_repo / "trees"
        self.assertFalse(trees_dir.exists())

        # Give "recent-orphan" a recent lock mtime; "abandoned" has no lock file (mtime 0.0)
        recent_lock = self.remote_root / "locks" / f"tree-{orphan_repo}-recent-orphan.lock"
        recent_lock.parent.mkdir(parents=True, exist_ok=True)
        recent_lock.touch()
        os.utime(recent_lock, (NOW - 3600, NOW - 3600))

        make_room(self.store("current"), 0, NOW)
        self.assertEqual(self.snapshot_refs(repo=orphan_repo, part=""), ["recent-orphan"])
        self.assertEqual(self.snapshot_refs(repo=orphan_repo, part="lib"), ["recent-orphan"])

        # Under disk pressure, even recent-orphan is cleaned
        with self.assertRaisesRegex(NotStarted, "disk"):
            make_room(self.store("current"), 10**18, NOW)
        self.assertEqual(self.snapshot_refs(repo=orphan_repo, part=""), [])
        self.assertEqual(self.snapshot_refs(repo=orphan_repo, part="lib"), [])

    def test_gc_and_delete_refs_ignore_git_oserror(self) -> None:
        st = self.store("oserr")
        bare = st.bare("")
        with mock.patch.object(helper, "_git_proc", side_effect=FileNotFoundError("no git")):
            touched = helper._delete_snapshot_refs(st.repo_dir, "oserr", st.root)
            self.assertEqual(touched, set())
            helper._gc_auto_bares({bare}, st.root)

    def test_gc_auto_bares_passes_timeout_and_handles_timeout_expired(self) -> None:
        st = self.store("gc-timeout")
        bare = st.bare("")
        seen_timeouts: list[object] = []

        def _timeout_gc(*args: object, **kwargs: object) -> object:
            seen_timeouts.append(kwargs.get("timeout"))
            raise subprocess.TimeoutExpired(["git", "gc"], 12.0)

        with mock.patch.object(helper, "_git_proc", side_effect=_timeout_gc):
            helper._gc_auto_bares({bare}, st.root, timeout=12.0)
        self.assertEqual(len(seen_timeouts), 1)
        self.assertIsInstance(seen_timeouts[0], float)
        assert isinstance(seen_timeouts[0], float)
        self.assertGreater(seen_timeouts[0], 0.0)
        self.assertLessEqual(seen_timeouts[0], 12.0)

    def test_run_mode_unhandled_exception_exits_nonzero_and_prints_traceback(self) -> None:
        script = (
            "import json, struct, sys\n"
            "from remote_run import helper\n"
            "def _boom(*a, **kw):\n"
            "    raise RuntimeError('kaboom-in-helper')\n"
            "helper.reserve = _boom\n"
            "helper._run_mode()\n"
        )
        env = self.box._base_env()
        proc = subprocess.Popen(
            [sys.executable, "-c", script],
            cwd=REPO_ROOT,
            env=env,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
            ch = helper.Channel(proc.stdout, proc.stdin)
            ch.send_json(
                {
                    "type": "run",
                    "root": str(self.remote_root),
                    "repo": self.repo_slug,
                    "tree": "t-exc",
                    "slots": 1,
                    "unit": "u-exc",
                    "stop_wait": 1.0,
                    "min_free_bytes": 0,
                    "fresh": False,
                    "silence": 10.0,
                    "max_minutes": 1.0,
                    "part_paths": [""],
                }
            )
            # Keep stdin open so reader_thread remains alive when _run_mode hits finally:
            rc = proc.wait(timeout=10.0)
            err = proc.stderr.read().decode("utf-8", errors="replace")
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2.0)
            for s in (proc.stdin, proc.stdout, proc.stderr):
                if s is not None:
                    s.close()
        self.assertEqual(rc, 1)
        self.assertIn("RuntimeError: kaboom-in-helper", err)

    def test_staged_added_and_removed_files_preserved_across_transfers(self) -> None:
        # Prepare a tracked file to later remove via git rm --cached
        self.box.write("keep-on-disk.txt", "original\n")
        self.box.git("add", "keep-on-disk.txt")
        self.box.git("commit", "-qm", "add keep-on-disk")
        self.box.git("tag", "-f", "v1")

        # 1. Untracked new file stays untracked (Plan Deviation #2 preserved)
        self.box.write("untracked_only.txt", "u\n")
        self.assertIsNone(self.transfer())
        self.assertEqual(self.box.git("describe", "--tags", "--dirty", cwd=self.tree).strip(), "v1")
        remote_ls = self.box.git("ls-files", cwd=self.tree).splitlines()
        self.assertNotIn("untracked_only.txt", remote_ls)
        self.assertTrue((self.tree / "untracked_only.txt").is_file())

        # 2. Newly staged file produces -dirty and appears in git ls-files on remote
        self.box.write("staged_new.txt", "s\n")
        self.box.git("add", "staged_new.txt")
        self.assertIsNone(self.transfer())
        self.assertEqual(self.box.git("describe", "--tags", "--dirty", cwd=self.tree).strip(), "v1-dirty")
        remote_ls_2 = self.box.git("ls-files", cwd=self.tree).splitlines()
        self.assertIn("staged_new.txt", remote_ls_2)
        self.assertNotIn("untracked_only.txt", remote_ls_2)
        self.assertEqual(
            self.box.git("status", "--porcelain", cwd=self.tree),
            self.box.git("status", "--porcelain"),
        )

        # 3. Non-ignored file removed with git rm --cached while kept on disk
        self.box.git("reset", "-q", "HEAD", "staged_new.txt")
        (self.box.repo / "staged_new.txt").unlink()
        (self.box.repo / "untracked_only.txt").unlink()
        self.box.git("rm", "--cached", "-q", "keep-on-disk.txt")
        self.assertIsNone(self.transfer())
        self.assertTrue((self.tree / "keep-on-disk.txt").is_file())
        self.assertEqual((self.tree / "keep-on-disk.txt").read_text(encoding="utf-8"), "original\n")
        remote_ls_3 = self.box.git("ls-files", cwd=self.tree).splitlines()
        self.assertNotIn("keep-on-disk.txt", remote_ls_3)
        self.assertNotIn("staged_new.txt", remote_ls_3)
        self.assertEqual(self.box.git("describe", "--tags", "--dirty", cwd=self.tree).strip(), "v1-dirty")
        self.assertEqual(
            self.box.git("status", "--porcelain", cwd=self.tree),
            self.box.git("status", "--porcelain"),
        )

        # 4. Subsequent clean transfer resets remote tree cleanly without stale staged entries
        self.box.git("add", "keep-on-disk.txt")
        self.assertIsNone(self.transfer())
        self.assertEqual(self.box.git("describe", "--tags", "--dirty", cwd=self.tree).strip(), "v1")
        self.assertEqual(self.box.git("status", "--porcelain", cwd=self.tree), "")
        self.assertIn("keep-on-disk.txt", self.box.git("ls-files", cwd=self.tree).splitlines())

        # 5. Unsafe paths in staged_added / staged_removed are rejected by lay_out
        st = self._current_store
        head = self.box.git("rev-parse", "HEAD").strip()
        for field_name in ("staged_added", "staged_removed"):
            with self.subTest(field_name=field_name):
                with self.assertRaises(NotStarted):
                    lay_out(
                        st,
                        [{"path": "", "commit": head, "head": head, field_name: ["../escape"]}],
                        [],
                        self.keep,
                    )

    def test_staged_swap_of_file_and_directory_keeps_the_tree_and_its_cache(self) -> None:
        self.box.write("dir_to_file/inner.txt", "old\n")
        self.box.write("file_to_dir", "old\n")
        self.box.git("add", "-A")
        self.box.git("commit", "-qm", "a directory and a file")
        self.transfer()
        cache = self.tree / "build" / "cache"
        cache.parent.mkdir(exist_ok=True)
        cache.write_text("cached\n", encoding="utf-8")

        for name, replacement in (("dir_to_file", "dir_to_file"), ("file_to_dir", "file_to_dir/inner.txt")):
            with self.subTest(replaced=name):
                self.box.git("rm", "-rq", name)
                self.box.write(replacement, "new\n")
                self.box.git("add", name)
                self.assertIsNone(self.transfer())
                self.assertEqual(self.files(self.tree), self.files(self.box.repo))
                self.assertEqual(self.box.git("ls-files", cwd=self.tree), self.box.git("ls-files"))
                self.assertTrue(cache.exists())

    def test_unignored_keep_directory_is_preserved_without_rebuild(self) -> None:
        # .gitignore only ignores build/, NOT .kotlin/
        self.assertIsNone(self.transfer())
        (self.tree / ".kotlin").mkdir(parents=True, exist_ok=True)
        (self.tree / ".kotlin" / "cache.bin").write_text("kotlin-cache", encoding="utf-8")
        (self.tree / "build").mkdir(parents=True, exist_ok=True)
        (self.tree / "build" / "cache.bin").write_text("build-cache", encoding="utf-8")

        # Second transfer preserves both .kotlin and build without rebuilding
        self.assertIsNone(self.transfer())
        self.assertEqual((self.tree / ".kotlin" / "cache.bin").read_text(encoding="utf-8"), "kotlin-cache")
        self.assertEqual((self.tree / "build" / "cache.bin").read_text(encoding="utf-8"), "build-cache")
        # Temporary exclude file is cleaned up and info/exclude is untouched
        self.assertEqual(list((self.tree / ".git").glob("remote-run-keep-*.exclude")), [])
        info_exclude = self.tree / ".git" / "info" / "exclude"
        if info_exclude.exists():
            self.assertNotIn(".kotlin/", info_exclude.read_text(encoding="utf-8"))

    def test_untracked_outside_keep_and_modified_tracked_inside_keep_trigger_rebuild(self) -> None:
        # 1. Untracked file outside keep triggers rebuild even if remote host's global excludesFile ignores it
        global_excl = self.box.there / "global-ignore"
        global_excl.write_text("stray.tmp\n", encoding="utf-8")
        gitconfig = self.box.there / "global-excl.gitconfig"
        gitconfig.write_text(f"[core]\n\texcludesFile = {global_excl}\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(gitconfig)}):
            self.assertIsNone(self.transfer(keep=()))
            real_run_git = helper._run_git
            injected = False

            def _inject_stray(*args: object, **kwargs: object) -> bytes:
                nonlocal injected
                out = real_run_git(*args, **kwargs)  # type: ignore[arg-type]
                if not injected and kwargs.get("label") == "clean":
                    injected = True
                    (self.tree / "stray.tmp").write_text("leftover", encoding="utf-8")
                return out

            with mock.patch.object(helper, "_run_git", side_effect=_inject_stray):
                reason = self.transfer(keep=())
            self.assertTrue(injected)
            self.assertIsNotNone(reason)
            self.assertFalse((self.tree / "stray.tmp").exists())

        # 2. Modified tracked file inside a keep directory still triggers rebuild
        self.box.write("keep-dir/tracked.txt", "v1\n")
        self.box.git("add", "keep-dir/tracked.txt")
        self.box.git("commit", "-qm", "track file inside keep-dir")
        self.assertIsNone(self.transfer(keep=("keep-dir",)))

        real_run_git = helper._run_git
        corrupted = False

        def _corrupt_tracked_in_keep(*args: object, **kwargs: object) -> bytes:
            nonlocal corrupted
            out = real_run_git(*args, **kwargs)  # type: ignore[arg-type]
            if not corrupted and kwargs.get("label") == "clean":
                corrupted = True
                (self.tree / "keep-dir" / "tracked.txt").write_text("corrupted\n", encoding="utf-8")
            return out

        with mock.patch.object(helper, "_run_git", side_effect=_corrupt_tracked_in_keep):
            reason2 = self.transfer(keep=("keep-dir",))
        self.assertTrue(corrupted)
        self.assertIsNotNone(reason2)
        self.assertEqual((self.tree / "keep-dir" / "tracked.txt").read_text(encoding="utf-8"), "v1\n")


if __name__ == "__main__":
    unittest.main()
