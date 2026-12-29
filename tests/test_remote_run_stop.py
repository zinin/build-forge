from __future__ import annotations

import io
import json
import os
import shlex
import signal
import subprocess
import sys
import time
import unittest
from dataclasses import replace
from unittest import mock

from remote_run import cli
from tests.remote_fakes import FAST, Sandbox, user_systemd_works


class StopTests(unittest.TestCase):
    """How a run on the other machine ends when it does not end by itself."""

    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)
        self.box.config()
        self._active_box = self.box
        self._active_how: object = None

    def on(self) -> subprocess.CompletedProcess[str]:
        return self.box.run("--on", "laptop", "--", "./gradlew", "build")

    def start_and_break(
        self,
        how: object,
        *,
        real_systemd: bool = False,
        timing=FAST,
    ) -> subprocess.Popen[str]:
        box = Sandbox(real_systemd=real_systemd)
        self.addCleanup(box.close)
        box.config()
        box.write("slow", "60")
        box.write("orphan", "")
        self.box = box
        self._active_box = box
        self._active_how = how

        stdout_pipe = how == "close stdout"
        proc = box.start(
            "--on",
            "laptop",
            "--",
            "./gradlew",
            "build",
            stdout_pipe=stdout_pipe,
            timing=timing,
        )
        box.wait_for(lambda: box.started() and len(box.sleepers()) >= 2)

        if isinstance(how, signal.Signals):
            proc.send_signal(how)
        elif how == "cut":
            box.cut()
        elif how == "freeze":
            box.freeze()
        elif how == "close stdout":
            assert proc.stdout is not None
            proc.stdout.close()
        else:
            raise AssertionError(f"unknown break mode: {how!r}")
        return proc

    def finish(self, p: subprocess.Popen[str]) -> subprocess.CompletedProcess[str]:
        if self._active_how == "freeze":
            self._active_box.cut()
        return self._active_box.finish(p)

    def test_nothing_is_left_there(self) -> None:
        for how, code in (
            (signal.SIGTERM, 143),
            (signal.SIGKILL, -9),
            ("cut", 75),
            ("freeze", 75),
            ("close stdout", 141),
        ):
            with self.subTest(how=how):
                p = self.start_and_break(how)
                self.box.wait_for(lambda: not self.box.sleepers())
                result = self.finish(p)
                self.assertEqual(result.returncode, code)
                if code != -9:
                    self.assertEqual(result.stderr.splitlines()[-1], f"remote-run: exit {code}")

    @unittest.skipUnless(user_systemd_works(), "needs a systemd user manager")
    def test_real_systemd_kills_what_left_the_session(self) -> None:
        p = self.start_and_break(signal.SIGKILL, real_systemd=True)
        self.box.wait_for(lambda: not self.box.sleepers())
        self.assertEqual(self.finish(p).returncode, -9)

    def test_closed_channel_stops_the_run_at_once(self) -> None:
        # Not only after `silence`: until then the slot there stays taken
        p = self.start_and_break(signal.SIGTERM, timing=replace(FAST, silence=60))
        self.box.wait_for(lambda: not self.box.sleepers())
        self.assertEqual(self.finish(p).returncode, 143)

    def test_closed_stderr_does_not_stop_the_run(self) -> None:
        self.box.write("slow", "3")
        p = self.box.start(
            "--on", "laptop", "--", "./gradlew", "build",
            stderr_pipe=True,
            timing=replace(FAST, notice=0.3),
        )
        self.box.wait_for(self.box.started)
        assert p.stderr is not None
        p.stderr.close()
        self.assertEqual(p.wait(timeout=15), 0)

    def test_nohup_outlives_the_terminal(self) -> None:
        self.box.write("slow", "1")
        for where in (("--here",), ("--on", "laptop")):
            with self.subTest(where=where):
                before = len(self.box.calls())
                p = self.box.start(*where, "--", "./gradlew", "build", wrapper=("nohup",))
                self.box.wait_for(lambda: len(self.box.calls()) > before)
                p.send_signal(signal.SIGHUP)
                self.assertEqual(self.box.finish(p).returncode, 0)

    def test_time_limit(self) -> None:
        self.box.config(machine={"max_minutes": 0.02})
        self.box.write("slow", "60")
        r = self.on()
        self.assertEqual(r.returncode, 75)
        self.assertIn("max_minutes", r.stderr)
        self.box.wait_for(lambda: not self.box.sleepers())

    def test_time_limit_includes_the_preparation(self) -> None:
        # systemd counts from the start of the service: past its limit the real reason would be lost
        self.box.config(machine={"max_minutes": 0.05}, repo={"before": ["sleep", "2"]})
        self.box.write("slow", "60")
        r = self.on()
        self.assertEqual(r.returncode, 75)
        self.assertIn("max_minutes", r.stderr)
        self.assertLess(r.stdout.count("tick"), 9)  # five ticks a second; one second is left, not three

    def test_before_with_background_child_holding_stdout_does_not_hang(self) -> None:
        self.box.config(
            repo={
                "before": [
                    "python3",
                    "-c",
                    (
                        "import subprocess, sys; "
                        f"subprocess.Popen([sys.executable, {str(self.box._sleeper_path)!r}, '60'], "
                        "stdin=subprocess.DEVNULL)"
                    ),
                ]
            }
        )
        t0 = time.monotonic()
        r = self.on()
        elapsed = time.monotonic() - t0
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertLess(elapsed, 8.0)
        self.box.wait_for(lambda: not self.box.sleepers())

    def test_closed_fd2_before_launch_does_not_fail(self) -> None:
        # 1. Running remote-run with fd 2 closed from the shell (2>&-, where sys.stderr is None)
        for argv, expected_out in (
            (["--on", "laptop", "--", "./gradlew", "build"], "args: build"),
            (["--here", "--", "cargo", "test"], "args: test"),
        ):
            with self.subTest(shell_closed_fd2=argv):
                payload = json.dumps({"argv": argv, "timing": FAST.__dict__})
                cmd_str = f"exec {shlex.quote(sys.executable)} {shlex.quote(str(self.box._runner_path))} {shlex.quote(payload)} 2>&-"
                r = subprocess.run(
                    ["/bin/sh", "-c", cmd_str],
                    cwd=self.box.repo,
                    env=self.box._base_env(),
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    timeout=15,
                    check=False,
                )
                self.assertEqual(r.returncode, 0, r.stdout)
                self.assertIn(expected_out, r.stdout)

        # 2. Closing fd 2 after Python initializes sys.stderr exercises _say()'s devnull == target_fd path
        script = (
            "import os, sys\n"
            "from remote_run import cli\n"
            "from remote_run.timing import Timing\n"
            "os.close(2)\n"
            "cli._say('first')\n"
            "assert os.get_inheritable(2), 'fd 2 must be inheritable'\n"
            "cli._say('second')\n"
            f"rc = cli.main(['--here', '--', './gradlew', 'build'], timing=Timing(**{FAST.__dict__!r}))\n"
            "sys.exit(rc)\n"
        )
        r_close2 = subprocess.run(
            [sys.executable, "-c", script],
            cwd=self.box.repo,
            env=self.box._base_env(),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(r_close2.returncode, 0, r_close2.stdout + r_close2.stderr)
        self.assertIn("args: build", r_close2.stdout)

        # 3. Non-fd stderr raising OSError does not raise UnsupportedOperation or leak fds
        class _BrokenStringIO(io.StringIO):
            def write(self, _s: str) -> int:
                raise OSError("broken")

        open_fds_before = len(os.listdir("/proc/self/fd"))
        with mock.patch("sys.stderr", _BrokenStringIO()):
            cli._say("hello")
        open_fds_after = len(os.listdir("/proc/self/fd"))
        self.assertEqual(open_fds_after, open_fds_before)


if __name__ == "__main__":
    unittest.main()
