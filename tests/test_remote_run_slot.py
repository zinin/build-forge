from __future__ import annotations

import ast
import fcntl
import os
import stat
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from remote_run.helper import FileLock, is_locked
from tests.remote_fakes import REPO_ROOT, Sandbox


class SlotTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)
        self.box.config()

    def test_heavy_run_holds_the_slot_until_it_ends(self) -> None:
        self.box.write("slow", "60")
        p = self.box.start("--", "./gradlew", "build")
        self.box.wait_for(self.box.started)
        self.assertTrue(self.box.slot_taken())
        p.terminate()
        p.wait(10)
        self.assertFalse(self.box.slot_taken())

    def test_process_left_behind_does_not_hold_the_slot(self) -> None:
        self.box.write("orphan", "")
        self.box.run("--", "./gradlew", "build")
        self.assertEqual((len(self.box.sleepers()), self.box.slot_taken()), (1, False))

    def test_light_command_takes_no_slot(self) -> None:
        self.box.write("slow", "60")
        p = self.box.start("--", "./gradlew", "test", "--tests", "A")
        self.box.wait_for(self.box.started)
        self.assertFalse(self.box.slot_taken())
        p.terminate()
        p.wait(10)

    def test_inside_exclusive_the_lock_is_not_taken_twice(self) -> None:
        with self.box.busy_here():
            r = self.box.run("--", "./gradlew", "build", env={"HERDR_REVIEW_EXCLUSIVE": "1"})
        self.assertEqual(r.returncode, 0)
        self.assertIn("running here: inside herdr-review exclusive", r.stderr)

    def test_removed_lock_file_does_not_let_two_in(self) -> None:
        a, b, c = (FileLock(str(self.box.here / "x.lock")) for _ in range(3))
        for lock in (a, b, c):
            self.addCleanup(lock.release)
        self.assertTrue(a.acquire())
        got: list[bool] = []
        t = threading.Thread(target=lambda: got.append(b.acquire(wait=3)))
        t.start()
        time.sleep(0.3)
        a.release(remove=True)
        t.join()
        self.assertEqual((got, c.acquire(wait=0)), ([True], False))

    def test_shared_holders_keep_the_exclusive_one_out(self) -> None:
        a, b, c = (FileLock(str(self.box.here / "y.lock")) for _ in range(3))
        for lock in (a, b, c):
            self.addCleanup(lock.release)
        self.assertEqual(
            (a.acquire(shared=True), b.acquire(shared=True), c.acquire(wait=0)),
            (True, True, False),
        )

    def test_is_locked_allows_shared_locks_and_detects_exclusive_locks(self) -> None:
        lock_path = str(self.box.here / "probe-shared.lock")
        lock = FileLock(lock_path)
        self.addCleanup(lock.release)

        self.assertFalse(is_locked(lock_path))
        self.assertTrue(lock.acquire(shared=True, wait=0))
        self.assertFalse(is_locked(lock_path))
        lock.release()

        self.assertTrue(lock.acquire(shared=False, wait=0))
        self.assertTrue(is_locked(lock_path))
        lock.release()
        self.assertFalse(is_locked(lock_path))

    def test_here_flag_takes_the_slot_when_free_and_respects_exclusive(self) -> None:
        self.box.write("slow", "60")
        p = self.box.start("--here", "--", "./gradlew", "test", "--tests", "A")
        self.box.wait_for(self.box.started)
        self.assertTrue(self.box.slot_taken())
        p.terminate()
        p.wait(10)
        self.assertFalse(self.box.slot_taken())

        (self.box.repo / "slow").unlink()
        with self.box.busy_here():
            r_busy = self.box.run("--here", "--", "./gradlew", "build")
            self.assertEqual(r_busy.returncode, 0)
            self.assertEqual(r_busy.stderr.count("remote-run: running here:"), 1)
            self.assertTrue(self.box.slot_taken())

            r_excl = self.box.run(
                "--here", "--", "./gradlew", "build", env={"HERDR_REVIEW_EXCLUSIVE": "1"}
            )
            self.assertEqual(r_excl.returncode, 0)
            self.assertIn("running here: inside herdr-review exclusive", r_excl.stderr)

    def test_local_lock_file_is_never_written_or_removed(self) -> None:
        custom_lock = self.box.here / "herdr" / "exclusive.lock"
        custom_lock.parent.mkdir(parents=True, exist_ok=True)
        custom_lock.write_text("herdr-owner\n", encoding="utf-8")
        self.box.config(local={"lock": str(custom_lock)})

        r1 = self.box.run("--", "./gradlew", "build")
        r2 = self.box.run("--here", "--", "./gradlew", "build")
        self.assertEqual((r1.returncode, r2.returncode), (0, 0))
        self.assertTrue(custom_lock.exists())
        self.assertEqual(custom_lock.read_text(encoding="utf-8"), "herdr-owner\n")

    def test_heavy_run_when_slot_is_busy_does_not_disturb_existing_holder(self) -> None:
        self.box.config(machines=[])
        with self.box.busy_here():
            self.assertTrue(self.box.slot_taken())
            r = self.box.run("--", "./gradlew", "build")
            self.assertEqual(r.returncode, 0)
            self.assertEqual(r.stderr.count("remote-run: running here:"), 1)
            self.assertTrue(self.box.slot_taken())
        self.assertFalse(self.box.slot_taken())

    def test_unknown_option_alongside_here_is_rejected(self) -> None:
        r = self.box.run("--here", "--bogus", "--", "./gradlew", "build")
        self.assertEqual(
            (r.returncode, r.stderr.splitlines()[-1]),
            (2, "remote-run: exit 2"),
        )
        self.assertEqual(self.box.calls(), [])

    def test_file_lock_permissions_cloexec_and_read_write(self) -> None:
        lock_path = self.box.here / "private-dir" / "z.lock"
        lock = FileLock(str(lock_path))
        self.addCleanup(lock.release)

        with self.assertRaises(RuntimeError):
            lock.read()
        with self.assertRaises(RuntimeError):
            lock.write("x")

        self.assertTrue(lock.acquire(wait=0))
        self.assertEqual(stat.S_IMODE(lock_path.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(lock_path.stat().st_mode), 0o600)
        self.assertIsNotNone(lock._fd)
        assert lock._fd is not None
        self.assertTrue(fcntl.fcntl(lock._fd, fcntl.F_GETFD) & fcntl.FD_CLOEXEC)

        # Even with close_fds=False, O_CLOEXEC prevents a child process from inheriting the lock.
        ready_file = self.box.here / "child-ready"
        child = subprocess.Popen(
            [
                sys.executable,
                "-c",
                f"from pathlib import Path; import time; Path({str(ready_file)!r}).write_text('1'); time.sleep(60)",
            ],
            close_fds=False,
        )
        try:
            self.box.wait_for(ready_file.exists)
            self.assertEqual(lock.read(), "")
            lock.write("unit-long-name")
            self.assertEqual(lock.read(), "unit-long-name")
            lock.write("short")
            self.assertEqual(lock.read(), "short")
            lock.release()
            lock.release()  # idempotent

            other = FileLock(str(lock_path))
            self.addCleanup(other.release)
            self.assertTrue(other.acquire(wait=0))
            self.assertEqual(other.read(), "short")
            other.write("")
            self.assertEqual(other.read(), "")
            other.release(remove=True)
            self.assertFalse(lock_path.exists())
        finally:
            child.terminate()
            child.wait(timeout=5)

    def test_file_lock_wait_and_timeout(self) -> None:
        path = str(self.box.here / "wait.lock")
        a, b = FileLock(path), FileLock(path)
        self.addCleanup(a.release)
        self.addCleanup(b.release)

        self.assertTrue(a.acquire(wait=0))
        self.assertFalse(b.acquire(wait=0))
        t0 = time.monotonic()
        self.assertFalse(b.acquire(wait=0.12))
        self.assertGreaterEqual(time.monotonic() - t0, 0.1)

        def _release_soon() -> None:
            time.sleep(0.1)
            a.release()

        t = threading.Thread(target=_release_soon)
        t.start()
        try:
            self.assertTrue(b.acquire(wait=2.0))
        finally:
            t.join()

    def test_stale_inode_race_retries_and_never_lets_two_in(self) -> None:
        # Case 1: unlinked right after b opens inode 1, before b calls flock -> b must reopen inode 2.
        path1 = str(self.box.here / "race1.lock")
        a1, b1, c1 = FileLock(path1), FileLock(path1), FileLock(path1)
        for lock in (a1, b1, c1):
            self.addCleanup(lock.release)
        self.assertTrue(a1.acquire(wait=0))

        real_open = os.open
        first_call = True

        def open_then_unlink(path: str, flags: int, mode: int = 0o777) -> int:
            nonlocal first_call
            fd = real_open(path, flags, mode)
            if first_call and path == path1:
                first_call = False
                a1.release(remove=True)
            return fd

        with mock.patch("remote_run.helper.os.open", side_effect=open_then_unlink):
            self.assertTrue(b1.acquire(wait=0))
        self.assertFalse(c1.acquire(wait=0))

        # Case 2: unlinked AND replaced by d right after b opens inode 1 -> b must see d's lock and fail.
        path2 = str(self.box.here / "race2.lock")
        a2, b2, d2 = FileLock(path2), FileLock(path2), FileLock(path2)
        for lock in (a2, b2, d2):
            self.addCleanup(lock.release)
        self.assertTrue(a2.acquire(wait=0))

        first_call_2 = True

        def open_then_replace(path: str, flags: int, mode: int = 0o777) -> int:
            nonlocal first_call_2
            fd = real_open(path, flags, mode)
            if first_call_2 and path == path2:
                first_call_2 = False
                a2.release(remove=True)
                self.assertTrue(d2.acquire(wait=0))
            return fd

        with mock.patch("remote_run.helper.os.open", side_effect=open_then_replace):
            self.assertFalse(b2.acquire(wait=0))

    def test_slot_taken_does_not_create_missing_lock_file_and_unwritable_lock_falls_back(self) -> None:
        default_lock = self.box.here / ".local" / "state" / "build-forge" / "slot.lock"
        self.assertFalse(default_lock.exists())
        self.assertFalse(self.box.slot_taken())
        self.assertFalse(default_lock.exists())

        bad_lock = self.box.here / "is-a-dir"
        bad_lock.mkdir()
        self.box.config(local={"lock": str(bad_lock)})
        r = self.box.run("--", "./gradlew", "build")
        self.assertEqual((r.returncode, r.stderr.splitlines()[-1]), (0, "remote-run: exit 0"))
        self.assertIn("remote-run: could not open local lock", r.stderr)
        self.assertIn("remote-run: running here: local lock unavailable", r.stderr)
        self.assertNotIn("local slot is busy", r.stderr)
        self.assertEqual(r.stderr.count("remote-run: running here:"), 1)

        r_here = self.box.run("--here", "--", "./gradlew", "build")
        self.assertEqual((r_here.returncode, r_here.stderr.splitlines()[-1]), (0, "remote-run: exit 0"))
        self.assertIn("remote-run: could not open local lock", r_here.stderr)
        self.assertIn("remote-run: running here: --here", r_here.stderr)
        self.assertEqual(r_here.stderr.count("remote-run: running here:"), 1)

    def test_shared_lock_release_refuses_remove_without_unlinking_or_leaking(self) -> None:
        lock_path = self.box.here / "shared-remove.lock"
        a, b, c = (FileLock(str(lock_path)) for _ in range(3))
        for lock in (a, b, c):
            self.addCleanup(lock.release)
        self.assertTrue(a.acquire(shared=True, wait=0))
        self.assertTrue(b.acquire(shared=True, wait=0))
        fd_a = a._fd
        assert fd_a is not None

        with self.assertRaisesRegex(ValueError, "shared"):
            a.release(remove=True)

        self.assertIsNone(a._fd)
        with self.assertRaises(OSError):
            os.fstat(fd_a)
        self.assertTrue(lock_path.exists())
        self.assertFalse(c.acquire(wait=0))
        b.release()
        self.assertTrue(c.acquire(wait=0))

    def test_sandbox_lock_path_expands_tilde_safely_and_fakes_avoids_tomllib(self) -> None:
        fakes_tree = ast.parse(
            (REPO_ROOT / "tests" / "remote_fakes.py").read_text(encoding="utf-8"),
            filename="tests/remote_fakes.py",
        )
        for node in ast.walk(fakes_tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertNotEqual(alias.name, "tomllib")
            elif isinstance(node, ast.ImportFrom):
                self.assertNotEqual(node.module, "tomllib")

        self.box.config(local={"lock": "~/custom/exclusive.lock"})
        self.assertEqual(self.box._lock_path(), self.box.here / "custom" / "exclusive.lock")
        with self.box.busy_here():
            self.assertTrue(self.box.slot_taken())
            self.assertTrue((self.box.here / "custom" / "exclusive.lock").exists())
        self.assertFalse(self.box.slot_taken())

        self.box.config(local={"lock": "~//leading-slash.lock"})
        self.assertEqual(self.box._lock_path(), self.box.here / "leading-slash.lock")

    def test_helper_is_standalone_and_python_39_compatible(self) -> None:
        source = (REPO_ROOT / "remote_run" / "helper.py").read_text(encoding="utf-8")
        tree = ast.parse(source, filename="remote_run/helper.py", feature_version=(3, 9))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    self.assertFalse(
                        alias.name == "remote_run" or alias.name.startswith("remote_run."),
                        f"helper.py must not import {alias.name}",
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                self.assertEqual(node.level, 0, "helper.py must not use relative imports")
                self.assertFalse(
                    mod == "remote_run" or mod.startswith("remote_run."),
                    f"helper.py must not import from {mod}",
                )


if __name__ == "__main__":
    unittest.main()
