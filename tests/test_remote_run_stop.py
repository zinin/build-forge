from __future__ import annotations

import signal
import subprocess
import unittest
from dataclasses import replace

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


if __name__ == "__main__":
    unittest.main()
