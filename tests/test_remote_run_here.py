from __future__ import annotations

import importlib
import io
import os
import shutil
import signal
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from remote_run import cli, commands, here, worktree
from remote_run.timing import Timing
from tests.remote_fakes import REPO_ROOT, Sandbox


class HereTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)

    def check(self, r: subprocess.CompletedProcess[str], code: int) -> None:
        self.assertEqual((r.returncode, r.stderr.splitlines()[-1]), (code, f"remote-run: exit {code}"))

    def test_runs_here_without_config(self) -> None:
        r = self.box.run("--", "./gradlew", "build", "--console=plain")
        self.check(r, 0)
        self.assertIn("args: build --console=plain\n", r.stdout)
        self.assertEqual(r.stderr.count("remote-run: running here: no config"), 1)

    def test_keeps_the_exit_code(self) -> None:
        self.box.write("exit-code", "3")
        self.check(self.box.run("--", "./gradlew", "build"), 3)

    def test_accepts_only_build_tools(self) -> None:
        alien = shutil.copy(self.box.repo / "gradlew", self.box.here / "gradlew")
        (self.box.repo / "linked").mkdir()
        (self.box.repo / "linked/gradlew").symlink_to(alien)
        for argv in (
            ["rm", "x"],
            ["sh", "-c", "./gradlew build"],
            [str(alien), "build"],
            ["linked/gradlew", "build"],
            ["./cargo", "test"],
            ["gradlew"],
            [],
        ):
            with self.subTest(argv=argv):
                self.check(self.box.run("--", *argv), 2)
        self.assertEqual(self.box.calls(), [])

    def test_outside_git_gradlew_of_the_current_directory_runs(self) -> None:
        shutil.copy(self.box.repo / "gradlew", self.box.here / "gradlew")
        self.check(self.box.run("--", "./gradlew", "build", cwd=self.box.here), 0)

    def test_signal_reaches_the_command(self) -> None:
        self.box.write("slow", "60")
        p = self.box.start("--", "./gradlew", "build")
        self.box.wait_for(self.box.started)
        p.terminate()
        self.check(self.box.finish(p), 143)
        self.assertEqual(self.box.sleepers(), [])

    def test_long_silence_prints_a_line(self) -> None:
        self.box.write("slow", "1")
        self.assertIn(
            "remote-run: still running here",
            self.box.run("--", "./gradlew", "build", timing=Timing(notice=0.3)).stderr,
        )

    def test_launcher_is_executable(self) -> None:
        self.check(
            subprocess.run([REPO_ROOT / "bin/remote-run", "--", "rm"], capture_output=True, text=True),
            2,
        )

    def test_missing_command_returns_127(self) -> None:
        r = self.box.run("--", "gradle", "build", env={"PATH": "/nonexistent"})
        self.check(r, 127)

    def test_missing_separator_or_unknown_option_returns_2(self) -> None:
        for args in ((), ("./gradlew", "build"), ("--unknown", "--", "./gradlew", "build")):
            with self.subTest(args=args):
                self.check(self.box.run(*args), 2)
        self.assertEqual(self.box.calls(), [])

    def test_sigint_and_sighup_reach_the_command(self) -> None:
        for sig in (signal.SIGINT, signal.SIGHUP):
            with self.subTest(sig=sig):
                self.box.write("slow", "60")
                before = len(self.box.calls())
                p = self.box.start("--", "./gradlew", "build")
                self.box.wait_for(lambda: len(self.box.calls()) > before)
                p.send_signal(sig)
                self.check(self.box.finish(p), 128 + int(sig))
                self.assertEqual(self.box.sleepers(), [])

    def test_second_signal_wins_when_child_ignores_first(self) -> None:
        ready = self.box.here / "trapping-ready"
        got_int = self.box.here / "trapping-got-int"
        script = self.box.write(
            "trapping/gradlew",
            (
                "#!/usr/bin/env python3\n"
                "import signal, time\n"
                "from pathlib import Path\n"
                f"ready = Path({str(ready)!r})\n"
                f"got_int = Path({str(got_int)!r})\n"
                "def _on_int(_s, _f):\n"
                "    got_int.write_text('1')\n"
                "signal.signal(signal.SIGINT, _on_int)\n"
                "ready.write_text('1')\n"
                "time.sleep(60)\n"
            ),
        )
        script.chmod(0o755)
        p = self.box.start("--", "./trapping/gradlew", "build")
        self.box.wait_for(ready.exists)
        p.send_signal(signal.SIGINT)
        self.box.wait_for(got_int.exists)
        p.terminate()
        self.check(self.box.finish(p), 143)

    def test_orphan_does_not_hang_run(self) -> None:
        self.box.write("orphan", "")
        r = self.box.run("--", "./gradlew", "build")
        self.check(r, 0)
        self.assertEqual(len(self.box.sleepers()), 1)

    def test_symlinked_launcher_resolves_repo_root(self) -> None:
        link = self.box.here / "bin" / "remote-run"
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(REPO_ROOT / "bin" / "remote-run")
        env = {"HOME": str(self.box.here), "PATH": os.environ.get("PATH", "/usr/bin:/bin")}
        r = subprocess.run(
            [str(link), "--", "./gradlew", "build"],
            cwd=self.box.repo,
            env=env,
            capture_output=True,
            text=True,
        )
        self.check(r, 0)
        self.assertIn("args: build\n", r.stdout)

    def test_fake_gradlew_records_reports_and_env(self) -> None:
        self.box.write("marker", "hello report")
        self.box.write("print-env", "")
        r = self.box.run("--", "./gradlew", "check", env={"CUSTOM_FLAG": "yes"})
        self.check(r, 0)
        self.assertIn(f"cwd: {self.box.repo}\n", r.stdout)
        self.assertIn("CUSTOM_FLAG=yes\n", r.stdout)
        self.assertIn("note\n", r.stderr)
        self.assertEqual(self.box.calls(), [str(self.box.repo)])
        self.assertEqual((self.box.repo / "build/reports/tests/index.html").read_text(), "hello report")
        self.assertEqual((self.box.repo / "build/test-results/test/TEST-a.xml").read_text(), "hello report")


class WorktreeAndCommandsTests(unittest.TestCase):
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

    def test_find_inside_repo_subdir_worktree_and_outside(self) -> None:
        sub = self.box.repo / "sub" / "nested"
        sub.mkdir(parents=True)
        wt_root = worktree.find(self.box.repo)
        wt_sub = worktree.find(sub)
        self.assertEqual(wt_root, wt_sub)
        assert wt_root is not None
        self.assertEqual(wt_root.root, self.box.repo.resolve())
        self.assertEqual(wt_root.common_dir, (self.box.repo / ".git").resolve())

        linked_path = self.box.here / "wt"
        self.box.git("worktree", "add", "-q", str(linked_path))
        wt_linked = worktree.find(linked_path)
        assert wt_linked is not None
        self.assertEqual(wt_linked.root, linked_path.resolve())
        self.assertEqual(wt_linked.common_dir, wt_root.common_dir)

        self.assertIsNone(worktree.find(self.box.here))
        self.assertIsNone(worktree.find(self.box.repo / ".git"))

    def test_git_strips_local_env_vars_and_keeps_caller_overrides(self) -> None:
        other = self.box.here / "other"
        other.mkdir()
        self.box.git("init", "-q", cwd=other)
        with mock.patch.dict(
            os.environ,
            {
                "GIT_DIR": str(other / ".git"),
                "GIT_WORK_TREE": str(other),
                "GIT_INDEX_FILE": str(other / ".git" / "index"),
            },
        ):
            wt = worktree.find(self.box.repo)
            assert wt is not None
            self.assertEqual(wt.root, self.box.repo.resolve())
            override = worktree.git(
                ["rev-parse", "--git-dir"],
                self.box.repo,
                env={"GIT_DIR": str(other / ".git")},
            )
            self.assertEqual(override.decode().strip(), str(other / ".git"))

    def test_resolve_bare_tools_and_nested_gradlew(self) -> None:
        cmd_g = commands.resolve(["gradle", "build"], self.box.repo, self.box.repo)
        self.assertEqual(cmd_g, commands.Command(tool="gradle", argv=("gradle", "build"), program="gradle"))

        cmd_c = commands.resolve(["cargo", "test"], self.box.repo, self.box.repo)
        self.assertEqual(cmd_c, commands.Command(tool="cargo", argv=("cargo", "test"), program="cargo"))

        sub = self.box.repo / "app"
        sub.mkdir()
        cmd_parent = commands.resolve(["../gradlew", "check"], sub, self.box.repo)
        self.assertEqual(
            cmd_parent,
            commands.Command(tool="gradle", argv=("../gradlew", "check"), program="gradlew"),
        )

        nested = self.box.repo / "sub" / "gradlew"
        nested.parent.mkdir()
        shutil.copy(self.box.repo / "gradlew", nested)
        cmd_nested = commands.resolve(["./sub/gradlew", "test"], self.box.repo, self.box.repo)
        self.assertEqual(
            cmd_nested,
            commands.Command(tool="gradle", argv=("./sub/gradlew", "test"), program="sub/gradlew"),
        )

    def test_resolve_refuses_missing_or_directory_gradlew(self) -> None:
        with self.assertRaises(commands.Refused):
            commands.resolve(["./missing/gradlew", "build"], self.box.repo, self.box.repo)
        dir_gradlew = self.box.repo / "dir" / "gradlew"
        dir_gradlew.mkdir(parents=True)
        with self.assertRaises(commands.Refused):
            commands.resolve(["./dir/gradlew", "build"], self.box.repo, self.box.repo)

    def test_resolve_wraps_oserror_from_is_file_as_refused(self) -> None:
        with mock.patch.object(Path, "is_file", side_effect=PermissionError("denied")):
            with self.assertRaises(commands.Refused):
                commands.resolve(["./gradlew", "build"], self.box.repo, self.box.repo)

    def test_here_imports_without_sighup(self) -> None:
        saved = getattr(signal, "SIGHUP", None)
        if saved is None:
            self.skipTest("platform already lacks SIGHUP")
        delattr(signal, "SIGHUP")
        try:
            importlib.reload(here)
            self.assertEqual(here.CANCEL_SIGNALS, (signal.SIGINT, signal.SIGTERM))
        finally:
            setattr(signal, "SIGHUP", saved)
            importlib.reload(here)

    def test_multiline_git_error_and_say_collapse_to_one_line(self) -> None:
        fake = subprocess.CompletedProcess(
            ["git", "status"],
            returncode=128,
            stdout=b"",
            stderr=b"fatal: first line\n\n  hint: second line\r\n",
        )
        with mock.patch("remote_run.worktree.subprocess.run", return_value=fake):
            with self.assertRaises(worktree.GitError) as ctx:
                worktree.git(["status"], self.box.repo)
        self.assertEqual(str(ctx.exception), "fatal: first line; hint: second line")

        stderr_buf = io.StringIO()
        with mock.patch("sys.stderr", stderr_buf):
            cli._say("first line\n\nsecond line\n")
        self.assertEqual(stderr_buf.getvalue(), "remote-run: first line; second line\n")


if __name__ == "__main__":
    unittest.main()
