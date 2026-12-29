from __future__ import annotations

import io
import json
import os
import shutil
import signal
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from remote_run import commands, config, helper, machine, session, snapshot, worktree
from remote_run.config import Machine
from tests.remote_fakes import FAST, Sandbox


class SessionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)
        self.box.config()

    def on(
        self,
        *cmd: str,
        cwd: Path | None = None,
        env: dict[str, str] | None = None,
        timing=FAST,
        extra_opts: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        argv = cmd or ("./gradlew", "build")
        return self.box.run(
            "--on",
            "laptop",
            *extra_opts,
            "--",
            *argv,
            cwd=cwd,
            env=env or {},
            timing=timing,
        )

    # --- Helpers for test_nothing_before_the_start_is_a_result ---

    def _fresh_box(self) -> Sandbox:
        box = Sandbox()
        self.addCleanup(box.close)
        box.config()
        self.box = box
        return box

    def failing_before(self) -> subprocess.CompletedProcess[str]:
        box = self._fresh_box()
        box.config(repo={"before": ["false"]})
        return box.run("--on", "laptop", "--", "./gradlew", "build")

    def jdk_17_there_25_here(self) -> subprocess.CompletedProcess[str]:
        box = self._fresh_box()
        (box.here / "java-version").write_text('openjdk version "25.0.1"\n', encoding="utf-8")
        (box.there / "java-version").write_text('openjdk version "17.0.12"\n', encoding="utf-8")
        return box.run("--on", "laptop", "--", "./gradlew", "build")

    def no_java_there(self) -> subprocess.CompletedProcess[str]:
        box = self._fresh_box()
        (box.there / "bin" / "java").unlink()
        clean_bin = box.there / "no-java-bin"
        clean_bin.mkdir(parents=True, exist_ok=True)
        for name in ("python3", "git", "sh", "systemd-run", "systemctl"):
            src = (
                box.there / "bin" / name
                if (box.there / "bin" / name).exists()
                else Path(shutil.which(name) or f"/usr/bin/{name}")
            )
            if src.exists():
                (clean_bin / name).symlink_to(src)
        box.config(machine={"env": {"PATH": str(clean_bin)}})
        return box.run("--on", "laptop", "--", "./gradlew", "build")

    def cargo_1_90_there(self) -> subprocess.CompletedProcess[str]:
        box = self._fresh_box()
        (box.here / "cargo-version").write_text("cargo 1.93.1\n", encoding="utf-8")
        (box.there / "cargo-version").write_text("cargo 1.90.0\n", encoding="utf-8")
        return box.run("--on", "laptop", "--", "cargo", "test")

    # --- 8 prescribed tests from the Task 7 brief ---

    def test_output_code_and_paths_look_local(self) -> None:
        self.box.write("exit-code", "3")
        self.box.write("app/x", "")
        r = self.box.run("--on", "laptop", "--", "../gradlew", "build", cwd=self.box.repo / "app")
        self.assertEqual((r.returncode, r.stderr.splitlines()[-1]), (3, "remote-run: exit 3"))
        self.assertIn(f"args: build --no-daemon\ncwd: {self.box.repo}/app\n", r.stdout)
        self.assertIn("note\n", r.stderr)
        self.assertNotIn("note", r.stdout)
        self.assertEqual(r.stderr.count('remote-run: running on "laptop"'), 1)
        self.assertEqual(self.box.calls(), [f"{self.box.tree()}/app"])

    def test_environment(self) -> None:
        self.box.write("print-env", "")
        self.box.config(repo={"pass_env": ["APP_TOKEN"]}, machine={"env": {"TZ": "UTC"}})
        r = self.on(
            env={
                "TZ": "Asia/Tokyo",
                "ORG_GRADLE_PROJECT_a": "1",
                "ORG_GRADLE_PROJECT_repoPassword": "p",
                "CARGO_HOME": "/c",
                "RUSTROVER_VM_OPTIONS": "r",
                "APP_TOKEN": "t",
                "OTHER": "o",
            }
        )
        for line in ("TZ=UTC", "ORG_GRADLE_PROJECT_a=1", "APP_TOKEN=t"):
            self.assertIn(line + "\n", r.stdout)
        for name in ("repoPassword", "CARGO_HOME", "RUSTROVER", "OTHER"):
            self.assertNotIn(name, r.stdout)
        self.assertRegex(
            r.stderr,
            r"passing .*ORG_GRADLE_PROJECT_a.*held back: .*ORG_GRADLE_PROJECT_repoPassword",
        )
        self.assertIn("RUSTUP_AUTO_INSTALL=0\n", r.stdout)
        self.assertNotIn("BUILD_FORGE_POWER_SUPPLY=", r.stdout)

    def test_service_limits(self) -> None:
        self.on()
        for limit in ("TimeoutStopSec=10", "Nice=10", "CPUWeight=30", "RuntimeMaxSec=3615"):
            self.assertIn(limit, self.box.service_args())

    def test_nothing_before_the_start_is_a_result(self) -> None:
        for prepare, word in (
            (self.failing_before, "before"),
            (self.jdk_17_there_25_here, "JDK 17"),
            (self.no_java_there, "java"),
            (self.cargo_1_90_there, "cargo 1.90"),
        ):
            with self.subTest(word=word):
                r = prepare()
                self.assertEqual((r.returncode, self.box.calls()), (75, []))
                self.assertRegex(r.stderr, f'"laptop" did not start: .*{word}')

    def test_long_silence_prints_a_line(self) -> None:
        self.box.write("slow", "1")
        self.assertIn(
            'remote-run: still running on "laptop"',
            self.on(timing=replace(FAST, notice=0.3)).stderr,
        )

    # --- Additional edge-case & unit tests ---

    def test_forwarded_filters_groups_caches_and_secrets(self) -> None:
        env = {
            "JAVA_HOME": "/jdk",
            "LANG": "C.UTF-8",
            "LC_ALL": "C.UTF-8",
            "TZ": "UTC",
            "GRADLE_OPTS": "-Xmx2g",
            "JAVA_TOOL_OPTIONS": "-Dfile.encoding=UTF-8",
            "ORG_GRADLE_PROJECT_ok": "1",
            "ORG_GRADLE_PROJECT_api_key": "k",
            "CARGO_INCREMENTAL": "1",
            "CARGO_REGISTRIES_CRATES_IO_TOKEN": "tok",
            "CARGO_HOME": "/cargo",
            "CARGO_TARGET_DIR": "/target",
            "CARGO_BUILD_TARGET_DIR": "/btarget",
            "CARGO_INSTALL_ROOT": "/iroot",
            "RUSTUP_HOME": "/rustup",
            "RUST_BACKTRACE": "1",
            "RUSTC_WRAPPER": "sccache",
            "RUSTDOCFLAGS": "-D warnings",
            "RUSTFLAGS": "-C target-cpu=native",
            "RUSTUP_TOOLCHAIN": "nightly",
            "RUSTROVER_VM_OPTIONS": "nope",
            "RUST_PRIVATE_KEY": "priv",
            "RUST_SECRET_FLAG": "sec",
            "CARGO_MY_CREDENTIAL": "cred",
            "ORG_GRADLE_PROJECT_dbPassword": "pw",
            "EXPLICIT_SECRET": "allowed",
            "UNRELATED": "drop",
        }
        values, held = session.forwarded(env, ["EXPLICIT_SECRET", "MISSING_VAR"])
        self.assertEqual(
            set(values),
            {
                "JAVA_HOME",
                "LANG",
                "LC_ALL",
                "TZ",
                "GRADLE_OPTS",
                "JAVA_TOOL_OPTIONS",
                "ORG_GRADLE_PROJECT_ok",
                "CARGO_INCREMENTAL",
                "RUST_BACKTRACE",
                "RUSTC_WRAPPER",
                "RUSTDOCFLAGS",
                "RUSTFLAGS",
                "RUSTUP_TOOLCHAIN",
                "EXPLICIT_SECRET",
            },
        )
        self.assertEqual(
            set(held),
            {
                "ORG_GRADLE_PROJECT_api_key",
                "CARGO_REGISTRIES_CRATES_IO_TOKEN",
                "RUST_PRIVATE_KEY",
                "RUST_SECRET_FLAG",
                "CARGO_MY_CREDENTIAL",
                "ORG_GRADLE_PROJECT_dbPassword",
            },
        )

    def test_path_rewriter_across_chunk_boundaries(self) -> None:
        needle = b"/remote/cache/tree"
        replacement = b"/remote/cache/tree/local"
        rewriter = session._PathRewriter(needle, replacement)
        sample = b"a /remote/cache/tree/app and /remote/cache/trX and /remote/cache/tree"
        out_parts = [rewriter.feed(sample[i : i + 1]) for i in range(len(sample))]
        out_parts.append(rewriter.flush())
        self.assertEqual(
            b"".join(out_parts),
            b"a /remote/cache/tree/local/app and /remote/cache/trX and /remote/cache/tree/local",
        )

        # Partial trailing prefix at EOF is flushed unchanged
        rewriter2 = session._PathRewriter(b"/abc/def", b"/x")
        self.assertEqual(rewriter2.feed(b"hi /abc/d"), b"hi ")
        self.assertEqual(rewriter2.flush(), b"/abc/d")

    def test_toolchain_version_parsing_and_missing_binaries(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            java_script = bin_dir / "java"
            cargo_script = bin_dir / "cargo"

            for out_line, expected in (
                ('java version "1.8.0_422"', "JDK 8"),
                ('openjdk version "17.0.12" 2024-07-16', "JDK 17"),
                ('openjdk version "25.0.1"', "JDK 25"),
                ("unparseable banner", None),
            ):
                java_script.write_text(
                    f"#!/bin/sh\necho {out_line!r} >&2\n", encoding="utf-8"
                )
                java_script.chmod(0o755)
                self.assertEqual(
                    helper.toolchain("gradle", ["./gradlew", "build"], tmp, {"JAVA_HOME": tmp}),
                    expected,
                )

            with self.assertRaisesRegex(helper.NotStarted, "java"):
                helper.toolchain("gradle", ["./gradlew", "build"], tmp, {"JAVA_HOME": tmp + "/missing"})
            with self.assertRaisesRegex(helper.NotStarted, "java"):
                helper.toolchain("gradle", ["./gradlew", "build"], tmp, {"PATH": "/nonexistent"})

            for out_line, expected in (
                ("cargo 1.93.1 (e513958 2025-12-01)", "cargo 1.93.1"),
                ("cargo 1.90.0-nightly (abc)", "cargo 1.90.0-nightly"),
                ("not cargo", None),
            ):
                cargo_script.write_text(f"#!/bin/sh\necho {out_line!r}\n", encoding="utf-8")
                cargo_script.chmod(0o755)
                self.assertEqual(
                    helper.toolchain("cargo", ["cargo", "+nightly", "test"], tmp, {"PATH": str(bin_dir)}),
                    expected,
                )

            with self.assertRaisesRegex(helper.NotStarted, "cargo"):
                helper.toolchain("cargo", ["cargo", "test"], tmp, {"PATH": "/nonexistent"})

    def test_fresh_wipes_remote_tree_and_normal_run_keeps_cache(self) -> None:
        r1 = self.on()
        self.assertEqual(r1.returncode, 0)
        cache_file = self.box.tree() / "build" / "cache"
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text("warm", encoding="utf-8")

        r2 = self.on()
        self.assertEqual(r2.returncode, 0)
        self.assertTrue(cache_file.exists())

        r3 = self.on(extra_opts=("--fresh",))
        self.assertEqual(r3.returncode, 0)
        self.assertFalse(cache_file.exists())

    def test_orphan_does_not_hang_normal_exit_and_is_cleaned_up(self) -> None:
        self.box.write("orphan", "")
        started = time.monotonic()
        r = self.on()
        elapsed = time.monotonic() - started
        self.assertEqual(r.returncode, 0)
        self.assertLess(elapsed, 10.0)
        self.box.wait_for(lambda: not self.box.sleepers())
        meta = self.box.tree().with_suffix(".json")
        self.assertTrue(meta.exists())

    def test_absolute_gradlew_path_runs_remotely_and_no_daemon_not_duplicated(self) -> None:
        r = self.on(str(self.box.repo / "gradlew"), "build", "--no-daemon")
        self.assertEqual(r.returncode, 0)
        self.assertIn("args: build --no-daemon\n", r.stdout)
        self.assertEqual(r.stdout.count("--no-daemon"), 1)
        self.assertEqual(self.box.calls(), [str(self.box.tree())])

    def test_cli_on_option_validation(self) -> None:
        for args, expected in (
            (("--on",), 2),
            (("--on", "--", "./gradlew", "build"), 2),
            (("--on", "nobody", "--", "./gradlew", "build"), 2),
            (("--here", "--on", "laptop", "--", "./gradlew", "build"), 2),
        ):
            with self.subTest(args=args):
                r = self.box.run(*args)
                self.assertEqual(r.returncode, expected)
                self.assertEqual(r.stderr.splitlines()[-1], f"remote-run: exit {expected}")

        self.box.config(repo={"path": str(self.box.here / "other-repo")})
        r = self.on()
        self.assertEqual(r.returncode, 75)
        self.assertIn('"laptop" did not start:', r.stderr)

    def test_transfer_timeout_returns_not_started(self) -> None:
        r = self.on(timing=replace(FAST, transfer=0.0))
        self.assertEqual(r.returncode, 75)
        self.assertIn('"laptop" did not start:', r.stderr)
        self.assertEqual(self.box.calls(), [])

    def test_missing_local_java_still_runs_when_remote_java_is_present(self) -> None:
        (self.box.here / "bin" / "java").unlink()
        clean_local = self.box.here / "no-java-local"
        clean_local.mkdir(parents=True, exist_ok=True)
        for name in ("python3", "git", "ssh", "sh"):
            src = (
                self.box.here / "bin" / name
                if (self.box.here / "bin" / name).exists()
                else Path(shutil.which(name) or f"/usr/bin/{name}")
            )
            if src.exists():
                (clean_local / name).symlink_to(src)
        r = self.on(env={"PATH": str(clean_local)})
        self.assertEqual(r.returncode, 0)
        self.assertEqual(self.box.calls(), [str(self.box.tree())])

    def test_open_helper_large_payload_does_not_deadlock_probe_all(self) -> None:
        with self.box.path_env():
            silent = Machine(name="silent", ssh="silent.example", root=str(self.box.there / "cache"))
            big_helper = (Path(helper.__file__).read_bytes()) + (b"\n# " + b"x" * 130_000)
            orig_read_bytes = Path.read_bytes

            def _fake_read_bytes(p: Path) -> bytes:
                if p.name == "helper.py":
                    return big_helper
                return orig_read_bytes(p)

            started = time.monotonic()
            with mock.patch.object(Path, "read_bytes", _fake_read_bytes):
                (res,) = machine.probe_all([silent], timeout=0.5)
            self.assertLess(time.monotonic() - started, 2.0)
            self.assertIn("no answer", res.error or "")

    def test_missing_remote_java_home_refuses_before_start(self) -> None:
        self.box.config(machine={"env": {"JAVA_HOME": str(self.box.there / "missing-jdk")}})
        r = self.on()
        self.assertEqual((r.returncode, self.box.calls()), (75, []))
        self.assertRegex(r.stderr, r"laptop: .*JAVA_HOME")

        # Also verify helper.toolchain refuses missing JAVA_HOME directly if it vanishes after probe
        with self.box.path_env():
            cfg = config.load()
            assert cfg is not None
            wt = worktree.find(self.box.repo)
            assert wt is not None
            repo = cfg.repo_for(wt)
            assert repo is not None
            cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)
            with tempfile.TemporaryDirectory() as tmp:
                snap = snapshot.take(wt, Path(tmp))
                job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), False)
                outcome = session.run_on(cfg.machines[0], job, FAST, lambda _s: None)
        self.assertEqual((outcome.state, self.box.calls()), ("not started", []))
        self.assertIn("java", outcome.reason.lower())

    def test_disconnect_after_exit_still_returns_finished(self) -> None:
        with self.box.path_env():
            cfg = config.load()
            assert cfg is not None
            wt = worktree.find(self.box.repo)
            assert wt is not None
            repo = cfg.repo_for(wt)
            assert repo is not None
            cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)

            with tempfile.TemporaryDirectory() as tmp:
                snap = snapshot.take(wt, Path(tmp))
                job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), False)

                # Build a fake helper reply stream that sends ready, started, exit(7), then EOF
                out_buf = io.BytesIO()
                writer = helper.Channel(io.BytesIO(), out_buf)
                writer.send_json({"type": "ready", "tree_dir": "/remote/tree", "bares": {"": "/remote/root.git"}})
                writer.send_json({"type": "started"})
                writer.send_json({"type": "exit", "code": 7})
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
                self.assertEqual(outcome.state, "finished")
                self.assertEqual(outcome.code, 7)
                self.assertIn('running on "laptop"', said)

    def test_stalled_heartbeat_write_does_not_deadlock_teardown(self) -> None:
        with self.box.path_env():
            cfg = config.load()
            assert cfg is not None
            wt = worktree.find(self.box.repo)
            assert wt is not None
            repo = cfg.repo_for(wt)
            assert repo is not None
            cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)

            with tempfile.TemporaryDirectory() as tmp:
                snap = snapshot.take(wt, Path(tmp))
                job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), False)

                write_entered = threading.Event()
                unblock_write = threading.Event()
                close_while_writing: list[bool] = []
                stream_lock = threading.Lock()
                stderr_closed_before_eof: list[bool] = []

                class _StalledStdin:
                    def __init__(self) -> None:
                        self.closed = False

                    def write(self, data: bytes) -> int:
                        with stream_lock:
                            if self.closed:
                                raise ValueError("write to closed file")
                            if bytes(data).startswith(b"H"):
                                write_entered.set()
                                if not unblock_write.wait(timeout=3.0):
                                    raise TimeoutError("deadlocked waiting for terminate")
                                raise BrokenPipeError("ssh terminated")
                            return len(data)

                    def flush(self) -> None:
                        if self.closed:
                            raise ValueError("flush of closed file")

                    def close(self) -> None:
                        if not stream_lock.acquire(timeout=0.5):
                            close_while_writing.append(True)
                            unblock_write.set()
                            with stream_lock:
                                self.closed = True
                            return
                        try:
                            self.closed = True
                        finally:
                            stream_lock.release()

                class _BlockingStdout:
                    def read(self, _n: int = -1) -> bytes:
                        write_entered.wait(timeout=3.0)
                        return b""

                    def close(self) -> None:
                        pass

                class _SlowStderr:
                    def __init__(self) -> None:
                        self.closed = False
                        self._done = threading.Event()

                    def read(self, _n: int = -1) -> bytes:
                        self._done.wait(timeout=3.0)
                        if self.closed:
                            stderr_closed_before_eof.append(True)
                            raise ValueError("read of closed file")
                        return b""

                    def release(self) -> None:
                        self._done.set()

                    def close(self) -> None:
                        self.closed = True
                        self._done.set()

                class _StalledProc:
                    def __init__(self) -> None:
                        self.stdin = _StalledStdin()
                        self.stdout = _BlockingStdout()
                        self.stderr = _SlowStderr()
                        self.returncode: int | None = None

                    def poll(self) -> int | None:
                        return self.returncode

                    def terminate(self) -> None:
                        self.returncode = -15
                        unblock_write.set()
                        self.stderr.release()

                    def kill(self) -> None:
                        self.returncode = -9
                        unblock_write.set()
                        self.stderr.release()

                    def wait(self, timeout: float | None = None) -> int:
                        return self.returncode if self.returncode is not None else 0

                thread_errors: list[BaseException] = []
                orig_hook = threading.excepthook
                threading.excepthook = lambda args: thread_errors.append(args.exc_value)
                try:
                    with mock.patch.object(machine, "open_helper", return_value=_StalledProc()):
                        outcome = session.run_on(
                            cfg.machines[0],
                            job,
                            replace(FAST, heartbeat=0.02),
                            lambda _s: None,
                        )
                finally:
                    threading.excepthook = orig_hook

                self.assertEqual(outcome.state, "not started")
                self.assertEqual(close_while_writing, [])
                self.assertEqual(stderr_closed_before_eof, [])
                self.assertEqual(thread_errors, [])

    def test_signal_during_finally_cleanup_does_not_abort_teardown(self) -> None:
        with self.box.path_env():
            cfg = config.load()
            assert cfg is not None
            wt = worktree.find(self.box.repo)
            assert wt is not None
            repo = cfg.repo_for(wt)
            assert repo is not None
            cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)

            with tempfile.TemporaryDirectory() as tmp:
                snap = snapshot.take(wt, Path(tmp))
                job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), False)

                streams_closed: list[str] = []

                class _TrackStream(io.BytesIO):
                    def __init__(self, label: str, initial: bytes = b"") -> None:
                        super().__init__(initial)
                        self._label = label

                    def close(self) -> None:
                        streams_closed.append(self._label)
                        super().close()

                class _SignalOnTerminateProc:
                    def __init__(self) -> None:
                        self.stdin = _TrackStream("stdin")
                        self.stdout = _TrackStream("stdout")
                        self.stderr = _TrackStream("stderr")
                        self.returncode: int | None = None
                        self._signalled = False

                    def poll(self) -> int | None:
                        return self.returncode

                    def terminate(self) -> None:
                        if not self._signalled:
                            self._signalled = True
                            handler = signal.getsignal(signal.SIGTERM)
                            if callable(handler):
                                handler(signal.SIGTERM, None)
                        self.returncode = -15

                    def kill(self) -> None:
                        self.returncode = -9

                    def wait(self, timeout: float | None = None) -> int:
                        return self.returncode if self.returncode is not None else 0

                prev_sigterm = signal.getsignal(signal.SIGTERM)
                fake_proc = _SignalOnTerminateProc()
                out_buf = io.BytesIO()
                writer = helper.Channel(io.BytesIO(), out_buf)
                writer.send_json({"type": "ready", "tree_dir": "/remote/tree", "bares": {}})
                out_buf.seek(0)
                fake_proc.stdout = _TrackStream("stdout", out_buf.getvalue())

                try:
                    with mock.patch.object(machine, "open_helper", return_value=fake_proc):
                        outcome = session.run_on(cfg.machines[0], job, FAST, lambda _s: None)
                finally:
                    after_sigterm = signal.getsignal(signal.SIGTERM)
                    signal.signal(signal.SIGTERM, prev_sigterm)

                self.assertEqual(outcome.state, "not started")
                self.assertEqual(after_sigterm, prev_sigterm)
                self.assertEqual(set(streams_closed), {"stdin", "stdout", "stderr"})

    def test_relative_gradlew_via_local_repo_dirname_runs_remotely(self) -> None:
        r = self.on(f"../{self.box.repo.name}/gradlew", "build")
        self.assertEqual(r.returncode, 0)
        self.assertIn("args: build --no-daemon\n", r.stdout)
        self.assertEqual(self.box.calls(), [str(self.box.tree())])

    def test_parse_jdk_major_ignores_picked_up_java_tool_options(self) -> None:
        banner = 'Picked up JAVA_TOOL_OPTIONS: -Dapp.version="1.2"\nopenjdk version "25.0.1" 2025-10-21\n'
        self.assertEqual(helper._parse_jdk_major(banner), "JDK 25")

    def test_channel_receive_oserror_yields_clean_outcome(self) -> None:
        with self.box.path_env():
            cfg = config.load()
            assert cfg is not None
            wt = worktree.find(self.box.repo)
            assert wt is not None
            repo = cfg.repo_for(wt)
            assert repo is not None
            cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)

            with tempfile.TemporaryDirectory() as tmp:
                snap = snapshot.take(wt, Path(tmp))
                job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), False)

                class _ErrStdout:
                    def __init__(self, prefix: bytes = b"") -> None:
                        self._buf = io.BytesIO(prefix)

                    def read(self, n: int = -1) -> bytes:
                        data = self._buf.read(n)
                        if data:
                            return data
                        raise OSError("connection reset by peer")

                    def close(self) -> None:
                        pass

                class _ErrProc:
                    def __init__(self, prefix: bytes = b"") -> None:
                        self.stdin = io.BytesIO()
                        self.stdout = _ErrStdout(prefix)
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

                # Before ready -> "not started"
                with mock.patch.object(machine, "open_helper", return_value=_ErrProc()):
                    o1 = session.run_on(cfg.machines[0], job, FAST, lambda _s: None)
                self.assertEqual(o1.state, "not started")

                # After started -> "lost"
                buf = io.BytesIO()
                w = helper.Channel(io.BytesIO(), buf)
                w.send_json({"type": "ready", "tree_dir": "/remote/tree", "bares": {"": "/r/root.git"}})
                w.send_json({"type": "started"})
                with (
                    mock.patch.object(machine, "open_helper", return_value=_ErrProc(buf.getvalue())),
                    mock.patch.object(snapshot, "push"),
                ):
                    o2 = session.run_on(cfg.machines[0], job, FAST, lambda _s: None)
                self.assertEqual(o2.state, "lost")

    def test_helper_refuses_malformed_silence_or_max_minutes(self) -> None:
        with self.box.path_env():
            m = Machine(name="laptop", ssh="laptop.example", root=str(self.box.there / "cache"))
            for bad_field in ({"silence": "not-a-number"}, {"max_minutes": "bad"}, {"max_minutes": -1}):
                with self.subTest(bad_field=bad_field):
                    proc = machine.open_helper(m, "run")
                    try:
                        assert proc.stdin is not None and proc.stdout is not None
                        ch = helper.Channel(proc.stdout, proc.stdin)
                        msg = {
                            "type": "run",
                            "root": m.root,
                            "repo": "r-1",
                            "tree": "t-1",
                            "slots": 1,
                            "unit": "u-1",
                            "stop_wait": 1.0,
                            "min_free_bytes": 0,
                            "fresh": False,
                            "silence": 1.5,
                            "max_minutes": 1.0,
                            "part_paths": [""],
                        }
                        msg.update(bad_field)
                        ch.send_json(msg)
                        frame = ch.receive()
                        self.assertIsNotNone(frame)
                        assert frame is not None
                        kind, payload = frame
                        self.assertEqual(kind, b"J")
                        reply = json.loads(payload.decode("utf-8"))
                        self.assertEqual(reply.get("type"), "refused")
                    finally:
                        if proc.stdin is not None:
                            proc.stdin.close()
                        proc.wait(timeout=3.0)
                        for s in (proc.stdout, proc.stderr):
                            if s is not None:
                                s.close()

    def test_sandbox_finish_honors_timeout_with_open_stdout_pipe(self) -> None:
        self.box.write("slow", "3")
        p = self.box.start("--on", "laptop", "--", "./gradlew", "build", stdout_pipe=True)
        try:
            self.box.wait_for(self.box.started)
            t0 = time.monotonic()
            with self.assertRaises(subprocess.TimeoutExpired):
                self.box.finish(p, sec=0.2)
            self.assertLess(time.monotonic() - t0, 1.5)
        finally:
            p.terminate()
            if p.stdout is not None and not p.stdout.closed:
                p.stdout.close()
            try:
                p.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=2.0)

    def test_tilde_java_home_in_machine_env_is_expanded_for_build(self) -> None:
        jdk_ok = self.box.there / "jdk-ok"
        jdk_java = jdk_ok / "bin" / "java"
        jdk_java.parent.mkdir(parents=True, exist_ok=True)
        jdk_java.write_text(
            '#!/bin/sh\necho \'openjdk version "25.0.1"\' >&2\n',
            encoding="utf-8",
        )
        jdk_java.chmod(0o755)
        self.box.write("print-env", "")
        self.box.config(machine={"env": {"JAVA_HOME": "~/jdk-ok"}})
        r = self.on()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"JAVA_HOME={jdk_ok}\n", r.stdout)
        self.assertNotIn("JAVA_HOME=~/jdk-ok\n", r.stdout)

    def test_nonzero_toolchain_probe_refuses_before_start(self) -> None:
        # Case 1: remote cargo +nightly --version exits non-zero (missing Rust toolchain)
        bad_cargo = self.box.there / "bin" / "cargo"
        bad_cargo.write_text(
            "#!/bin/sh\n"
            'echo "error: toolchain \'nightly\' is not installed" >&2\n'
            "exit 1\n",
            encoding="utf-8",
        )
        bad_cargo.chmod(0o755)
        r_cargo = self.on("cargo", "+nightly", "test")
        self.assertEqual((r_cargo.returncode, self.box.calls()), (75, []))
        self.assertRegex(
            r_cargo.stderr,
            r'"laptop" did not start: .*cargo --version failed \(exit 1\).*nightly',
        )

        # Case 2: remote java -version exits non-zero (broken JDK)
        bad_java = self.box.there / "bin" / "java"
        bad_java.write_text(
            "#!/bin/sh\n"
            'echo "Error: could not open jvm.cfg" >&2\n'
            "exit 1\n",
            encoding="utf-8",
        )
        bad_java.chmod(0o755)
        r_java = self.on("./gradlew", "build")
        self.assertEqual((r_java.returncode, self.box.calls()), (75, []))
        self.assertRegex(
            r_java.stderr,
            r'"laptop" did not start: .*java -version failed \(exit 1\).*jvm\.cfg',
        )

    def test_machine_env_path_used_by_probe_and_remote_setup(self) -> None:
        real_git = shutil.which("git")
        self.assertIsNotNone(real_git)
        assert real_git is not None

        stub_calls = self.box.there / "stub-git-calls"
        stub_git = self.box.there / "bin" / "git"
        stub_git.write_text(
            f"#!{sys.executable}\n"
            "import os, sys\n"
            f"with open({str(stub_calls)!r}, 'a', encoding='utf-8') as fh:\n"
            "    fh.write(' '.join(sys.argv[1:]) + '\\n')\n"
            "args = sys.argv[1:]\n"
            "if '--version' in args:\n"
            "    sys.stdout.write('git version 2.39.0\\n')\n"
            "    sys.exit(0)\n"
            "if any(a.startswith('--attr-source') for a in args):\n"
            "    sys.stderr.write(\"error: unknown option 'attr-source'\\n\")\n"
            "    sys.exit(129)\n"
            f"os.execv({real_git!r}, [{real_git!r}, *args])\n",
            encoding="utf-8",
        )
        stub_git.chmod(0o755)

        modern_bin = self.box.there / "modern-git-bin"
        modern_bin.mkdir(parents=True, exist_ok=True)
        (modern_bin / "git").symlink_to(real_git)

        # Without machine.env PATH override, probe sees stub git 2.39.0 and rejects
        p_old = helper.probe(
            {
                "root": str(self.box.there / "cache"),
                "slots": 1,
                "repo": "",
                "tree": "",
                "java_home": None,
                "env": {
                    "HOME": str(self.box.there),
                    "PATH": os.pathsep.join([str(self.box.there / "bin"), "/usr/bin", "/bin"]),
                    "BUILD_FORGE_POWER_SUPPLY": str(self.box.there / "power_supply"),
                },
            }
        )
        self.assertEqual(p_old["git"], "2.39.0")
        self.assertIn(
            "2.41",
            machine.unfit_reason(
                machine.Probe(
                    machine=Machine(name="laptop", ssh="laptop.example", root=str(self.box.there / "cache")),
                    git=p_old["git"],
                )
            )
            or "",
        )

        if stub_calls.exists():
            stub_calls.unlink()

        remote_path = os.pathsep.join(
            [
                str(modern_bin),
                str(self.box.there / "bin"),
                str(Path(sys.executable).resolve().parent),
                str(Path(real_git).resolve().parent),
                "/usr/local/bin",
                "/usr/bin",
                "/bin",
            ]
        )
        self.box.config(machine={"env": {"PATH": remote_path}})

        # `--on laptop` runs probe AND remote helper setup end-to-end using machine.env["PATH"]
        r = self.on()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertEqual(self.box.calls(), [str(self.box.tree())])
        self.assertFalse(
            stub_calls.exists(),
            f"stub git on default PATH should not have been called: "
            f"{stub_calls.read_text(encoding='utf-8') if stub_calls.exists() else ''}",
        )

    def test_fresh_runs_before_make_room_and_clears_stale_metadata(self) -> None:
        tree_dir = self.box.tree()
        meta_path = tree_dir.with_suffix(".json")
        cache_file = tree_dir / "build" / "cache"
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text("stale-cache", encoding="utf-8")
        meta_path.write_text('{"path":"/old","used":1,"bytes":123}\n', encoding="utf-8")

        # Case 1: --fresh followed by a failing `before` hook wipes cache and clears stale <tree>.json
        self.box.config(repo={"before": ["false"]})
        r = self.on(extra_opts=("--fresh",))
        self.assertEqual(r.returncode, 75)
        self.assertFalse(cache_file.exists(), "--fresh must wipe stale tree contents")
        self.assertFalse(meta_path.exists(), "stale <tree>.json must stay removed when run fails at before")
        self.assertTrue(tree_dir.is_dir())

        # Case 2: --fresh runs BEFORE make_room() (wiping tree_dir + meta_path even if make_room refuses)
        meta_path.write_text('{"path":"/old","used":1,"bytes":123}\n', encoding="utf-8")
        with self.box.path_env():
            cfg = config.load()
            assert cfg is not None
            wt = worktree.find(self.box.repo)
            assert wt is not None
            repo = cfg.repo_for(wt)
            assert repo is not None
            cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)
            with tempfile.TemporaryDirectory() as tmp:
                snap = snapshot.take(wt, Path(tmp))
                job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), fresh=True)
                tight_machine = replace(cfg.machines[0], min_free_disk_gib=1_000_000.0)
                outcome = session.run_on(tight_machine, job, FAST, lambda _s: None)
        self.assertEqual(outcome.state, "not started")
        self.assertIn("disk", outcome.reason.lower())
        self.assertFalse(tree_dir.exists(), "--fresh must wipe tree_dir before make_room()")
        self.assertFalse(meta_path.exists(), "--fresh must clear stale <tree>.json before make_room()")

    def test_rebuilt_worktree_emits_notice(self) -> None:
        r1 = self.on()
        self.assertEqual(r1.returncode, 0, r1.stderr)
        (self.box.tree() / ".git" / "HEAD").unlink()
        r2 = self.on()
        self.assertEqual(r2.returncode, 0, r2.stderr)
        self.assertIn('remote-run: rebuilt worktree on "laptop":', r2.stderr)

    def test_symlinked_remote_root_rewrites_paths_and_runs_before_in_realpath(self) -> None:
        real_root = self.box.there / "real-cache"
        real_root.mkdir(parents=True, exist_ok=True)
        link_root = self.box.there / "link-cache"
        link_root.symlink_to(real_root)
        self.box.config(
            machine={"root": str(link_root)},
            repo={
                "before": [
                    "python3",
                    "-c",
                    "import os, sys; sys.exit(0 if os.getcwd() == os.path.realpath(os.getcwd()) else 1)",
                ]
            },
        )
        r = self.on()
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn(f"cwd: {self.box.repo}\n", r.stdout)

    def test_prep_keepalive_notice_before_start(self) -> None:
        self.box.config(repo={"before": ["sleep", "0.5"]})
        r = self.on(timing=replace(FAST, notice=0.15))
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('remote-run: still preparing on "laptop"', r.stderr)

    def test_prepared_launch_handshake_states_and_helper_guard(self) -> None:
        with self.box.path_env():
            cfg = config.load()
            assert cfg is not None
            wt = worktree.find(self.box.repo)
            assert wt is not None
            repo = cfg.repo_for(wt)
            assert repo is not None
            cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)

            def _sent_json_types(raw_stdin: bytes) -> list[str]:
                ch = helper.Channel(io.BytesIO(raw_stdin), io.BytesIO())
                types: list[str] = []
                while True:
                    frame = ch.receive()
                    if frame is None:
                        break
                    kind, payload = frame
                    if kind == b"J":
                        types.append(str(json.loads(payload.decode("utf-8")).get("type")))
                return types

            def _run_mock(messages: list[dict[str, object]]) -> tuple[session.Outcome, list[str]]:
                out_buf = io.BytesIO()
                writer = helper.Channel(io.BytesIO(), out_buf)
                for m in messages:
                    writer.send_json(m)
                out_buf.seek(0)
                captured = bytearray()

                class _CaptureStdin(io.BytesIO):
                    def write(self, b: object) -> int:
                        data = bytes(b)  # type: ignore[arg-type]
                        captured.extend(data)
                        return super().write(data)

                stdin_buf = _CaptureStdin()

                class _FakeProc:
                    def __init__(self) -> None:
                        self.stdin = stdin_buf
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

                with tempfile.TemporaryDirectory() as tmp:
                    snap = snapshot.take(wt, Path(tmp))
                    job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), False)
                    with (
                        mock.patch.object(machine, "open_helper", return_value=_FakeProc()),
                        mock.patch.object(snapshot, "push"),
                    ):
                        outcome = session.run_on(cfg.machines[0], job, FAST, lambda _s: None)
                return outcome, _sent_json_types(bytes(captured))

            ready = {"type": "ready", "tree_dir": "/remote/tree", "bares": {"": "/r/root.git"}}

            # 1. Drop after prepared -> launch (before started) is conservatively "lost"
            o_lost, sent_lost = _run_mock([ready, {"type": "prepared"}])
            self.assertEqual((o_lost.state, o_lost.code), ("lost", 75))
            self.assertIn("launch", sent_lost)

            # 2. Explicit refused after launch (e.g. Popen OSError) stays "not started"
            o_refused, sent_refused = _run_mock(
                [ready, {"type": "prepared"}, {"type": "refused", "reason": "gradlew: Permission denied"}]
            )
            self.assertEqual(o_refused.state, "not started")
            self.assertIn("Permission denied", o_refused.reason)
            self.assertIn("launch", sent_refused)

            # 3. Drop before prepared (during lay_out/before) stays "not started"
            o_early, sent_early = _run_mock([ready])
            self.assertEqual(o_early.state, "not started")
            self.assertNotIn("launch", sent_early)

            # 4. Real helper waits for "launch" after "prepared" and refuses unexpected messages without Popen
            m = cfg.machines[0]
            with tempfile.TemporaryDirectory() as tmp:
                snap = snapshot.take(wt, Path(tmp))
                repo_slug, tree_slug = worktree.names(wt)
                proc = machine.open_helper(m, "run")
                try:
                    assert proc.stdin is not None and proc.stdout is not None
                    ch = helper.Channel(proc.stdout, proc.stdin)
                    ch.send_json(
                        {
                            "type": "run",
                            "root": m.root,
                            "repo": repo_slug,
                            "tree": tree_slug,
                            "slots": m.slots,
                            "unit": "u-launch-guard",
                            "stop_wait": 1.0,
                            "min_free_bytes": 0,
                            "fresh": False,
                            "silence": 5.0,
                            "max_minutes": 1.0,
                            "part_paths": [p.path for p in snap.parts],
                            "machine_env": dict(m.env),
                        }
                    )
                    frame = ch.receive()
                    assert frame is not None
                    ready_msg = json.loads(frame[1].decode("utf-8"))
                    self.assertEqual(ready_msg["type"], "ready")
                    for part in snap.parts:
                        snapshot.push(
                            part,
                            Path(tmp),
                            f"{m.ssh}:{ready_msg['bares'][part.path]}",
                            tree_slug,
                            ssh=machine.SSH,
                            timeout=15.0,
                        )
                    ch.send_json(
                        {
                            "type": "go",
                            "parts": [
                                {"path": p.path, "commit": p.commit, "head": p.head}
                                for p in snap.parts
                            ],
                            "absent": list(snap.absent),
                            "cwd_rel": "",
                            "tool": cmd.tool,
                            "argv": list(cmd.argv),
                            "program": cmd.program,
                            "env": {},
                            "machine_env": dict(m.env),
                            "keep": list(repo.keep),
                            "before": [],
                            "reports": [],
                            "local_toolchain": None,
                            "source": str(wt.root),
                        }
                    )
                    prep_frame = ch.receive()
                    assert prep_frame is not None
                    self.assertEqual(json.loads(prep_frame[1].decode("utf-8"))["type"], "prepared")
                    self.assertEqual(self.box.calls(), [])
                    ch.send_json({"type": "unexpected"})
                    ref_frame = ch.receive()
                    assert ref_frame is not None
                    ref_msg = json.loads(ref_frame[1].decode("utf-8"))
                    self.assertEqual(ref_msg["type"], "refused")
                    self.assertIn("launch", ref_msg["reason"])
                    self.assertEqual(self.box.calls(), [])
                finally:
                    if proc.stdin is not None:
                        proc.stdin.close()
                    proc.wait(timeout=5.0)
                    for s in (proc.stdout, proc.stderr):
                        if s is not None:
                            s.close()

    def test_pre_ready_timeout_aborts_stalled_open_helper_and_stalled_ready(self) -> None:
        with self.box.path_env():
            cfg = config.load()
            assert cfg is not None
            wt = worktree.find(self.box.repo)
            assert wt is not None
            repo = cfg.repo_for(wt)
            assert repo is not None
            cmd = commands.resolve(["./gradlew", "build"], self.box.repo, wt.root)
            tight = replace(FAST, probe=0.1, stop_wait=0.1, silence=0.05)

            with tempfile.TemporaryDirectory() as tmp:
                snap = snapshot.take(wt, Path(tmp))
                job = session.Job(wt, repo, cmd, self.box.repo, snap, Path(tmp), False)

                # 1. Stalled SSH never reads stdin (blocks open_helper write of helper.py)
                silent = Machine(name="silent", ssh="silent.example", root=str(self.box.there / "cache"))
                t0 = time.monotonic()
                outcome_write = session.run_on(silent, job, tight, lambda _s: None)
                elapsed_write = time.monotonic() - t0
                self.assertEqual(outcome_write.state, "not started")
                self.assertIn("did not become ready", outcome_write.reason)
                self.assertLess(elapsed_write, 3.0)
                self.assertEqual(self.box._ssh_pids(), [])

                # 2. SSH accepts helper.py + run_msg, then stalls before sending ready
                got_run = self.box.here / "got-run-msg"
                helper_len = len(Path(helper.__file__).read_bytes())
                stall_script = (
                    "import struct, sys, time\n"
                    f"n = {helper_len}\n"
                    "buf = bytearray()\n"
                    "while len(buf) < n:\n"
                    "    c = sys.stdin.buffer.read(n - len(buf))\n"
                    "    if not c: break\n"
                    "    buf.extend(c)\n"
                    "hdr = sys.stdin.buffer.read(5)\n"
                    "if len(hdr) == 5:\n"
                    "    (length,) = struct.unpack('>I', hdr[1:5])\n"
                    "    rem = length\n"
                    "    while rem > 0:\n"
                    "        c = sys.stdin.buffer.read(rem)\n"
                    "        if not c: break\n"
                    "        rem -= len(c)\n"
                    f"    open({str(got_run)!r}, 'w').write('ok')\n"
                    "time.sleep(60)\n"
                )
                spawned: list[subprocess.Popen[bytes]] = []

                def _open_stalling_before_ready(
                    _m: Machine, _mode: str, *, service=(), on_spawn=None
                ) -> subprocess.Popen[bytes]:
                    p = subprocess.Popen(
                        [sys.executable, "-c", stall_script],
                        stdin=subprocess.PIPE,
                        stdout=subprocess.PIPE,
                        stderr=subprocess.PIPE,
                    )
                    spawned.append(p)
                    if on_spawn is not None:
                        on_spawn(p)
                    assert p.stdin is not None
                    p.stdin.write(Path(helper.__file__).read_bytes())
                    p.stdin.flush()
                    return p

                t1 = time.monotonic()
                with mock.patch.object(
                    machine, "open_helper", side_effect=_open_stalling_before_ready
                ):
                    outcome_ready = session.run_on(cfg.machines[0], job, tight, lambda _s: None)
                elapsed_ready = time.monotonic() - t1

                self.assertEqual(outcome_ready.state, "not started")
                self.assertIn("did not become ready", outcome_ready.reason)
                self.assertLess(elapsed_ready, 3.0)
                self.assertTrue(got_run.exists(), "child should have received helper.py and run_msg")
                self.assertEqual(len(spawned), 1)
                self.assertIsNotNone(spawned[0].poll(), "stalled child process must be terminated")


class SecretEnvFilterTests(unittest.TestCase):
    def test_camelcase_and_signing_key_secrets_are_held_back_unless_explicit(self) -> None:
        secrets = (
            "ORG_GRADLE_PROJECT_apiKey",
            "ORG_GRADLE_PROJECT_nvdApiKey",
            "ORG_GRADLE_PROJECT_accessKey",
            "ORG_GRADLE_PROJECT_signingInMemoryKey",
            "ORG_GRADLE_PROJECT_signingKey",
            "ORG_GRADLE_PROJECT_mavenPassphrase",
            "ORG_GRADLE_PROJECT_dbPasswd",
        )
        non_secrets = (
            "ORG_GRADLE_PROJECT_skipSigning",
            "ORG_GRADLE_PROJECT_signingEnabled",
        )
        env = {name: f"val-{idx}" for idx, name in enumerate((*secrets, *non_secrets))}

        values, held = session.forwarded(env, [])
        self.assertEqual(set(values), set(non_secrets))
        self.assertEqual(set(held), set(secrets))

        values_explicit, held_explicit = session.forwarded(env, list(secrets))
        self.assertEqual(set(values_explicit), set(env))
        self.assertEqual(held_explicit, [])

    def test_cargo_clippy_and_rustc_wrapper_toolchain_checks(self) -> None:
        self.assertEqual(helper._cargo_subcommand(["cargo", "clippy"]), "clippy")
        self.assertEqual(
            helper._cargo_subcommand(["cargo", "+nightly", "--locked", "-v", "--color", "always", "clippy"]),
            "clippy",
        )
        self.assertEqual(
            helper._cargo_subcommand(["cargo", "--color=never", "-q", "test"]),
            "test",
        )
        self.assertIsNone(helper._cargo_subcommand(["cargo", "--", "clippy"]))

        with tempfile.TemporaryDirectory() as tmp:
            bin_dir = Path(tmp) / "bin"
            bin_dir.mkdir()
            no_clippy = Path(tmp) / "no-clippy"
            cargo_script = bin_dir / "cargo"
            cargo_script.write_text(
                f"#!{sys.executable}\n"
                "import sys\n"
                "from pathlib import Path\n"
                "args = sys.argv[1:]\n"
                "rest = args[1:] if args and args[0].startswith('+') else args\n"
                "if rest == ['--version']:\n"
                "    print('cargo 1.93.1')\n"
                "    sys.exit(0)\n"
                "if rest == ['clippy', '--version']:\n"
                f"    if Path({str(no_clippy)!r}).exists():\n"
                "        sys.stderr.write(\"error: 'cargo-clippy' is not installed\\n\")\n"
                "        sys.exit(1)\n"
                "    print('clippy 0.1.93')\n"
                "    sys.exit(0)\n"
                "sys.exit(2)\n",
                encoding="utf-8",
            )
            cargo_script.chmod(0o755)
            wrapper_bin = bin_dir / "my-wrapper"
            wrapper_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            wrapper_bin.chmod(0o755)
            rel_wrapper = Path(tmp) / "tools" / "rel-wrap"
            rel_wrapper.parent.mkdir()
            rel_wrapper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            rel_wrapper.chmod(0o755)

            base_env = {"PATH": str(bin_dir)}
            # clippy present -> ok
            self.assertEqual(
                helper.toolchain("cargo", ["cargo", "+nightly", "--locked", "clippy"], tmp, base_env),
                "cargo 1.93.1",
            )
            # clippy missing -> NotStarted
            no_clippy.touch()
            with self.assertRaisesRegex(helper.NotStarted, "clippy"):
                helper.toolchain("cargo", ["cargo", "+nightly", "--locked", "clippy"], tmp, base_env)
            # cargo test unaffected when clippy missing
            self.assertEqual(
                helper.toolchain("cargo", ["cargo", "test"], tmp, base_env),
                "cargo 1.93.1",
            )
            no_clippy.unlink()

            # Missing RUSTC_WRAPPER / RUSTC_WORKSPACE_WRAPPER -> NotStarted
            with self.assertRaisesRegex(helper.NotStarted, "RUSTC_WRAPPER"):
                helper.toolchain("cargo", ["cargo", "test"], tmp, {**base_env, "RUSTC_WRAPPER": "missing-wrapper"})
            with self.assertRaisesRegex(helper.NotStarted, "RUSTC_WORKSPACE_WRAPPER"):
                helper.toolchain(
                    "cargo",
                    ["cargo", "test"],
                    tmp,
                    {**base_env, "RUSTC_WORKSPACE_WRAPPER": "/nonexistent/wrapper"},
                )
            # Present wrappers (PATH name, relative path, absolute path, cleared) -> ok
            for extra in (
                {"RUSTC_WRAPPER": "my-wrapper"},
                {"RUSTC_WRAPPER": "tools/rel-wrap"},
                {"RUSTC_WORKSPACE_WRAPPER": str(wrapper_bin)},
                {"RUSTC_WRAPPER": ""},
            ):
                with self.subTest(extra=extra):
                    self.assertEqual(
                        helper.toolchain("cargo", ["cargo", "test"], tmp, {**base_env, **extra}),
                        "cargo 1.93.1",
                    )

    def test_cargo_clippy_and_rustc_wrapper_end_to_end_on_remote(self) -> None:
        with Sandbox() as box:
            box.config()
            no_clippy = box.there / "no-clippy"
            no_clippy.touch()

            # 1. Missing clippy on remote refuses before start via --on (exit 75, calls == [])
            r_no_clippy = box.run("--on", "laptop", "--", "cargo", "+nightly", "--locked", "clippy")
            self.assertEqual((r_no_clippy.returncode, box.calls()), (75, []))
            self.assertRegex(r_no_clippy.stderr, r'"laptop" did not start: .*clippy')
            no_clippy.unlink()

            # 2. Missing RUSTC_WRAPPER refuses before start via --on (exit 75, calls == [])
            r_bad = box.run(
                "--on", "laptop", "--", "cargo", "test", env={"RUSTC_WRAPPER": "missing-wrapper"}
            )
            self.assertEqual((r_bad.returncode, box.calls()), (75, []))
            self.assertRegex(r_bad.stderr, r'"laptop" did not start: .*RUSTC_WRAPPER')

            # 3. Available clippy + executable remote RUSTC_WRAPPER + cleared missing RUSTC_WORKSPACE_WRAPPER succeeds
            remote_wrapper = box.there / "bin" / "my-wrapper"
            remote_wrapper.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            remote_wrapper.chmod(0o755)
            box.config(machine={"env": {"RUSTC_WORKSPACE_WRAPPER": ""}})
            r_ok = box.run(
                "--on",
                "laptop",
                "--",
                "cargo",
                "+nightly",
                "--locked",
                "clippy",
                env={
                    "RUSTC_WRAPPER": "my-wrapper",
                    "RUSTC_WORKSPACE_WRAPPER": "/nonexistent/wrapper",
                },
            )
            self.assertEqual(r_ok.returncode, 0, r_ok.stderr)
            self.assertEqual(box.calls(), [str(box.tree())])

    def test_finish_on_end_waits_for_max_of_five_stop_wait_and_double_silence(self) -> None:
        from remote_run.timing import Timing

        wt = worktree.Worktree(root=Path("/tmp/wt-gc"), common_dir=Path("/tmp/wt-gc/.git"))
        repo = config.Repo(path=wt.root)
        cmd = commands.Command(tool="gradle", argv=("./gradlew", "build"), program="gradlew")
        part = snapshot.Part(path="", commit="a" * 40, head="a" * 40, source=wt.root)
        job = session.Job(wt, repo, cmd, wt.root, snapshot.Snapshot((part,), ()), Path("/tmp/store"), False)
        mach = Machine(name="laptop", ssh="laptop.example", root="~/cache")

        for timing_cfg, expected_wait in (
            (Timing(), 120.0),
            (FAST, 5.0),
            (replace(FAST, stop_wait=20.0, silence=1.5), 20.0),
        ):
            with self.subTest(expected_wait=expected_wait):
                out_buf = io.BytesIO()
                writer = helper.Channel(io.BytesIO(), out_buf)
                writer.send_json({"type": "ready", "tree_dir": "/remote/tree", "bares": {"": "/r/root.git"}})
                writer.send_json({"type": "prepared"})
                writer.send_json({"type": "started"})
                writer.send_json({"type": "exit", "code": 0})
                writer.send_json({"type": "end"})
                out_buf.seek(0)
                wait_timeouts: list[float | None] = []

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
                        wait_timeouts.append(timeout)
                        return 0

                with (
                    mock.patch.object(helper, "toolchain", return_value=None),
                    mock.patch.object(machine, "open_helper", return_value=_FakeProc()),
                    mock.patch.object(snapshot, "push"),
                ):
                    outcome = session.run_on(mach, job, timing_cfg, lambda _s: None)

                self.assertEqual((outcome.state, outcome.code), ("finished", 0))
                self.assertEqual(wait_timeouts, [expected_wait])


if __name__ == "__main__":
    unittest.main()
