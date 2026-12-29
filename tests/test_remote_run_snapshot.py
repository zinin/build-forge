from __future__ import annotations

import hashlib
import os
import re
import shutil
import subprocess
import sys
import unittest
from pathlib import Path, PurePath
from unittest import mock

from remote_run import helper, snapshot, worktree
from remote_run.snapshot import Part, Snapshot, Unsupported
from remote_run.worktree import GitError, Worktree
from tests.remote_fakes import Sandbox


def _read_bare_tree(box: Sandbox, bare: Path, ref: str) -> dict[str, bytes]:
    env = box._base_env()
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
    proc = subprocess.run(
        ["git", "ls-tree", "-rz", ref],
        cwd=bare,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    files: dict[str, bytes] = {}
    for entry in proc.stdout.split(b"\x00"):
        if not entry:
            continue
        meta, path_b = entry.split(b"\t", 1)
        mode, obj_type, oid = meta.decode("ascii").split(" ")
        if obj_type != "blob":
            continue
        blob = subprocess.run(
            ["git", "cat-file", "blob", oid],
            cwd=bare,
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        ).stdout
        files[os.fsdecode(path_b)] = blob
    return files


def _read_bare_gitlinks(box: Sandbox, bare: Path, ref: str) -> dict[str, str]:
    env = box._base_env()
    env.update({"GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"})
    proc = subprocess.run(
        ["git", "ls-tree", "-rz", ref],
        cwd=bare,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=True,
    )
    links: dict[str, str] = {}
    for entry in proc.stdout.split(b"\x00"):
        if not entry:
            continue
        meta, path_b = entry.split(b"\t", 1)
        mode, obj_type, oid = meta.decode("ascii").split(" ")
        if mode == "160000" and obj_type == "commit":
            links[os.fsdecode(path_b)] = oid
    return links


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


class SnapshotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)
        env_patch = mock.patch.dict(
            os.environ,
            {
                "HOME": str(self.box.here),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            },
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)

        self._bare_counter = 0
        self.store = self.box.here / "store"
        self.bare = self._make_bare("main")
        self.part_bares: dict[str, Path] = {"": self.bare}
        self.other = self.box.here / "other"
        self.other.mkdir()
        self.box.git("init", "-q", cwd=self.other)
        (self.other / "unrelated").write_text("x", encoding="utf-8")
        self.box.git("add", "-A", cwd=self.other)
        self.box.git("commit", "-qm", "other", cwd=self.other)

    def _make_bare(self, name: str) -> Path:
        self._bare_counter += 1
        bare = self.box.there / f"{name}-{self._bare_counter}.git"
        bare.mkdir(parents=True, exist_ok=True)
        self.box.git("init", "--bare", "-q", str(bare), cwd=self.box.there)
        return bare

    def _bare_for(self, part_path: str) -> Path:
        if part_path not in self.part_bares:
            safe = re.sub(r"[^A-Za-z0-9_-]+", "_", part_path) or "root"
            self.part_bares[part_path] = self._make_bare(safe)
        return self.part_bares[part_path]

    def take(self, *, worktree_path: Path | None = None, store: Path | None = None) -> Snapshot:
        target = self.box.repo if worktree_path is None else worktree_path
        wt = worktree.find(target)
        assert wt is not None
        return snapshot.take(wt, self.store if store is None else store)

    def push_as(self, tree: str, *, worktree_path: Path | None = None) -> Snapshot:
        snap = self.take(worktree_path=worktree_path)
        for p in snap.parts:
            snapshot.push(p, self.store, str(self._bare_for(p.path)), tree, timeout=20)
        return snap

    def sent(
        self,
        *,
        worktree_path: Path | None = None,
        part: str = "",
        tree: str = "snap",
    ) -> dict[str, bytes]:
        snap = self.take(worktree_path=worktree_path)
        for p in snap.parts:
            snapshot.push(p, self.store, str(self._bare_for(p.path)), tree, timeout=20)
        return _read_bare_tree(self.box, self._bare_for(part), f"refs/snapshots/{tree}")

    def refs(self, bare: Path | None = None) -> list[str]:
        target = self.bare if bare is None else bare
        out = self.box.git("for-each-ref", "--format=%(refname)", cwd=target)
        return sorted(line for line in out.splitlines() if line)

    def state(self) -> tuple[str, str, str, str]:
        status = self.box.git("--no-optional-locks", "status", "--porcelain")
        index_hash = hashlib.sha256((self.box.repo / ".git" / "index").read_bytes()).hexdigest()
        refs = self.box.git("for-each-ref")
        objects = self.box.git("count-objects", "-v")
        return (status, index_hash, refs, objects)

    def _setup_submodules(self) -> None:
        self.lib_origin = _init_sub_origin(self.box, self.box.there / "lib-origin", {"a": "base"})
        self.off_origin = _init_sub_origin(self.box, self.box.there / "off-origin", {"b": "base"})
        # It would take a push, so that a leak shows up as a commit and not as a refused push
        self.box.git("config", "receive.denyCurrentBranch", "ignore", cwd=self.lib_origin)
        self.box.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.lib_origin), "lib")
        self.box.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(self.off_origin), "off")
        self.box.git("commit", "-qm", "add submodules")
        self.box.git("submodule", "deinit", "-f", "off")

        # Make an unpublished commit and a working-tree edit inside lib
        lib = self.box.repo / "lib"
        (lib / "a").write_text("committed", encoding="utf-8")
        self.box.git("add", "a", cwd=lib)
        self.box.git("commit", "-qm", "unpublished", cwd=lib)
        (lib / "a").write_text("edited", encoding="utf-8")
        # Enable submodule recursion in repo config to verify push never leaks to origin
        self.box.git("config", "submodule.recurse", "true")
        self.box.git("config", "push.recurseSubmodules", "on-demand")

    # --- 8 required tests from the brief ---

    def test_bytes_arrive_as_they_are(self) -> None:
        self.box.write(".gitattributes", "* text=auto\n*.bat text eol=crlf\n")
        self.box.write("hidden", "old")
        self.box.write("gone", "x")
        self.box.write(".gitignore", "build/\n*.local\n")
        self.box.git("add", "-A")
        self.box.git("commit", "-qm", "base")
        self.box.git("update-index", "--assume-unchanged", "hidden")
        self.box.git("config", "core.autocrlf", "true")
        self.box.write("hidden", "new")
        self.box.write("crlf.txt", "a\r\nb\r\n")
        self.box.write("lf.bat", "a\n")
        self.box.write("Папка с пробелом/файл.txt", "й")
        self.box.write("forced.local", "f")
        self.box.git("add", "-f", "forced.local")
        self.box.write("secret.local", "s")
        self.box.write("build/cache", "c")
        (self.box.repo / "gone").unlink()

        files = self.sent()
        self.assertEqual(
            (
                files["hidden"],
                files["crlf.txt"],
                files["lf.bat"],
                files["Папка с пробелом/файл.txt"],
                files["forced.local"],
            ),
            (b"new", b"a\r\nb\r\n", b"a\n", "й".encode("utf-8"), b"f"),
        )
        self.assertTrue({"gone", "secret.local", "build/cache"}.isdisjoint(files))

    def test_nothing_changes_here(self) -> None:
        self.box.write("new", "1")
        before = self.state()
        self.sent()
        self.assertEqual(self.state(), before)

    def test_linked_worktree_sends_its_own_files(self) -> None:
        wt_path = self.box.here / "wt"
        self.box.git("worktree", "add", "-q", str(wt_path))
        (wt_path / "only-there").write_text("1", encoding="utf-8")
        self.assertIn("only-there", self.sent(worktree_path=wt_path))
        self.assertNotIn("only-there", self.sent())

    def test_clean_tree_sends_head(self) -> None:
        snap = self.take()
        head = self.box.git("rev-parse", "HEAD").strip()
        self.assertEqual(snap.parts[0].commit, head)
        self.assertEqual(snap.parts[0].head, head)
        # Pushing a clean snapshot with an empty store objects dir must also work
        files = self.sent()
        self.assertIn("gradlew", files)

    def test_submodules(self) -> None:
        self._setup_submodules()
        snap = self.take()
        self.assertEqual(([p.path for p in snap.parts], snap.absent), (["", "lib"], ("off",)))
        self.assertEqual(self.sent(part="lib")["a"], b"edited")
        # Parent snapshot must point its lib gitlink to lib's pushed snapshot commit
        links = _read_bare_gitlinks(self.box, self._bare_for(""), "refs/snapshots/snap")
        pushed_lib = self.box.git("rev-parse", "refs/snapshots/snap", cwd=self._bare_for("lib")).strip()
        self.assertEqual(links["lib"], pushed_lib)
        self.assertNotIn("unpublished", self.box.git("log", "--all", "--format=%s", cwd=self.lib_origin))

    def test_unpublished_submodule_commit_does_not_reach_its_origin(self) -> None:
        self._setup_submodules()
        # Without further edits the snapshot points at this very commit, and git could push it on demand
        self.box.git("commit", "-qam", "unpublished too", cwd=self.box.repo / "lib")
        self.assertEqual(self.sent(part="lib")["a"], b"edited")
        self.assertEqual(self.box.git("log", "--all", "--format=%s", cwd=self.lib_origin), "sub base\n")

    def test_what_stays_here(self) -> None:
        def lfs_attribute(box: Sandbox) -> Path:
            box.write(".gitattributes", "*.bin filter=lfs diff=lfs merge=lfs -text\n")
            box.write("data.bin", b"binary")
            return box.repo

        def sparse_checkout(box: Sandbox) -> Path:
            box.git("sparse-checkout", "init")
            return box.repo

        def no_commits(box: Sandbox) -> Path:
            empty_repo = box.here / "empty-repo"
            empty_repo.mkdir()
            box.git("init", "-q", cwd=empty_repo)
            return empty_repo

        def embedded_repository(box: Sandbox) -> Path:
            emb = box.repo / "embedded-sub"
            emb.mkdir()
            box.git("init", "-q", cwd=emb)
            (emb / "f").write_text("1", encoding="utf-8")
            box.git("add", "-A", cwd=emb)
            box.git("commit", "-qm", "emb", cwd=emb)
            return box.repo

        def big_dump(box: Sandbox) -> Path:
            box.write("small.txt", "tiny")
            dump = box.repo / "java_pid1.hprof"
            with open(dump, "wb") as fh:
                fh.truncate(256 * 1024 * 1024 + 1)
            return box.repo

        for prepare, word in (
            (lfs_attribute, "filter"),
            (sparse_checkout, "sparse"),
            (no_commits, "commit"),
            (embedded_repository, "embedded"),
            (big_dump, "java_pid1.hprof"),
        ):
            with self.subTest(word=word), Sandbox() as box:
                with mock.patch.dict(
                    os.environ,
                    {
                        "HOME": str(box.here),
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_CONFIG_GLOBAL": "/dev/null",
                    },
                ):
                    target = prepare(box)
                    wt = worktree.find(target)
                    assert wt is not None
                    store = box.here / "store"
                    with self.assertRaisesRegex(Unsupported, word):
                        snapshot.take(wt, store)
                    self.assertFalse(store.exists())

    def test_environment_of_a_git_hook_does_not_leak(self) -> None:
        with mock.patch.dict(
            os.environ,
            GIT_DIR=str(self.other / ".git"),
            GIT_INDEX_FILE=str(self.other / ".git" / "index"),
        ):
            self.assertIn("gradlew", self.sent())

    def test_push_drops_removed_tags_and_keeps_other_snapshots(self) -> None:
        self.push_as("one")
        self.assertEqual(self.refs(), ["refs/snapshots/one", "refs/tags/v1"])
        self.box.git("tag", "-d", "v1")
        self.push_as("two")
        self.assertEqual(self.refs(), ["refs/snapshots/one", "refs/snapshots/two"])

    # --- Additional edge-case tests ---

    def test_slug_and_names_format_and_worktree_sharing(self) -> None:
        slug_re = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_-]*-[0-9a-f]{8}$")

        samples = [
            PurePath("/work/projects/sample-app"),
            PurePath("/home/user/Проект"),
            PurePath("/home/user/---"),
            PurePath("/home/user/-leading-dash"),
            PurePath("/home/user/My Project (v2.1)"),
            PurePath("/home/user/" + "a" * 60),
            PurePath("/home/user/" + "a" * 39 + " bbb"),
            PurePath("/"),
        ]
        for path in samples:
            with self.subTest(path=str(path)):
                s = worktree.slug(path)
                self.assertRegex(s, slug_re)
                name_part, digest = s.rsplit("-", 1)
                self.assertLessEqual(len(name_part), 40)
                expected_digest = hashlib.sha256(str(path).encode("utf-8")).hexdigest()[:8]
                self.assertEqual(digest, expected_digest)

        # Same basename in different parents must produce distinct slugs
        self.assertNotEqual(worktree.slug(PurePath("/a/repo")), worktree.slug(PurePath("/b/repo")))

        # Linked worktree shares repository_slug with main worktree and has distinct worktree_slug
        wt_path = self.box.here / "linked-wt"
        self.box.git("worktree", "add", "-q", str(wt_path))
        wt_main = worktree.find(self.box.repo)
        wt_linked = worktree.find(wt_path)
        assert wt_main is not None and wt_linked is not None
        repo_main, tree_main = worktree.names(wt_main)
        repo_linked, tree_linked = worktree.names(wt_linked)
        self.assertEqual(repo_main, repo_linked)
        self.assertNotEqual(tree_main, tree_linked)
        self.assertTrue(repo_main.startswith("repo-"))
        self.assertTrue(tree_linked.startswith("linked-wt-"))
        self.assertEqual(tree_main, worktree.slug(wt_main.root))
        self.assertEqual(tree_linked, worktree.slug(wt_linked.root))

        # Non-.git common_dir uses common_dir.name
        bare_wt = Worktree(root=Path("/tmp/wt"), common_dir=Path("/tmp/bare-repo.git"))
        bare_repo_slug, bare_tree_slug = worktree.names(bare_wt)
        self.assertRegex(bare_repo_slug, slug_re)
        self.assertTrue(bare_repo_slug.startswith("bare-repo-git-"))
        self.assertEqual(bare_tree_slug, worktree.slug(Path("/tmp/wt")))

        # Pure Cyrillic repo directory falls back cleanly without leading dash
        cyr_wt = Worktree(root=Path("/tmp/Проект"), common_dir=Path("/tmp/Проект/.git"))
        cyr_repo, cyr_tree = worktree.names(cyr_wt)
        self.assertRegex(cyr_repo, slug_re)
        self.assertRegex(cyr_tree, slug_re)

    def test_nested_submodules_order_and_absent(self) -> None:
        b_orig = _init_sub_origin(self.box, self.box.there / "b-origin", {"leaf.txt": "orig"})
        off_orig = _init_sub_origin(self.box, self.box.there / "a-off-origin", {"x": "1"})
        a_orig = _init_sub_origin(self.box, self.box.there / "a-origin", {"mid.txt": "mid"})
        self.box.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(b_orig), "b", cwd=a_orig)
        self.box.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(off_orig), "off", cwd=a_orig)
        self.box.git("commit", "-qm", "add nested subs", cwd=a_orig)

        self.box.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(a_orig), "a")
        self.box.git("-c", "protocol.file.allow=always", "submodule", "update", "--init", "--recursive", "a")
        self.box.git("commit", "-qm", "add a")
        self.box.git("submodule", "deinit", "-f", "off", cwd=self.box.repo / "a")

        # Clean tree with clean initialized nested submodules reuses HEAD in all parts
        clean_snap = self.take()
        self.assertEqual(([p.path for p in clean_snap.parts], clean_snap.absent), (["", "a", "a/b"], ("a/off",)))
        for p in clean_snap.parts:
            self.assertEqual(p.commit, p.head)

        # Dirtying leaf propagates new snapshot commits upward to a and root
        (self.box.repo / "a" / "b" / "leaf.txt").write_text("changed leaf", encoding="utf-8")
        dirty_snap = self.take()
        self.assertEqual(([p.path for p in dirty_snap.parts], dirty_snap.absent), (["", "a", "a/b"], ("a/off",)))
        for p in dirty_snap.parts:
            self.assertNotEqual(p.commit, p.head)

        files_leaf = self.sent(part="a/b")
        self.assertEqual(files_leaf["leaf.txt"], b"changed leaf")
        root_links = _read_bare_gitlinks(self.box, self._bare_for(""), "refs/snapshots/snap")
        a_links = _read_bare_gitlinks(self.box, self._bare_for("a"), "refs/snapshots/snap")
        pushed_a = self.box.git("rev-parse", "refs/snapshots/snap", cwd=self._bare_for("a")).strip()
        pushed_ab = self.box.git("rev-parse", "refs/snapshots/snap", cwd=self._bare_for("a/b")).strip()
        self.assertEqual(root_links["a"], pushed_a)
        self.assertEqual(a_links["b"], pushed_ab)

    def test_rejections_inside_submodule_unborn_embedded_and_ignored_embedded(self) -> None:
        # Ignored embedded repo inside build/ must NOT trigger rejection
        ignored_emb = self.box.repo / "build" / "dep-repo"
        ignored_emb.mkdir(parents=True)
        self.box.git("init", "-q", cwd=ignored_emb)
        (ignored_emb / "x").write_text("1", encoding="utf-8")
        self.assertIn("gradlew", self.sent())

        # Unborn (no commits) embedded repo must be rejected before add -A
        with Sandbox() as box, mock.patch.dict(
            os.environ,
            {"HOME": str(box.here), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
        ):
            unborn = box.repo / "unborn-emb"
            unborn.mkdir()
            box.git("init", "-q", cwd=unborn)
            (unborn / "file").write_text("1", encoding="utf-8")
            wt = worktree.find(box.repo)
            assert wt is not None
            with self.assertRaisesRegex(Unsupported, "embedded"):
                snapshot.take(wt, box.here / "store")

        # Content filter inside an initialized submodule must be rejected
        with Sandbox() as box, mock.patch.dict(
            os.environ,
            {"HOME": str(box.here), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
        ):
            sub_orig = _init_sub_origin(box, box.there / "sub-orig", {"a.txt": "1"})
            box.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_orig), "sub")
            box.git("commit", "-qm", "add sub")
            (box.repo / "sub" / ".gitattributes").write_text("*.dat filter=lfs\n", encoding="utf-8")
            (box.repo / "sub" / "blob.dat").write_bytes(b"data")
            wt = worktree.find(box.repo)
            assert wt is not None
            with self.assertRaisesRegex(Unsupported, "filter"):
                snapshot.take(wt, box.here / "store")

        # Exact limit passes; limit + 1 fails naming the largest untracked file
        with Sandbox() as box, mock.patch.dict(
            os.environ,
            {"HOME": str(box.here), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
        ):
            box.write("small.bin", b"a" * 300)
            box.write("largest.bin", b"b" * 724)
            wt = worktree.find(box.repo)
            assert wt is not None
            with mock.patch.object(snapshot, "_MAX_UNTRACKED_BYTES", 1024):
                snap = snapshot.take(wt, box.here / "store")
                self.assertEqual(len(snap.parts), 1)
                box.write("extra.bin", b"c")
                with self.assertRaisesRegex(Unsupported, "largest.bin"):
                    snapshot.take(wt, box.here / "store")

    def test_file_dir_transitions_forced_edit_and_unconfigured_git_user(self) -> None:
        self.box.write("file_to_dir", "old")
        self.box.write("dir_to_file/inner", "in")
        self.box.write(".gitignore", "build/\n*.local\n")
        self.box.git("add", "-A")
        self.box.git("commit", "-qm", "setup")

        # Replace tracked file with directory, and tracked directory with file
        (self.box.repo / "file_to_dir").unlink()
        self.box.write("file_to_dir/child", "child-data")
        shutil.rmtree(self.box.repo / "dir_to_file")
        self.box.write("dir_to_file", "now-file")

        # Force-add an ignored file, then edit it after staging
        self.box.write("forced.local", "v1")
        self.box.git("add", "-f", "forced.local")
        self.box.write("forced.local", "v2")

        # Remove local user.name/user.email to verify commit-tree sets author/committer itself
        self.box.git("config", "--unset", "user.name")
        self.box.git("config", "--unset", "user.email")

        files = self.sent()
        self.assertEqual(files["file_to_dir/child"], b"child-data")
        self.assertEqual(files["dir_to_file"], b"now-file")
        self.assertEqual(files["forced.local"], b"v2")
        self.assertNotIn("file_to_dir", files)
        self.assertNotIn("dir_to_file/inner", files)

    def test_push_uses_ssh_command_and_raises_git_error_on_failure(self) -> None:
        # Fake ssh that records its argv and executes the remote command locally
        marker_file = self.box.here / "ssh-called"
        fake_ssh = self.box.here / "fake_ssh.py"
        fake_ssh.write_text(
            "#!/usr/bin/env python3\n"
            "import os, subprocess, sys\n"
            f"with open({str(marker_file)!r}, 'w', encoding='utf-8') as f:\n"
            "    f.write('\\n'.join(sys.argv[1:]))\n"
            "# argv: ['--custom-opt', 'host', remote_cmd]\n"
            "remote_cmd = sys.argv[-1]\n"
            "sys.exit(subprocess.call(['sh', '-c', remote_cmd]))\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o755)

        self.box.write("via-ssh.txt", "ok")
        snap = self.take()
        snapshot.push(
            snap.parts[0],
            self.store,
            f"ssh://fakehost{self.bare}",
            "via-ssh",
            ssh=(sys.executable, str(fake_ssh), "--custom-opt"),
            timeout=20,
        )
        self.assertTrue(marker_file.exists())
        recorded = marker_file.read_text(encoding="utf-8").splitlines()
        self.assertEqual(recorded[0], "--custom-opt")
        self.assertEqual(recorded[1], "fakehost")
        files = _read_bare_tree(self.box, self.bare, "refs/snapshots/via-ssh")
        self.assertEqual(files["via-ssh.txt"], b"ok")

        # Failure raises GitError (bad url and non-worktree source)
        with self.assertRaises(GitError):
            snapshot.push(snap.parts[0], self.store, str(self.box.there / "no-such-bare.git"), "bad", timeout=10)
        bogus = Part(path="", commit=snap.parts[0].commit, head=snap.parts[0].head, source=self.box.here)
        with self.assertRaises(GitError):
            snapshot.push(bogus, self.store, str(self.bare), "bad", timeout=10)

    def test_push_ignores_push_gpgsign_config(self) -> None:
        self.box.git("config", "push.gpgSign", "true")
        self.box.write("signed-cfg.txt", "ok")
        self.assertEqual(self.sent()["signed-cfg.txt"], b"ok")

    def test_ignored_file_removed_from_index_is_absent_from_snapshot(self) -> None:
        self._setup_submodules()
        self.box.write(".gitignore", "build/\n*.local\n")
        self.box.write("cached.local", "in-head")
        self.box.git("add", "-f", ".gitignore", "cached.local")
        self.box.git("commit", "-qm", "track ignored file")

        self.box.git("rm", "--cached", "cached.local")
        self.box.write("cached.local", "leaked-on-disk")

        files = self.sent()
        self.assertNotIn("cached.local", files)
        # Uninitialized submodule gitlink is still preserved in the snapshot
        links = _read_bare_gitlinks(self.box, self._bare_for(""), "refs/snapshots/snap")
        self.assertIn("off", links)
        self.assertIn("lib", links)

    def modes(self, *paths: str) -> dict[str, str]:
        listing = self.box.git("ls-tree", "refs/snapshots/snap", *paths, cwd=self._bare_for(""))
        return {line.split("\t", 1)[1]: line.split(" ", 1)[0] for line in listing.splitlines()}

    def test_what_only_the_index_knows_survives(self) -> None:
        # Like on a file system without permissions and symlinks: git takes both from the index there
        self.box.write("tracked.sh", "1").chmod(0o755)
        (self.box.repo / "link").symlink_to("tracked.sh")
        self.box.git("add", "-A")
        self.box.git("commit", "-qm", "an executable file and a symlink")
        self.box.git("config", "core.filemode", "false")
        self.box.git("config", "core.symlinks", "false")
        self.box.write("tracked.sh", "2")
        (self.box.repo / "link").unlink()
        self.box.write("link", "tracked.sh")
        self.box.write("staged.sh", "3")
        self.box.git("add", "--chmod=+x", "staged.sh")
        self.assertNotIn("link", self.box.git("status", "--porcelain"))

        files = self.sent()
        self.assertEqual((files["tracked.sh"], files["staged.sh"]), (b"2", b"3"))
        self.assertEqual(
            self.modes("tracked.sh", "staged.sh", "link", "gradlew"),
            {"tracked.sh": "100755", "staged.sh": "100755", "link": "120000", "gradlew": "100755"},
        )

    def test_stray_file_in_an_uninitialized_submodule_is_left_out(self) -> None:
        self._setup_submodules()
        recorded = self.box.git("rev-parse", "HEAD:off").strip()
        self.box.write("off/stray.txt", "s")
        self.assertNotIn("off/stray.txt", self.sent())
        links = _read_bare_gitlinks(self.box, self._bare_for(""), "refs/snapshots/snap")
        self.assertEqual(links["off"], recorded)

    def test_directory_replaced_by_a_symlink_is_sent_as_the_symlink(self) -> None:
        self.box.write("mod/inner.txt", "1")
        self.box.write("mod/deep/inner.txt", "2")
        self.box.git("add", "-A")
        self.box.git("commit", "-qm", "a directory")
        (self.box.repo / "mod").rename(self.box.repo / "moved")
        (self.box.repo / "mod").symlink_to("moved")

        files = self.sent()
        self.assertEqual(
            {name: data for name, data in files.items() if name.startswith("mo")},
            {"mod": b"moved", "moved/inner.txt": b"1", "moved/deep/inner.txt": b"2"},
        )

    def test_symlinked_submodule_path_is_rejected(self) -> None:
        self._setup_submodules()
        lib_dir = self.box.repo / "lib"
        shutil.rmtree(lib_dir)
        lib_dir.symlink_to(self.other)
        with self.assertRaisesRegex(Unsupported, "symlink"):
            self.take()

        # Also test intermediate directory symlink for a nested submodule path
        with Sandbox() as box, mock.patch.dict(
            os.environ,
            {"HOME": str(box.here), "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null"},
        ):
            sub_origin = _init_sub_origin(box, box.there / "nested-orig", {"f": "1"})
            box.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_origin), "dir/sub")
            box.git("commit", "-qm", "add dir/sub")
            ext_parent = box.here / "ext-parent"
            _init_sub_origin(box, ext_parent / "sub", {"evil": "yes"})
            shutil.rmtree(box.repo / "dir")
            (box.repo / "dir").symlink_to(ext_parent)
            wt = worktree.find(box.repo)
            assert wt is not None
            with self.assertRaisesRegex(Unsupported, "symlink"):
                snapshot.take(wt, box.here / "store")

    def test_shallow_repository_and_shallow_submodule_are_rejected(self) -> None:
        origin = _init_sub_origin(self.box, self.box.here / "shallow-origin", {"a.txt": "1"})
        (origin / "a.txt").write_text("2", encoding="utf-8")
        self.box.git("add", "a.txt", cwd=origin)
        self.box.git("commit", "-qm", "second", cwd=origin)

        shallow = self.box.here / "shallow-clone"
        self.box.git("clone", "--depth", "1", f"file://{origin}", str(shallow), cwd=self.box.here)
        self.assertEqual(
            self.box.git("rev-parse", "--is-shallow-repository", cwd=shallow).strip(),
            "true",
        )
        wt = worktree.find(shallow)
        assert wt is not None
        store = self.box.here / "shallow-store"
        with self.assertRaisesRegex(Unsupported, "shallow"):
            snapshot.take(wt, store)
        self.assertFalse(store.exists())

    def test_push_retries_transient_ref_race(self) -> None:
        self.box.write("retry.txt", "ok")
        snap = self.take()
        real_git = snapshot.git
        attempts = 0

        def _flaky_git(args, cwd, **kwargs):
            nonlocal attempts
            if "push" in args:
                attempts += 1
                if attempts == 1:
                    raise GitError("error: cannot lock ref 'refs/tags/v1': reference already exists")
                if attempts == 2:
                    raise GitError("fatal: failed to lock ref 'refs/tags/v1'")
            return real_git(args, cwd, **kwargs)

        with mock.patch.object(snapshot, "git", side_effect=_flaky_git):
            snapshot.push(snap.parts[0], self.store, str(self.bare), "retried", timeout=20)
        self.assertEqual(attempts, 3)
        files = _read_bare_tree(self.box, self.bare, "refs/snapshots/retried")
        self.assertEqual(files["retry.txt"], b"ok")

        # Exhausting retries raises GitError
        always_attempts = 0

        def _always_race(args, cwd, **kwargs):
            nonlocal always_attempts
            if "push" in args:
                always_attempts += 1
                raise GitError("error: cannot lock ref 'refs/tags/v1': reference already exists")
            return real_git(args, cwd, **kwargs)

        with mock.patch.object(snapshot, "git", side_effect=_always_race):
            with self.assertRaises(GitError):
                snapshot.push(snap.parts[0], self.store, str(self.bare), "fail", timeout=20)
        self.assertEqual(always_attempts, 3)

    def test_push_ignores_instead_of_and_push_instead_of_in_repo_and_global_config(self) -> None:
        decoy = self._make_bare("decoy")
        self.box.git("tag", "-a", "v2", "-m", "annotated tag")
        self.box.write("safe.txt", "safe-bytes")

        # Configure insteadOf / pushInsteadOf in both repository .git/config and GIT_CONFIG_GLOBAL
        for key, value in (
            (f"url.{decoy}.insteadOf", str(self.bare)),
            (f"url.{decoy}.pushInsteadOf", str(self.bare)),
            (f"url.{decoy}.insteadOf", "ssh://fakehost"),
            (f"url.{decoy}.pushInsteadOf", "ssh://fakehost"),
        ):
            self.box.git("config", "--add", key, value)

        global_cfg = self.box.here / "evil-global.gitconfig"
        global_cfg.write_text(
            f'[url "{decoy}"]\n'
            f"\tinsteadOf = {self.bare}\n"
            f"\tpushInsteadOf = {self.bare}\n"
            "\tinsteadOf = ssh://fakehost\n"
            "\tpushInsteadOf = ssh://fakehost\n",
            encoding="utf-8",
        )

        fake_ssh = self.box.here / "fake_ssh_isolated.py"
        fake_ssh.write_text(
            "#!/usr/bin/env python3\n"
            "import subprocess, sys\n"
            "sys.exit(subprocess.call(['sh', '-c', sys.argv[-1]]))\n",
            encoding="utf-8",
        )
        fake_ssh.chmod(0o755)

        snap = self.take()
        with mock.patch.dict(os.environ, {"GIT_CONFIG_GLOBAL": str(global_cfg)}):
            snapshot.push(snap.parts[0], self.store, str(self.bare), "safe-local", timeout=20)
            snapshot.push(
                snap.parts[0],
                self.store,
                f"ssh://fakehost{self.bare}",
                "safe-ssh",
                ssh=(sys.executable, str(fake_ssh)),
                timeout=20,
            )

        self.assertEqual(self.refs(decoy), [])
        self.assertEqual(
            self.refs(self.bare),
            ["refs/snapshots/safe-local", "refs/snapshots/safe-ssh", "refs/tags/v1", "refs/tags/v2"],
        )
        self.assertEqual(
            _read_bare_tree(self.box, self.bare, "refs/snapshots/safe-local")["safe.txt"],
            b"safe-bytes",
        )
        self.assertEqual(
            _read_bare_tree(self.box, self.bare, "refs/snapshots/safe-ssh")["safe.txt"],
            b"safe-bytes",
        )
        self.assertEqual(list((self.store / "root").glob("push-*")), [])

    def test_push_rejects_non_ssh_remote_protocols(self) -> None:
        self.box.write("proto.txt", "ok")
        snap = self.take()
        pwned = self.box.here / "ext-pwned"

        for url in (
            "https://example.invalid/repo.git",
            "http://example.invalid/repo.git",
            f"file://{self.bare}",
            f"ext::sh -c 'touch {pwned}'",
        ):
            with self.subTest(url=url):
                with self.assertRaisesRegex(GitError, r"(?i)not allowed|disabled"):
                    snapshot.push(snap.parts[0], self.store, url, "blocked", timeout=10)

        self.assertFalse(pwned.exists())
        self.assertEqual(self.refs(self.bare), [])

    def test_info_attributes_rejects_transforms_and_allows_non_transforming(self) -> None:
        info_attrs = self.box.repo / ".git" / "info" / "attributes"
        info_attrs.parent.mkdir(parents=True, exist_ok=True)

        # Non-transforming attributes (binary -> -text, diff=markdown) must still succeed
        info_attrs.write_text("*.bin binary\n*.md diff=markdown\n", encoding="utf-8")
        self.box.write("data.bin", b"\x00\r\n\xff")
        self.box.write("doc.md", "title\r\n")
        files = self.sent()
        self.assertEqual(files["data.bin"], b"\x00\r\n\xff")
        self.assertEqual(files["doc.md"], b"title\r\n")

        # Transforming attribute in .git/info/attributes must be rejected for main and linked worktrees
        info_attrs.write_text("*.txt text eol=lf\n", encoding="utf-8")
        self.box.write("note.txt", "a\r\nb\r\n")
        fresh_store = self.box.here / "info-attr-store"
        with self.assertRaisesRegex(Unsupported, r"info/attributes.*note\.txt"):
            self.take(store=fresh_store)
        self.assertFalse(fresh_store.exists())

        linked_wt = self.box.here / "linked-info-wt"
        self.box.git("worktree", "add", "-q", str(linked_wt))
        (linked_wt / "linked.txt").write_bytes(b"x\r\ny\r\n")
        linked_store = self.box.here / "linked-info-store"
        with self.assertRaisesRegex(Unsupported, r"info/attributes.*linked\.txt"):
            self.take(worktree_path=linked_wt, store=linked_store)
        self.assertFalse(linked_store.exists())

    def test_git_attr_nosystem_set_in_build_part_and_remote_layout(self) -> None:
        self.box.write("sample.txt", "hello\r\n")

        # 1. Verify GIT_ATTR_NOSYSTEM=1 in snapshot._build_part
        real_git = snapshot.git
        build_envs: list[dict[str, str]] = []

        def _spy_git(args, cwd, **kwargs):
            if "add" in args and "-A" in args:
                build_envs.append(dict(kwargs.get("env") or {}))
            return real_git(args, cwd, **kwargs)

        with mock.patch.object(snapshot, "git", side_effect=_spy_git):
            snap = self.take()
        self.assertTrue(build_envs)
        for env_map in build_envs:
            self.assertEqual(env_map.get("GIT_ATTR_NOSYSTEM"), "1")

        # 2. Verify GIT_ATTR_NOSYSTEM=1 in remote helper layout
        wt = worktree.find(self.box.repo)
        assert wt is not None
        repo_slug, tree_slug = worktree.names(wt)
        st = helper.Store(str(self.box.there / "attr-cache"), repo_slug, tree_slug)
        bare_path = st.bare("")
        snapshot.push(snap.parts[0], self.store, bare_path, tree_slug, timeout=20)

        real_run = helper.subprocess.run
        layout_envs: list[dict[str, str]] = []

        def _spy_run(cmd, *args, **kwargs):
            if isinstance(cmd, list) and cmd and cmd[0] == "git" and "checkout" in cmd:
                layout_envs.append(dict(kwargs.get("env") or {}))
            return real_run(cmd, *args, **kwargs)

        with mock.patch.object(helper.subprocess, "run", side_effect=_spy_run):
            helper.lay_out(
                st,
                [{"path": "", "commit": snap.parts[0].commit, "head": snap.parts[0].head}],
                [],
                ("build",),
            )
        self.assertTrue(layout_envs)
        for env_map in layout_envs:
            self.assertEqual(env_map.get("GIT_ATTR_NOSYSTEM"), "1")

    def test_staged_added_removed_exclude_gitlinks_and_reject_non_utf8(self) -> None:
        self._setup_submodules()
        self.box.write("keep.txt", "k")
        self.box.write(".gitignore", "build/\n*.local\n")
        self.box.write("ignored-cached.local", "x")
        self.box.git("add", "-f", "keep.txt", ".gitignore", "ignored-cached.local")
        self.box.git("commit", "-qm", "base staged test")

        self.box.write("brand-staged.txt", "s")
        self.box.git("add", "brand-staged.txt")
        self.box.git("rm", "--cached", "-q", "keep.txt")
        self.box.git("rm", "--cached", "-q", "ignored-cached.local")

        snap = self.take()
        root_part = snap.parts[0]
        self.assertEqual(root_part.staged_added, ("brand-staged.txt",))
        self.assertEqual(root_part.staged_removed, ("keep.txt",))

        # Non-UTF-8 staged path raises Unsupported
        bad_name = os.fsdecode(b"bad-\xff-name.txt")
        bad_path = self.box.repo / bad_name
        bad_path.write_text("bad", encoding="utf-8")
        self.box.git("add", bad_name)
        with self.assertRaisesRegex(Unsupported, "non-UTF-8 staged path"):
            self.take()


if __name__ == "__main__":
    unittest.main()
