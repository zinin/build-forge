from __future__ import annotations

import ast
import io
import os
import re
import shutil
import signal
import stat
import subprocess
import tarfile
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from remote_run import commands, config, helper, machine, reports, session, snapshot, worktree
from remote_run.helper import FileLock
from tests.remote_fakes import FAST, REPO_ROOT, Sandbox, older_python

_CUT_SSH_WRAPPER = """\
#!/usr/bin/env python3
import os
import signal
import struct
import subprocess
import sys
import threading

ORIG_SSH = {orig_ssh!r}
CUT_AFTER = {cut_after!r}


def _write_all(fd, data):
    view = memoryview(data)
    written = 0
    while written < len(view):
        n = os.write(fd, view[written:])
        if n <= 0:
            raise BrokenPipeError()
        written += n


def _read_exact(fd, size):
    buf = bytearray()
    while len(buf) < size:
        chunk = os.read(fd, size - len(buf))
        if not chunk:
            return None
        buf.extend(chunk)
    return bytes(buf)


def main():
    if "remote-run-helper" not in " ".join(sys.argv[1:]):
        os.execv(ORIG_SSH, [ORIG_SSH, *sys.argv[1:]])
    child = subprocess.Popen(
        [ORIG_SSH, *sys.argv[1:]],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )

    def _pump_in():
        try:
            while True:
                chunk = os.read(0, 65536)
                if not chunk:
                    break
                _write_all(child.stdin.fileno(), chunk)
        except OSError:
            pass
        finally:
            try:
                child.stdin.close()
            except OSError:
                pass

    def _pump_err():
        try:
            while True:
                chunk = os.read(child.stderr.fileno(), 65536)
                if not chunk:
                    break
                _write_all(2, chunk)
        except OSError:
            pass
        finally:
            try:
                child.stderr.close()
            except OSError:
                pass

    t_in = threading.Thread(target=_pump_in, daemon=True)
    t_err = threading.Thread(target=_pump_err, daemon=True)
    t_in.start()
    t_err.start()

    out_fd = child.stdout.fileno()
    t_forwarded = 0
    try:
        while True:
            header = _read_exact(out_fd, 5)
            if header is None:
                break
            kind = header[:1]
            (length,) = struct.unpack(">I", header[1:5])
            payload = _read_exact(out_fd, length)
            if payload is None:
                break
            if kind == b"T" and t_forwarded + len(payload) >= CUT_AFTER:
                keep = max(0, CUT_AFTER - t_forwarded)
                _write_all(1, header)
                if keep:
                    _write_all(1, payload[:keep])
                try:
                    child.kill()
                except OSError:
                    pass
                os._exit(255)
            _write_all(1, header)
            if payload:
                _write_all(1, payload)
            if kind == b"T":
                t_forwarded += len(payload)
    except OSError:
        pass

    rc = child.wait()
    t_err.join(timeout=2.0)
    sys.exit(rc if rc >= 0 else 128 + (-rc))


if __name__ == "__main__":
    main()
"""


def _advance_fs_clock(directory: Path, after_ns: int) -> int:
    probe = directory / f".clock-probe-{os.getpid()}-{os.urandom(4).hex()}"
    deadline = time.monotonic() + 2.0
    while True:
        fd = os.open(probe, os.O_CREAT | os.O_EXCL | os.O_WRONLY | os.O_CLOEXEC, 0o600)
        try:
            ctime_ns = os.fstat(fd).st_ctime_ns
        finally:
            os.close(fd)
            try:
                os.unlink(probe)
            except FileNotFoundError:
                pass
        if ctime_ns > after_ns:
            return ctime_ns
        if time.monotonic() >= deadline:
            return after_ns + 1
        time.sleep(0.005)


def _snapshot_tree(root: Path) -> dict[str, bytes]:
    if not root.exists():
        return {}
    result: dict[str, bytes] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames.sort()
        for fname in sorted(filenames):
            full = Path(dirpath) / fname
            rel = full.relative_to(root).as_posix()
            if full.is_symlink():
                result[rel] = b"SYMLINK:" + os.readlink(full).encode("utf-8")
            else:
                result[rel] = full.read_bytes()
    return result


def _make_tar(
    entries: list[tuple[str, str, bytes | str]],
    *,
    mode: str = "w|gz",
) -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode=mode) as tar:
        for name, kind, payload in entries:
            info = tarfile.TarInfo(name=name)
            if kind == "dir":
                info.type = tarfile.DIRTYPE
                info.mode = 0o755
                tar.addfile(info)
            elif kind == "file":
                data = payload if isinstance(payload, bytes) else payload.encode("utf-8")
                info.type = tarfile.REGTYPE
                info.size = len(data)
                info.mode = 0o644
                tar.addfile(info, io.BytesIO(data))
            elif kind == "symlink":
                info.type = tarfile.SYMTYPE
                info.linkname = str(payload)
                tar.addfile(info)
            elif kind == "hardlink":
                info.type = tarfile.LNKTYPE
                info.linkname = str(payload)
                tar.addfile(info)
            elif kind == "fifo":
                info.type = tarfile.FIFOTYPE
                tar.addfile(info)
            else:
                raise ValueError(f"unsupported tar entry kind: {kind!r}")
    return buf.getvalue()


class ReportsTests(unittest.TestCase):
    def _isolate_env(self, box: Sandbox) -> None:
        patcher = mock.patch.dict(
            os.environ,
            {
                "HOME": str(box.here),
                "XDG_CONFIG_HOME": str(box.here / ".config"),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            },
        )
        patcher.start()
        self.addCleanup(patcher.stop)

    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)
        self._isolate_env(self.box)
        self.box.config()
        self.old: dict[str, bytes] = {}

    def _fresh_box(self) -> Sandbox:
        box = Sandbox()
        self.addCleanup(box.close)
        self._isolate_env(box)
        box.config()
        self.box = box
        return box

    def on(self, *cmd: str) -> subprocess.CompletedProcess[str]:
        argv = cmd or ("./gradlew", "build")
        return self.box.run("--on", "laptop", "--", *argv, timing=FAST)

    def local_reports(self) -> dict[str, bytes]:
        return _snapshot_tree(self.box.repo / "build" / "reports")

    def aside_from(self, stderr: str) -> Path:
        match = re.search(r"^remote-run: reports kept aside in (.+)$", stderr, re.MULTILINE)
        self.assertIsNotNone(match, f"expected aside path in stderr:\n{stderr}")
        assert match is not None
        return Path(match.group(1).strip())

    # --- Helpers for test_only_directories_touched_by_this_run ---

    def changed_after_touching(self, rel_dir: str) -> list[str]:
        base = self.box.here / "changed-tree"
        a_file = base / "a" / "build" / "reports" / "index.html"
        b_file = base / "b" / "build" / "reports" / "index.html"
        for f in (a_file, b_file):
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text("old", encoding="utf-8")
        old_ns = max(
            os.lstat(a_file).st_ctime_ns,
            os.lstat(a_file.parent).st_ctime_ns,
            os.lstat(b_file).st_ctime_ns,
            os.lstat(b_file.parent).st_ctime_ns,
        )
        since_ns = _advance_fs_clock(base, old_ns)
        touched = base / rel_dir / "fresh.html"
        touched.parent.mkdir(parents=True, exist_ok=True)
        touched.write_text("new", encoding="utf-8")
        return helper.changed(str(base), ["**/build/reports"], since_ns)

    # --- Helpers for test_unsafe_place_keeps_reports_aside ---

    def not_ignored(self) -> dict[str, bytes]:
        box = self._fresh_box()
        box.write(".gitignore", "")
        box.write("marker", "remote-not-ignored")
        box.write("build/reports/tests/index.html", "local-not-ignored")
        return self.local_reports()

    def linked_build(self) -> dict[str, bytes]:
        box = self._fresh_box()
        box.write(".gitignore", "build\n")
        outside = box.here / "outside-build"
        (outside / "reports" / "tests").mkdir(parents=True, exist_ok=True)
        (outside / "reports" / "tests" / "index.html").write_text("local-linked", encoding="utf-8")
        (box.repo / "build").symlink_to(outside)
        box.write("marker", "remote-linked")
        return self.local_reports()

    def busy_worktree(self) -> dict[str, bytes]:
        box = self._fresh_box()
        box.write("slow", "60")
        proc = box.start("--here", "--", "./gradlew", "build")
        self.addCleanup(lambda: (proc.terminate(), proc.wait(timeout=5)) if proc.poll() is None else None)
        box.wait_for(box.started)
        (box.repo / "slow").unlink()
        box.write("marker", "remote-busy")
        box.write("build/reports/tests/index.html", "local-busy")
        return self.local_reports()

    # --- Helper for test_archive_cannot_leave_its_directories ---

    def receive_archive(self, member: str) -> list[str]:
        with tempfile.TemporaryDirectory(prefix="remote-run-sec-") as tmp:
            root = Path(tmp).resolve()
            repo = root / "repo"
            repo.mkdir()
            self.box.git("init", "-q", cwd=repo)
            self.box.git("config", "user.name", "Test", cwd=repo)
            self.box.git("config", "user.email", "test@example.com", cwd=repo)
            (repo / ".gitignore").write_text("build/\n", encoding="utf-8")
            self.box.git("add", ".gitignore", cwd=repo)
            self.box.git("commit", "-qm", "init", cwd=repo)

            wt = worktree.find(repo)
            assert wt is not None
            lock = FileLock(str(root / "trees" / "repo.lock"))
            aside = root / "aside" / "run-1"
            escape_dir = root / "escape"
            escape_dir.mkdir()

            tmp_evil_existed = Path("/tmp/evil").exists()
            entries: list[tuple[str, str, bytes | str]] = [
                ("build/reports", "dir", b""),
                ("build/reports/ok.html", "file", b"ok"),
            ]
            if " -> " in member:
                link_name, target = member.split(" -> ", 1)
                entries.append((f"build/reports/{link_name}", "symlink", target))
                entries.append((link_name, "symlink", target))
            else:
                entries.append((member, "file", b"evil"))

            raw = _make_tar(entries)
            before_files = set(_snapshot_tree(root).keys())
            try:
                reports.receive(io.BytesIO(raw), ["build/reports"], wt, lock, aside)
            except reports.ReportError:
                pass
            after_files = set(_snapshot_tree(root).keys())

            written_outside: list[str] = []
            for rel in sorted(after_files - before_files):
                if rel.startswith("repo/build/reports/"):
                    full = root / rel
                    if full.is_symlink():
                        written_outside.append(rel)
                    continue
                if rel == "trees/repo.lock":
                    continue
                written_outside.append(rel)
            if not tmp_evil_existed and Path("/tmp/evil").exists():
                written_outside.append("/tmp/evil")
            return written_outside

    # --- Helper for test_lost_connection_keeps_the_code_and_the_old_report ---

    def run_with_cut_report(self) -> subprocess.CompletedProcess[str]:
        box = self._fresh_box()
        box.config(repo={"reports": ["**/build/reports"]})
        box.write("build/reports/tests/index.html", "old report content")
        self.old = self.local_reports()

        # 5 MiB incompressible payload so 1 MiB cutoff happens mid-report transfer
        box.write("marker", os.urandom(5 * 1024 * 1024))

        ssh_path = box.here / "bin" / "ssh"
        orig_ssh = box.here / "bin" / "ssh.orig"
        ssh_path.rename(orig_ssh)
        ssh_path.write_text(
            _CUT_SSH_WRAPPER.format(orig_ssh=str(orig_ssh), cut_after=1024 * 1024),
            encoding="utf-8",
        )
        ssh_path.chmod(0o755)
        return self.on()

    # --- 5 prescribed tests from the Task 8 brief ---

    def test_reports_come_back_after_success_and_failure(self) -> None:
        for code in ("0", "1"):
            self.box.write("exit-code", code)
            self.box.write("marker", f"run {code}")
            self.box.write("build/reports/old.html", "")
            r = self.on()
            self.assertEqual(r.returncode, int(code))
            self.assertEqual(
                (self.box.repo / "build/reports/tests/index.html").read_text(),
                f"run {code}",
            )
            self.assertFalse((self.box.repo / "build/reports/old.html").exists())
            self.assertEqual(
                (self.box.repo / "build/test-results/test/TEST-a.xml").read_text(),
                f"run {code}",
            )
            lines = r.stderr.splitlines()
            self.assertIn("remote-run: reports copied into this worktree", lines)
            self.assertIn("remote-run: built files here are the old ones", lines)
            self.assertEqual(lines[-1], f"remote-run: exit {code}")
            self.assertLess(
                lines.index("remote-run: built files here are the old ones"),
                len(lines) - 1,
            )

    @unittest.skipUnless(older_python(), "needs Python 3.9, 3.10 or 3.11")
    def test_reports_come_back_from_an_older_python(self) -> None:
        used = self.box.use_python_there(older_python() or "")
        self.box.write("marker", "fresh")
        r = self.on()
        self.assertTrue(used.exists())
        self.assertNotIn("not delivered", r.stderr)
        self.assertEqual((self.box.repo / "build/reports/tests/index.html").read_text(), "fresh")

    def test_closed_directory_in_the_old_report_is_no_obstacle(self) -> None:
        self.box.write("marker", "fresh")
        self.box.write("build/reports/closed/x", "")
        (self.box.repo / "build/reports/closed").chmod(0)
        r = self.on()
        self.assertEqual(r.returncode, 0)
        self.assertEqual((self.box.repo / "build/reports/tests/index.html").read_text(), "fresh")
        self.assertEqual(sorted(p.name for p in (self.box.repo / "build").iterdir()), ["reports", "test-results"])

    def test_only_directories_touched_by_this_run(self) -> None:
        self.assertEqual(self.changed_after_touching("a/build/reports"), ["a/build/reports"])

    def test_unsafe_place_keeps_reports_aside(self) -> None:
        for prepare in (self.not_ignored, self.linked_build, self.busy_worktree):
            with self.subTest(case=prepare.__name__):
                before = prepare()
                r = self.on()
                self.assertEqual(r.returncode, 0, r.stderr)
                self.assertEqual(self.local_reports(), before)
                self.assertTrue(
                    (self.aside_from(r.stderr) / "build/reports/tests/index.html").exists()
                )
                self.assertNotIn("remote-run: reports copied into this worktree", r.stderr)
                self.assertIn("remote-run: built files here are the old ones", r.stderr)

    def test_archive_cannot_leave_its_directories(self) -> None:
        for member in ("../evil", "/tmp/evil", "build/other/x", "link -> /etc"):
            with self.subTest(member=member):
                self.assertEqual(self.receive_archive(member), [])

    def test_lost_connection_keeps_the_code_and_the_old_report(self) -> None:
        r = self.run_with_cut_report()
        self.assertEqual(r.returncode, 0)
        self.assertIn("reports were not delivered", r.stderr)
        self.assertIn("remote-run: built files here are the old ones", r.stderr)
        self.assertEqual(r.stderr.splitlines()[-1], "remote-run: exit 0")
        self.assertEqual(self.local_reports(), self.old)
        leftovers = [
            p.name
            for p in (self.box.repo / "build").iterdir()
            if ".remote-run-" in p.name
        ]
        self.assertEqual(leftovers, [])

    # --- Additional edge-case tests ---

    def test_changed_globs_pruning_symlinks_and_deletions(self) -> None:
        base = self.box.here / "glob-tree"
        base.mkdir()
        stale = base / "stale" / "build" / "reports" / "old.txt"
        stale.parent.mkdir(parents=True)
        stale.write_text("old", encoding="utf-8")
        del_dir = base / "deleted" / "build" / "reports"
        del_dir.mkdir(parents=True)
        to_delete = del_dir / "gone.txt"
        to_delete.write_text("bye", encoding="utf-8")

        old_ns = max(
            os.lstat(stale).st_ctime_ns,
            os.lstat(stale.parent).st_ctime_ns,
            os.lstat(to_delete).st_ctime_ns,
            os.lstat(del_dir).st_ctime_ns,
        )
        since_ns = _advance_fs_clock(base, old_ns)

        # Root match, deep match, nested match inside matched dir, .git, node_modules, symlink
        for rel in (
            "build/reports/root.html",
            "x/y/build/reports/deep.html",
            "x/y/build/reports/nested/build/reports/inner.html",
            ".git/build/reports/ignored.html",
            "node_modules/pkg/build/reports/ignored.html",
        ):
            p = base / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("fresh", encoding="utf-8")

        # Symlinked directory must never be matched or followed
        ext = self.box.here / "ext-reports"
        ext.mkdir()
        (ext / "r.html").write_text("ext", encoding="utf-8")
        (base / "sym" / "build").mkdir(parents=True)
        (base / "sym" / "build" / "reports").symlink_to(ext)

        # Deleting a file updates parent dir ctime
        to_delete.unlink()

        self.assertEqual(
            helper.changed(str(base), ["**/build/reports"], since_ns),
            ["build/reports", "deleted/build/reports", "x/y/build/reports"],
        )
        self.assertEqual(
            helper.changed(str(base), ["build/reports"], since_ns),
            ["build/reports"],
        )
        self.assertEqual(
            helper.changed(str(base), ["*/build/reports"], since_ns),
            ["deleted/build/reports"],
        )

    def test_tracked_file_unignored_staging_and_submodule_git_ignore(self) -> None:
        # 1. Tracked file inside ignored build/ -> must fall back to aside
        box1 = self._fresh_box()
        box1.write("build/reports/tracked.html", "tracked")
        box1.git("add", "-f", "build/reports/tracked.html")
        box1.git("commit", "-qm", "track report")
        box1.write("marker", "from-remote")
        r1 = self.on()
        self.assertEqual(r1.returncode, 0, r1.stderr)
        self.assertEqual(
            (box1.repo / "build/reports/tracked.html").read_text(),
            "tracked",
        )
        self.assertTrue((self.aside_from(r1.stderr) / "build/reports/tests/index.html").exists())

        # 2. Only build/reports/ ignored (staging sibling build/.reports.remote-run-* NOT ignored)
        box2 = self._fresh_box()
        box2.write(".gitignore", "build/reports/\nbuild/test-results/\n")
        box2.git("add", ".gitignore")
        box2.git("commit", "-qm", "narrow ignore")
        box2.write("marker", "narrow-remote")
        r2 = self.on()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertFalse((box2.repo / "build/reports/tests/index.html").exists())
        self.assertTrue((self.aside_from(r2.stderr) / "build/reports/tests/index.html").exists())

        # 3. Submodule whose own .gitignore ignores build/ -> safe in-place replacement
        box3 = self._fresh_box()
        sub_orig = box3.here / "sub-origin"
        sub_orig.mkdir()
        box3.git("init", "-q", cwd=sub_orig)
        box3.git("config", "user.name", "Test", cwd=sub_orig)
        box3.git("config", "user.email", "test@example.com", cwd=sub_orig)
        (sub_orig / ".gitignore").write_text("build/\n", encoding="utf-8")
        box3.git("add", ".gitignore", cwd=sub_orig)
        box3.git("commit", "-qm", "sub init", cwd=sub_orig)
        box3.git("-c", "protocol.file.allow=always", "submodule", "add", "-q", str(sub_orig), "sub")
        box3.git("commit", "-qm", "add sub")

        wt = worktree.find(box3.repo)
        assert wt is not None
        lock = FileLock(str(box3.here / "trees" / "sub.lock"))
        aside = box3.here / "aside" / "sub-run"
        raw = _make_tar([
            ("sub/build/reports", "dir", b""),
            ("sub/build/reports/index.html", "file", b"sub-ok"),
        ])
        left = reports.receive(io.BytesIO(raw), ["sub/build/reports"], wt, lock, aside)
        self.assertEqual(left, [])
        self.assertEqual(
            (box3.repo / "sub/build/reports/index.html").read_text(),
            "sub-ok",
        )

    def test_old_aside_directories_older_than_seven_days_are_cleaned(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        reports_root = self.box.here / "state-reports"
        old_dir = reports_root / "run-old"
        recent_dir = reports_root / "run-recent"
        current_aside = reports_root / "run-current"
        external = self.box.here / "external-keep"
        for d in (old_dir, recent_dir, external):
            d.mkdir(parents=True)
            (d / "f.txt").write_text("x", encoding="utf-8")
        # Make a read-only file inside old_dir to confirm cleanup handles permissions
        (old_dir / "ro.txt").write_text("ro", encoding="utf-8")
        (old_dir / "ro.txt").chmod(0o444)

        symlink_old = reports_root / "link-old"
        symlink_old.symlink_to(external)

        now = time.time()
        eight_days_ago = now - (8 * 86400)
        three_days_ago = now - (3 * 86400)
        os.utime(old_dir, (eight_days_ago, eight_days_ago))
        os.utime(recent_dir, (three_days_ago, three_days_ago))
        os.utime(symlink_old, (eight_days_ago, eight_days_ago), follow_symlinks=False)

        lock = FileLock(str(self.box.here / "trees" / "clean.lock"))
        raw = _make_tar([
            ("build/reports", "dir", b""),
            ("build/reports/ok.html", "file", b"ok"),
        ])
        left = reports.receive(io.BytesIO(raw), ["build/reports"], wt, lock, current_aside)
        self.assertEqual(left, [])
        self.assertFalse(old_dir.exists())
        self.assertTrue(recent_dir.exists())
        self.assertTrue((external / "f.txt").exists())

    def test_local_runs_hold_shared_tree_lock_and_allow_parallel_local_runs(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        _, tree_slug = worktree.names(wt)
        tree_lock_path = self.box.here / ".local" / "state" / "build-forge" / "trees" / f"{tree_slug}.lock"

        self.box.write("slow", "60")
        proc = self.box.start("--here", "--", "./gradlew", "build")
        self.addCleanup(lambda: (proc.terminate(), proc.wait(timeout=5)) if proc.poll() is None else None)
        self.box.wait_for(self.box.started)

        # Shared lock is held -> another shared lock succeeds, exclusive fails
        sh_lock = FileLock(str(tree_lock_path))
        ex_lock = FileLock(str(tree_lock_path))
        self.addCleanup(sh_lock.release)
        self.addCleanup(ex_lock.release)
        self.assertTrue(sh_lock.acquire(shared=True, wait=0))
        sh_lock.release()
        self.assertFalse(ex_lock.acquire(shared=False, wait=0))

        proc.terminate()
        proc.wait(timeout=10)
        self.assertTrue(ex_lock.acquire(shared=False, wait=0))
        ex_lock.release()

        # Orphan process left behind must not hold the tree lock (O_CLOEXEC)
        (self.box.repo / "slow").unlink()
        self.box.write("orphan", "")
        r = self.box.run("--here", "--", "./gradlew", "build")
        self.assertEqual(r.returncode, 0)
        self.assertEqual(len(self.box.sleepers()), 1)
        self.assertTrue(ex_lock.acquire(shared=False, wait=0))
        ex_lock.release()

    def test_truncated_and_corrupt_archives_raise_and_preserve_old_reports(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        self.box.write("build/reports/existing.html", "keep-me")
        lock = FileLock(str(self.box.here / "trees" / "trunc.lock"))
        aside = self.box.here / "aside" / "trunc-run"

        valid_gz = _make_tar([
            ("build/reports", "dir", b""),
            ("build/reports/big.bin", "file", os.urandom(200_000)),
        ], mode="w|gz")
        valid_plain = _make_tar([
            ("build/reports", "dir", b""),
            ("build/reports/big.bin", "file", b"X" * 200_000),
        ], mode="w|")

        for label, bad_bytes in (
            ("empty", b""),
            ("trunc-gz", valid_gz[: len(valid_gz) // 2]),
            ("trunc-plain", valid_plain[: len(valid_plain) // 2]),
            ("garbage", b"not-a-tar-at-all" * 100),
        ):
            with self.subTest(label=label):
                with self.assertRaises(reports.ReportError):
                    reports.receive(io.BytesIO(bad_bytes), ["build/reports"], wt, lock, aside)
                self.assertEqual(
                    (self.box.repo / "build/reports/existing.html").read_text(),
                    "keep-me",
                )
                leftovers = [
                    p.name for p in (self.box.repo / "build").iterdir() if ".remote-run-" in p.name
                ]
                self.assertEqual(leftovers, [])
                self.assertFalse(aside.exists())

        # Plain (uncompressed) valid tar is accepted as well as gzipped tar
        self.assertEqual(
            reports.receive(io.BytesIO(valid_plain), ["build/reports"], wt, lock, aside),
            [],
        )
        self.assertEqual((self.box.repo / "build/reports/big.bin").read_bytes(), b"X" * 200_000)

    def test_messages_for_no_changed_reports_and_mixed_safe_unsafe(self) -> None:
        # No reports configured -> no "reports copied", still prints "built files here are the old ones"
        self.box.config(repo={"reports": []})
        self.box.write("marker", "ignored")
        r = self.on()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertNotIn("reports copied", r.stderr)
        self.assertNotIn("reports kept aside", r.stderr)
        self.assertIn("remote-run: built files here are the old ones", r.stderr)
        self.assertEqual(r.stderr.splitlines()[-1], "remote-run: exit 0")

        # Mixed safe (build/reports) and unsafe (unignored extra/reports)
        wt = worktree.find(self.box.repo)
        assert wt is not None
        lock = FileLock(str(self.box.here / "trees" / "mixed.lock"))
        aside = self.box.here / "aside" / "mixed-run"
        raw = _make_tar([
            ("build/reports", "dir", b""),
            ("build/reports/a.html", "file", b"safe-a"),
            ("extra/reports", "dir", b""),
            ("extra/reports/b.html", "file", b"unsafe-b"),
        ])
        left = reports.receive(
            io.BytesIO(raw),
            ["build/reports", "extra/reports"],
            wt,
            lock,
            aside,
        )
        self.assertEqual(left, ["extra/reports"])
        self.assertEqual((self.box.repo / "build/reports/a.html").read_text(), "safe-a")
        self.assertFalse((self.box.repo / "extra/reports/b.html").exists())
        self.assertEqual((aside / "extra/reports/b.html").read_text(), "unsafe-b")

    def test_archive_security_extra_vectors(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        lock = FileLock(str(self.box.here / "trees" / "extra-sec.lock"))
        aside = self.box.here / "aside" / "extra-sec"
        escape_dir = self.box.here / "escape-target"
        escape_dir.mkdir()

        raw = _make_tar([
            ("build/reports", "dir", b""),
            ("build/reports/ok.txt", "file", b"good"),
            ("build/reports/link", "symlink", str(escape_dir)),
            ("build/reports/link/pwned.txt", "file", b"nope"),
            ("build/reports/hard", "hardlink", "/etc/passwd"),
            ("build/reports/pipe", "fifo", b""),
            ("build/reports_evil/x.txt", "file", b"prefix-spoof"),
            ("build/reports/../../evil.txt", "file", b"traversal"),
            ("build/reports/.git/config", "file", b"dotgit"),
        ])
        left = reports.receive(io.BytesIO(raw), ["build/reports"], wt, lock, aside)
        self.assertEqual(left, [])
        self.assertEqual((self.box.repo / "build/reports/ok.txt").read_text(), "good")
        self.assertEqual(list(escape_dir.iterdir()), [])
        self.assertFalse((self.box.repo / "build/reports/link").is_symlink())
        self.assertFalse((self.box.repo / "build/reports/hard").exists())
        self.assertFalse((self.box.repo / "build/reports/pipe").exists())
        self.assertFalse((self.box.repo / "build/reports_evil").exists())
        self.assertFalse((self.box.repo / "evil.txt").exists())
        self.assertFalse((self.box.repo / "build/reports/.git").exists())

        # Invalid dirs list is rejected cleanly
        for bad_dirs in (["../evil"], ["/abs/dir"], ["build/.git/x"], [""]):
            with self.subTest(bad_dirs=bad_dirs):
                with self.assertRaises(reports.ReportError):
                    reports.receive(io.BytesIO(raw), bad_dirs, wt, lock, aside)

    def test_local_run_waits_for_exclusive_tree_lock_and_cancels_cleanly(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        _, tree_slug = worktree.names(wt)
        tree_lock_path = (
            self.box.here / ".local" / "state" / "build-forge" / "trees" / f"{tree_slug}.lock"
        )

        ex_lock = FileLock(str(tree_lock_path))
        sh_lock = FileLock(str(tree_lock_path))
        self.addCleanup(ex_lock.release)
        self.addCleanup(sh_lock.release)

        # Hold exclusive lock (simulating in-flight report replacement)
        self.assertTrue(ex_lock.acquire(shared=False, wait=0))
        self.box.write("slow", "60")
        proc = self.box.start("--here", "--", "./gradlew", "build")
        self.addCleanup(
            lambda: (proc.terminate(), proc.wait(timeout=5)) if proc.poll() is None else None
        )
        time.sleep(0.3)
        self.assertFalse(self.box.started(), "local run must wait while exclusive tree lock is held")

        # Release exclusive lock -> local run starts and holds shared lock for its lifetime
        ex_lock.release()
        self.box.wait_for(self.box.started)
        self.assertFalse(ex_lock.acquire(shared=False, wait=0))
        self.assertTrue(sh_lock.acquire(shared=True, wait=0))
        sh_lock.release()

        proc.terminate()
        res = self.box.finish(proc)
        self.assertEqual((res.returncode, res.stderr.splitlines()[-1]), (143, "remote-run: exit 143"))
        self.assertTrue(ex_lock.acquire(shared=False, wait=0))

        # Cancelling a local run while it waits on the exclusive tree lock exits cleanly with 143
        calls_before = len(self.box.calls())
        proc2 = self.box.start("--here", "--", "./gradlew", "build")
        self.addCleanup(
            lambda: (proc2.terminate(), proc2.wait(timeout=5)) if proc2.poll() is None else None
        )
        time.sleep(0.2)
        proc2.terminate()
        res2 = self.box.finish(proc2, sec=5)
        self.assertEqual((res2.returncode, res2.stderr.splitlines()[-1]), (143, "remote-run: exit 143"))
        self.assertEqual(len(self.box.calls()), calls_before)
        ex_lock.release()

    def test_swap_failure_rolls_back_aside_and_empty_archive_does_not_claim_copied(self) -> None:
        # Part 1: swap os.rename failure restores target and removes newly created aside files
        wt = worktree.find(self.box.repo)
        assert wt is not None
        self.box.write("build/reports/old.html", "keep-old")
        lock = FileLock(str(self.box.here / "trees" / "swap-fail.lock"))
        aside = self.box.here / "aside" / "swap-fail-run"
        mixed_raw = _make_tar([
            ("build/reports", "dir", b""),
            ("build/reports/new.html", "file", b"new-safe"),
            ("extra/reports", "dir", b""),
            ("extra/reports/b.html", "file", b"unsafe-b"),
        ])

        real_rename = os.rename
        rename_calls = 0

        def _fail_second_rename(src: object, dst: object) -> None:
            nonlocal rename_calls
            rename_calls += 1
            if rename_calls == 2:
                raise OSError("simulated rename failure")
            real_rename(src, dst)

        with mock.patch("remote_run.reports.os.rename", side_effect=_fail_second_rename):
            with self.assertRaises(reports.ReportError):
                reports.receive(
                    io.BytesIO(mixed_raw),
                    ["build/reports", "extra/reports"],
                    wt,
                    lock,
                    aside,
                )

        self.assertEqual((self.box.repo / "build/reports/old.html").read_text(), "keep-old")
        leftovers = [
            p.name for p in (self.box.repo / "build").iterdir() if ".remote-run-" in p.name
        ]
        self.assertEqual(leftovers, [])
        self.assertFalse(aside.exists())

        # Part 2: archive with only disallowed members does not claim "reports copied into this worktree"
        cfg = config.load()
        assert cfg is not None
        repo = cfg.repo_for(wt)
        assert repo is not None
        cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)

        bad_only_raw = _make_tar([
            ("../evil", "file", b"nope"),
            ("build/other/x", "file", b"nope"),
        ])
        with tempfile.TemporaryDirectory() as tmp:
            snap = snapshot.take(wt, Path(tmp))
            job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), False)

            out_buf = io.BytesIO()
            writer = helper.Channel(io.BytesIO(), out_buf)
            writer.send_json({"type": "ready", "tree_dir": "/remote/tree", "bares": {"": "/r/root.git"}})
            writer.send_json({"type": "started"})
            writer.send_json({"type": "exit", "code": 0})
            writer.send_json({"type": "reports", "dirs": ["build/reports"]})
            writer.send(b"T", bad_only_raw)
            writer.send_json({"type": "end"})
            out_buf.seek(0)

            class _FakeProc:
                def __init__(self) -> None:
                    self.stdin = io.BytesIO()
                    self.stdout = out_buf
                    self.stderr = io.BytesIO()
                    self.returncode: int | None = 0

                def poll(self) -> int | None:
                    return self.returncode

                def terminate(self) -> None:
                    pass

                def kill(self) -> None:
                    pass

                def wait(self, timeout: float | None = None) -> int:
                    return 0

            said: list[str] = []
            with (
                mock.patch.object(machine, "open_helper", return_value=_FakeProc()),
                mock.patch.object(snapshot, "push"),
            ):
                outcome = session.run_on(cfg.machines[0], job, FAST, said.append)

            self.assertEqual((outcome.state, outcome.code), ("finished", 0))
            self.assertNotIn("reports copied into this worktree", said)
            self.assertFalse(any("reports kept aside" in msg for msg in said))
            self.assertIn("built files here are the old ones", said)

    def test_swap_cancellation_base_exception_restores_backup_target(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        self.box.write("build/reports/old.html", "keep-old")
        lock = FileLock(str(self.box.here / "trees" / "swap-cancel.lock"))
        aside = self.box.here / "aside" / "swap-cancel-run"
        raw = _make_tar([
            ("build/reports", "dir", b""),
            ("build/reports/new.html", "file", b"new-safe"),
        ])

        real_rename = os.rename
        rename_calls = 0

        def _cancel_second_rename(src: object, dst: object) -> None:
            nonlocal rename_calls
            rename_calls += 1
            if rename_calls == 2:
                raise session.Cancelled(signal.SIGTERM)
            real_rename(src, dst)

        with mock.patch("remote_run.reports.os.rename", side_effect=_cancel_second_rename):
            with self.assertRaises(session.Cancelled):
                reports.receive(
                    io.BytesIO(raw),
                    ["build/reports"],
                    wt,
                    lock,
                    aside,
                )

        self.assertEqual((self.box.repo / "build/reports/old.html").read_text(), "keep-old")
        leftovers = [
            p.name for p in (self.box.repo / "build").iterdir() if ".remote-run-" in p.name
        ]
        self.assertEqual(leftovers, [])

    def test_unreadable_remote_report_file_aborts_delivery_and_preserves_old(self) -> None:
        self.box.config(repo={"reports": ["**/build/reports"]})
        self.box.write("build/reports/tests/index.html", "old-keep")
        old_local = self.local_reports()

        # Custom gradlew that writes a report plus a chmod 000 file inside build/reports
        custom_gradlew = self.box.repo / "gradlew"
        custom_gradlew.write_text(
            "#!/usr/bin/env python3\n"
            "import os, sys\n"
            "from pathlib import Path\n"
            "root = Path(__file__).resolve().parent\n"
            "rdir = root / 'build' / 'reports' / 'tests'\n"
            "rdir.mkdir(parents=True, exist_ok=True)\n"
            "(rdir / 'index.html').write_text('new-partial', encoding='utf-8')\n"
            "secret = rdir / 'unreadable.html'\n"
            "secret.write_text('cant-read', encoding='utf-8')\n"
            "os.chmod(secret, 0)\n"
            "sys.exit(0)\n",
            encoding="utf-8",
        )
        custom_gradlew.chmod(0o755)

        def _restore_perms() -> None:
            for dirpath, _dirnames, filenames in os.walk(self.box.there, followlinks=False):
                for fname in filenames:
                    p = Path(dirpath) / fname
                    try:
                        if not p.is_symlink():
                            os.chmod(p, 0o644)
                    except OSError:
                        pass

        self.addCleanup(_restore_perms)

        r = self.on()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("reports were not delivered:", r.stderr)
        self.assertIn("remote-run: built files here are the old ones", r.stderr)
        self.assertEqual(r.stderr.splitlines()[-1], "remote-run: exit 0")
        self.assertEqual(self.local_reports(), old_local)

    def test_stale_staging_and_backup_dirs_cleaned_when_lock_held(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        build_dir = self.box.repo / "build"
        build_dir.mkdir(parents=True, exist_ok=True)

        stale_stage = build_dir / ".reports.remote-run-12345-deadbeef"
        stale_backup = build_dir / ".reports.remote-run-12345-deadbeef-old"
        unrelated = build_dir / ".reports.keep-me"
        outside = self.box.here / "outside-stale-target"
        outside.mkdir(parents=True, exist_ok=True)
        (outside / "sentinel.txt").write_text("safe", encoding="utf-8")
        stale_symlink = build_dir / ".reports.remote-run-99999-abcdef01"

        for d in (stale_stage, stale_backup, unrelated):
            d.mkdir(parents=True, exist_ok=True)
            (d / "f.txt").write_text("x", encoding="utf-8")
        (stale_stage / "f.txt").chmod(0o444)
        stale_symlink.symlink_to(outside)

        lock = FileLock(str(self.box.here / "trees" / "stale-clean.lock"))
        aside = self.box.here / "aside" / "stale-run"
        raw = _make_tar([
            ("build/reports", "dir", b""),
            ("build/reports/ok.html", "file", b"fresh"),
        ])
        left = reports.receive(io.BytesIO(raw), ["build/reports"], wt, lock, aside)
        self.assertEqual(left, [])
        self.assertFalse(stale_stage.exists())
        self.assertFalse(stale_backup.exists())
        self.assertTrue(unrelated.is_dir())
        self.assertTrue(stale_symlink.is_symlink())
        self.assertEqual((outside / "sentinel.txt").read_text(encoding="utf-8"), "safe")
        self.assertEqual((self.box.repo / "build/reports/ok.html").read_text(encoding="utf-8"), "fresh")

    def test_partial_swap_failure_populates_copied_out_and_prints_already_copied(self) -> None:
        wt = worktree.find(self.box.repo)
        assert wt is not None
        self.box.write("build/reports/old.html", "old-1")
        self.box.write("build/test-results/old.xml", "old-2")
        lock = FileLock(str(self.box.here / "trees" / "partial-swap.lock"))
        aside = self.box.here / "aside" / "partial-swap"
        raw = _make_tar([
            ("build/reports", "dir", b""),
            ("build/reports/new.html", "file", b"new-1"),
            ("build/test-results", "dir", b""),
            ("build/test-results/new.xml", "file", b"new-2"),
        ])

        real_rename = os.rename
        rename_calls = 0

        def _fail_second_target(src: object, dst: object) -> None:
            nonlocal rename_calls
            rename_calls += 1
            # Target 1 (build/reports) uses renames 1 (to backup) and 2 (stage to target).
            # Target 2 (build/test-results) fails on rename 4 (stage to target).
            if rename_calls == 4:
                raise OSError("disk full on second swap")
            real_rename(src, dst)

        copied: list[str] = []
        with mock.patch("remote_run.reports.os.rename", side_effect=_fail_second_target):
            with self.assertRaises(reports.ReportError):
                reports.receive(
                    io.BytesIO(raw),
                    ["build/reports", "build/test-results"],
                    wt,
                    lock,
                    aside,
                    copied_out=copied,
                )

        self.assertEqual(copied, ["build/reports"])
        self.assertEqual((self.box.repo / "build/reports/new.html").read_text(encoding="utf-8"), "new-1")
        self.assertEqual((self.box.repo / "build/test-results/old.xml").read_text(encoding="utf-8"), "old-2")

        # Verify session.run_on prints "(already copied: build/reports)" on partial swap failure
        self.box.write("build/reports/old.html", "old-1b")
        cfg = config.load()
        assert cfg is not None
        repo = cfg.repo_for(wt)
        assert repo is not None
        cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)

        rename_calls = 0
        with tempfile.TemporaryDirectory() as tmp:
            snap = snapshot.take(wt, Path(tmp))
            job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), False)

            out_buf = io.BytesIO()
            writer = helper.Channel(io.BytesIO(), out_buf)
            writer.send_json({"type": "ready", "tree_dir": "/remote/tree", "bares": {"": "/r/root.git"}})
            writer.send_json({"type": "started"})
            writer.send_json({"type": "exit", "code": 0})
            writer.send_json({"type": "reports", "dirs": ["build/reports", "build/test-results"]})
            writer.send(b"T", raw)
            writer.send_json({"type": "end"})
            out_buf.seek(0)

            class _FakeProc:
                def __init__(self) -> None:
                    self.stdin = io.BytesIO()
                    self.stdout = out_buf
                    self.stderr = io.BytesIO()
                    self.returncode: int | None = 0

                def poll(self) -> int | None:
                    return self.returncode

                def terminate(self) -> None:
                    pass

                def kill(self) -> None:
                    pass

                def wait(self, timeout: float | None = None) -> int:
                    return 0

            said: list[str] = []
            with (
                mock.patch.object(machine, "open_helper", return_value=_FakeProc()),
                mock.patch.object(snapshot, "push"),
                mock.patch("remote_run.reports.os.rename", side_effect=_fail_second_target),
            ):
                outcome = session.run_on(cfg.machines[0], job, FAST, said.append)

            self.assertEqual((outcome.state, outcome.code), ("finished", 0))
            self.assertTrue(
                any(
                    "reports were not delivered:" in msg and "(already copied: build/reports)" in msg
                    for msg in said
                ),
                f"expected partial delivery notice in {said!r}",
            )

    def test_helper_keeps_python_39_syntax_and_no_remote_run_imports(self) -> None:
        source = (REPO_ROOT / "remote_run" / "helper.py").read_text(encoding="utf-8")
        tree = ast.parse(source, filename="remote_run/helper.py", feature_version=(3, 9))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name == "remote_run" or alias.name.startswith("remote_run.")
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                self.assertEqual(node.level, 0)
                self.assertFalse(mod == "remote_run" or mod.startswith("remote_run."))


if __name__ == "__main__":
    unittest.main()
