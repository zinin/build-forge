from __future__ import annotations

import ast
import io
import json
import os
import subprocess
import sys
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from unittest import mock

from remote_run.config import Machine
from remote_run.machine import SSH, Probe, open_helper, probe_all, unfit_reason
from remote_run.helper import Channel, FileLock, discharging, probe
from tests.remote_fakes import REPO_ROOT, Sandbox

FIT_MACHINE = Machine(
    name="laptop",
    ssh="laptop.example",
    root="~/.cache/build-forge/remote",
    slots=1,
    max_load=0.5,
    min_free_memory_gib=16,
    min_free_disk_gib=100,
)

FIT = Probe(
    machine=FIT_MACHINE,
    error=None,
    load=0.2,
    cpus=12,
    memory_gib=42.0,
    disk_gib=800.0,
    reclaimable_gib=0.0,
    discharging=False,
    slots_free=1,
    tree_busy=False,
    java_ok=True,
    service_ok=True,
    git="2.45.0",
)


class _OneByteReader(io.RawIOBase):
    def __init__(self, data: bytes) -> None:
        self._data = data
        self._pos = 0

    def readable(self) -> bool:
        return True

    def read(self, size: int = -1) -> bytes:
        if self._pos >= len(self._data):
            return b""
        if size == 0:
            return b""
        end = self._pos + 1 if size is None or size < 0 else min(self._pos + 1, self._pos + size)
        chunk = self._data[self._pos : end]
        self._pos = end
        return chunk


class MachineTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)
        self.sysfs = str(self.box.here / "power_supply")
        self.enterContext(self.box.path_env())

    def supply(self, name: str, **attrs: str) -> Path:
        entry = Path(self.sysfs) / name
        entry.mkdir(parents=True, exist_ok=True)
        for key, value in attrs.items():
            (entry / key).write_text(f"{value}\n", encoding="utf-8")
        return entry

    # --- 5 required tests from the brief ---

    def test_every_condition_has_its_reason(self) -> None:
        self.assertIsNone(unfit_reason(FIT))
        for change, word in (
            ({"load": 6.0}, "load"),
            ({"memory_gib": 15.9}, "memory"),
            ({"disk_gib": 60, "reclaimable_gib": 30}, "disk"),
            ({"discharging": True}, "battery"),
            ({"slots_free": 0}, "slot"),
            ({"tree_busy": True}, "worktree"),
            ({"java_ok": False}, "JAVA_HOME"),
            ({"service_ok": False}, "systemd"),
            ({"git": "2.39.5"}, "2.41"),
            ({"error": "no answer in 5 s"}, "no answer"),
        ):
            with self.subTest(change=change):
                reason = unfit_reason(replace(FIT, **change))
                self.assertIsNotNone(reason)
                assert reason is not None
                self.assertIn(word, reason)
        self.assertIsNone(unfit_reason(replace(FIT, disk_gib=60, reclaimable_gib=50)))

        # Additional git boundary checks
        self.assertIn("2.41", unfit_reason(replace(FIT, git="")) or "")
        self.assertIn("2.41", unfit_reason(replace(FIT, git="2.40.9")) or "")
        self.assertIsNone(unfit_reason(replace(FIT, git="2.41.0")))
        self.assertIsNone(unfit_reason(replace(FIT, git="3.0.0")))

    def test_mouse_battery_is_not_the_laptop_battery(self) -> None:
        self.assertFalse(discharging(self.sysfs))
        self.supply("mouse", type="Battery", scope="Device", status="Discharging")
        self.assertFalse(discharging(self.sysfs))
        self.supply("AC", type="Mains", status="Discharging")
        self.assertFalse(discharging(self.sysfs))
        self.supply("BAT1", type="Battery", scope="System", status="Charging")
        self.assertFalse(discharging(self.sysfs))
        self.supply("BAT0", type="Battery", status="Discharging")
        self.assertTrue(discharging(self.sysfs))

        # BUILD_FORGE_POWER_SUPPLY overrides the default sysfs path; explicit arg wins
        empty_sysfs = self.box.here / "empty_power_supply"
        empty_sysfs.mkdir()
        with mock.patch.dict(os.environ, {"BUILD_FORGE_POWER_SUPPLY": self.sysfs}):
            self.assertTrue(discharging())
            self.assertFalse(discharging(str(empty_sysfs)))
        with mock.patch.dict(os.environ, {"BUILD_FORGE_POWER_SUPPLY": str(empty_sysfs)}):
            self.assertFalse(discharging())

        # Fake ssh isolates remote probe() to self.box.there/power_supply
        laptop = Machine(name="laptop", ssh="laptop.example", root="~/cache")
        (p_ac,) = probe_all([laptop], timeout=5.0)
        self.assertIsNone(p_ac.error)
        self.assertFalse(p_ac.discharging)

        remote_bat = self.box.there / "power_supply" / "BAT0"
        remote_bat.mkdir(parents=True, exist_ok=True)
        (remote_bat / "type").write_text("Battery\n", encoding="utf-8")
        (remote_bat / "status").write_text("Discharging\n", encoding="utf-8")
        (p_bat,) = probe_all([laptop], timeout=5.0)
        self.assertIsNone(p_bat.error)
        self.assertTrue(p_bat.discharging)

    def test_silent_machines_cost_one_timeout_together(self) -> None:
        silent = Machine(name="silent", ssh="silent.example", root=str(self.box.there / "cache"))
        unreachable = Machine(
            name="unreachable", ssh="unreachable.example", root=str(self.box.there / "cache")
        )
        laptop = Machine(name="laptop", ssh="laptop.example", root=str(self.box.there / "cache"))

        started = time.monotonic()
        r_silent, r_unreachable, r_laptop = probe_all([silent, unreachable, laptop], timeout=1.5)
        self.assertLess(time.monotonic() - started, 3)
        self.assertIsNotNone(r_silent.error)
        self.assertIsNotNone(r_unreachable.error)
        assert r_silent.error is not None and r_unreachable.error is not None
        self.assertIn("no answer", r_silent.error)
        self.assertIn("Connection timed out", r_unreachable.error)
        self.assertEqual((r_laptop.error, r_laptop.cpus), (None, os.cpu_count()))
        self.assertTrue(r_laptop.service_ok)
        self.assertEqual(r_laptop.slots_free, 1)
        self.assertTrue(bool(r_laptop.git))

    def test_helper_keeps_python_39_syntax(self) -> None:
        source = (REPO_ROOT / "remote_run/helper.py").read_text(encoding="utf-8")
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

    def test_status_shows_every_machine(self) -> None:
        self.box.config(machines=[{"name": "laptop"}, {"name": "far", "ssh": "unreachable.example"}])
        r = self.box.run("status")
        self.assertEqual(r.returncode, 0)
        self.assertRegex(r.stdout, r"laptop: fits.*\nfar: .*Connection timed out")
        self.assertIn("local:", r.stdout)
        self.assertNotIn("remote-run: exit", r.stderr)
        self.assertNotIn("remote-run: exit", r.stdout)

    # --- Additional edge-case tests ---

    def test_two_silent_machines_share_one_deadline(self) -> None:
        s1 = Machine(name="s1", ssh="silent.example", root=str(self.box.there / "cache"))
        s2 = Machine(name="s2", ssh="silent.example", root=str(self.box.there / "cache"))
        laptop = Machine(name="laptop", ssh="laptop.example", root=str(self.box.there / "cache"))

        started = time.monotonic()
        r1, r2, r3 = probe_all([s1, s2, laptop], timeout=1.0)
        elapsed = time.monotonic() - started
        self.assertLess(elapsed, 2.2)
        self.assertIn("no answer", r1.error or "")
        self.assertIn("no answer", r2.error or "")
        self.assertIsNone(r3.error)

    def test_channel_framing_short_reads_eof_and_thread_safety(self) -> None:
        buf = io.BytesIO()
        writer = Channel(io.BytesIO(), buf)
        writer.send(b"H")
        writer.send_json({"ok": True, "n": 42})
        writer.send(b"O", b"hello\x00world")
        with self.assertRaises(ValueError):
            writer.send(b"LONG", b"x")

        raw = buf.getvalue()
        reader = Channel(_OneByteReader(raw), io.BytesIO())
        self.assertEqual(reader.receive(), (b"H", b""))
        kind, payload = reader.receive() or (b"", b"")
        self.assertEqual(kind, b"J")
        self.assertEqual(json.loads(payload.decode("utf-8")), {"ok": True, "n": 42})
        self.assertEqual(reader.receive(), (b"O", b"hello\x00world"))
        self.assertIsNone(reader.receive())

        # Truncated header, truncated payload, and corrupt huge-length header all return None safely
        self.assertIsNone(Channel(_OneByteReader(raw[:3]), io.BytesIO()).receive())
        trunc = Channel(_OneByteReader(raw[:-2]), io.BytesIO())
        self.assertEqual(trunc.receive(), (b"H", b""))
        self.assertIsNotNone(trunc.receive())
        self.assertIsNone(trunc.receive())
        self.assertIsNone(Channel(io.BytesIO(b"hello\n"), io.BytesIO()).receive())
        self.assertEqual(probe_all([], timeout=1.0), [])

        # Concurrent writers over a real pipe do not interleave frames
        r_fd, w_fd = os.pipe()
        with os.fdopen(r_fd, "rb") as r_fh, os.fdopen(w_fd, "wb") as w_fh:
            ch = Channel(r_fh, w_fh)
            expected: set[tuple[int, int]] = set()
            threads: list[threading.Thread] = []
            for tid in range(6):
                for seq in range(40):
                    expected.add((tid, seq))

                def _emit(worker: int = tid) -> None:
                    for seq in range(40):
                        ch.send_json({"worker": worker, "seq": seq, "pad": "x" * 200})

                t = threading.Thread(target=_emit)
                threads.append(t)

            received: list[tuple[int, int]] = []

            def _consume() -> None:
                while len(received) < 240:
                    frame = ch.receive()
                    if frame is None:
                        break
                    k, data = frame
                    self.assertEqual(k, b"J")
                    msg = json.loads(data.decode("utf-8"))
                    received.append((msg["worker"], msg["seq"]))

            consumer = threading.Thread(target=_consume)
            consumer.start()
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            consumer.join(timeout=5)
            self.assertEqual(set(received), expected)
            self.assertEqual(len(received), 240)

    def test_probe_locks_reclaimable_and_does_not_create_files(self) -> None:
        remote_root = self.box.there / "fresh-root"
        self.assertFalse(remote_root.exists())

        remote_env = {
            "HOME": str(self.box.there),
            "PATH": f"{self.box.there / 'bin'}:{os.environ['PATH']}",
            "BUILD_FORGE_POWER_SUPPLY": str(self.box.there / "power_supply"),
        }

        res = probe(
            {
                "root": str(remote_root),
                "slots": 2,
                "repo": "myrepo",
                "tree": "mytree",
                "java_home": None,
                "env": remote_env,
            }
        )
        self.assertFalse(remote_root.exists())
        self.assertEqual(res["slots_free"], 2)
        self.assertFalse(res["tree_busy"])
        self.assertEqual(res["reclaimable_gib"], 0.0)
        self.assertGreater(res["disk_gib"], 0.0)
        self.assertGreater(res["memory_gib"], 0.0)
        self.assertTrue(res["service_ok"])
        self.assertFalse(res["discharging"])

        locks_dir = remote_root / "locks"
        slot0 = FileLock(str(locks_dir / "slot-0.lock"))
        slot1 = FileLock(str(locks_dir / "slot-1.lock"))
        own_tree_lock = FileLock(str(locks_dir / "tree-myrepo-mytree.lock"))
        busy_other_lock = FileLock(str(locks_dir / "tree-otherrepo-busy.lock"))
        for lock in (slot0, slot1, own_tree_lock, busy_other_lock):
            self.addCleanup(lock.release)

        gib = 1024**3
        for rel, payload in (
            ("myrepo/trees/mytree.json", json.dumps({"bytes": 10 * gib, "used": 1, "path": "/a"})),
            ("myrepo/trees/old.json", json.dumps({"bytes": 2 * gib, "used": 1, "path": "/b"})),
            ("otherrepo/trees/free.json", json.dumps({"bytes": 3 * gib, "used": 1, "path": "/c"})),
            ("otherrepo/trees/busy.json", json.dumps({"bytes": 4 * gib, "used": 1, "path": "/d"})),
            ("otherrepo/trees/corrupt.json", "{not-json"),
            ("otherrepo/trees/negative.json", json.dumps({"bytes": -5 * gib})),
            ("otherrepo/trees/bool.json", json.dumps({"bytes": True})),
        ):
            dest = remote_root / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_text(payload, encoding="utf-8")

        self.assertTrue(slot0.acquire(wait=0))
        self.assertTrue(own_tree_lock.acquire(wait=0))
        self.assertTrue(busy_other_lock.acquire(wait=0))

        res2 = probe(
            {
                "root": str(remote_root),
                "slots": 2,
                "repo": "myrepo",
                "tree": "mytree",
                "java_home": None,
                "env": remote_env,
            }
        )
        self.assertEqual(res2["slots_free"], 1)
        self.assertTrue(res2["tree_busy"])
        self.assertAlmostEqual(res2["reclaimable_gib"], 5.0, places=5)

        self.assertTrue(slot1.acquire(wait=0))
        res3 = probe(
            {
                "root": str(remote_root),
                "slots": 2,
                "repo": "myrepo",
                "tree": "other",
                "java_home": None,
                "env": remote_env,
            }
        )
        self.assertEqual(res3["slots_free"], 0)
        self.assertFalse(res3["tree_busy"])

    def test_probe_java_home_precedence_and_systemd_states(self) -> None:
        jdk_ok = self.box.there / "jdk-ok"
        jdk_ok_java = jdk_ok / "bin" / "java"
        jdk_ok_java.parent.mkdir(parents=True, exist_ok=True)
        jdk_ok_java.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        jdk_ok_java.chmod(0o755)

        jdk_noexec = self.box.there / "jdk-noexec"
        jdk_noexec_java = jdk_noexec / "bin" / "java"
        jdk_noexec_java.parent.mkdir(parents=True, exist_ok=True)
        jdk_noexec_java.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        jdk_noexec_java.chmod(0o644)

        jdk_missing = self.box.there / "jdk-missing"

        # Probe over fake ssh with ~/ paths so remote HOME expansion is tested too
        for machine_env, req_java_home, expected in (
            ({}, None, True),
            ({}, str(jdk_missing), False),
            ({}, str(jdk_noexec), False),
            ({}, str(jdk_ok), True),
            ({"JAVA_HOME": "~/jdk-ok"}, str(jdk_missing), True),
            ({"JAVA_HOME": "~/jdk-missing"}, str(jdk_ok), False),
            ({"JAVA_HOME": ""}, str(jdk_missing), True),
        ):
            with self.subTest(machine_env=machine_env, req_java_home=req_java_home):
                m = Machine(
                    name="laptop",
                    ssh="laptop.example",
                    root="~/cache",
                    env=machine_env,
                )
                (p,) = probe_all([m], java_home=req_java_home, timeout=5.0)
                self.assertIsNone(p.error)
                self.assertIs(p.java_ok, expected)

        # systemctl --user is-system-running: "degraded" is acceptable, "offline" is not
        state_file = self.box.there / "systemd-state"
        m = Machine(name="laptop", ssh="laptop.example", root="~/cache")
        state_file.write_text("degraded\n", encoding="utf-8")
        (p_deg,) = probe_all([m], timeout=5.0)
        self.assertIsNone(p_deg.error)
        self.assertTrue(p_deg.service_ok)

        state_file.write_text("offline\n", encoding="utf-8")
        (p_off,) = probe_all([m], timeout=5.0)
        self.assertIsNone(p_off.error)
        self.assertFalse(p_off.service_ok)

    def test_user_manager_that_is_still_starting_is_accepted(self) -> None:
        # Nobody is logged in there: the SSH login itself starts the manager and meets it in this state
        (self.box.there / "systemd-state").write_text("starting\n", encoding="utf-8")
        (p,) = probe_all([Machine(name="laptop", ssh="laptop.example", root="~/cache")], timeout=5.0)
        self.assertIsNone(p.error)
        self.assertTrue(p.service_ok)

    def test_ssh_flags_open_helper_with_service_and_fake_tools(self) -> None:
        self.assertEqual(
            SSH,
            (
                "ssh",
                "-T",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=5",
                "-o",
                "ControlMaster=no",
                "-o",
                "ControlPath=none",
                "-o",
                "ClearAllForwardings=yes",
                "-o",
                "ForwardAgent=no",
                "-o",
                "RemoteCommand=none",
                "-o",
                "ServerAliveInterval=15",
                "-o",
                "ServerAliveCountMax=4",
                "-o",
                "Compression=yes",
            ),
        )

        laptop = Machine(name="laptop", ssh="laptop.example", root="~/cache")
        proc = open_helper(
            laptop,
            "probe",
            service=(
                "systemd-run",
                "--user",
                "--pipe",
                "--wait",
                "--collect",
                "--quiet",
                "--unit=probe-svc-test",
                "-p",
                "Nice=10",
            ),
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            ch = Channel(proc.stdout, proc.stdin)
            ch.send_json({"root": "~/cache", "slots": 1, "repo": "", "tree": "", "java_home": None, "env": {}})
            frame = ch.receive()
            self.assertIsNotNone(frame)
            assert frame is not None
            kind, payload = frame
            self.assertEqual(kind, b"J")
            data = json.loads(payload.decode("utf-8"))
            self.assertEqual(data["cpus"], os.cpu_count())
            self.assertEqual(proc.wait(timeout=5), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=2)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        self.assertIn("--unit=probe-svc-test", self.box.service_args())
        self.assertIn("Nice=10", self.box.service_args())
        self.assertFalse((self.box.there / "units" / "probe-svc-test").exists())

        # Fake systemd-run kills detached descendants via subreaper and tracks unit with systemctl
        remote_env = {
            "HOME": str(self.box.there),
            "PATH": f"{self.box.there / 'bin'}:{os.environ['PATH']}",
        }
        spawn_code = (
            "import subprocess, sys\n"
            f"subprocess.Popen([sys.executable, {str(self.box._sleeper_path)!r}, '60'], "
            "stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, "
            "start_new_session=True, close_fds=True)\n"
            "r = subprocess.run(['systemctl', '--user', 'is-active', 'orphan-unit'], "
            "capture_output=True, text=True)\n"
            "print(r.returncode, r.stdout.strip())\n"
        )
        run_svc = subprocess.run(
            [
                str(self.box.there / "bin" / "systemd-run"),
                "--user",
                "--pipe",
                "--wait",
                "--collect",
                "--unit=orphan-unit",
                sys.executable,
                "-c",
                spawn_code,
            ],
            env=remote_env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(run_svc.returncode, 0, run_svc.stderr)
        self.assertEqual(run_svc.stdout.strip(), "0 active")
        self.assertEqual(self.box.sleepers(), [])
        after = subprocess.run(
            [str(self.box.there / "bin" / "systemctl"), "--user", "is-active", "orphan-unit"],
            env=remote_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(after.returncode, 3)

        # Fake cargo and java stubs report configurable versions
        cargo_ver = subprocess.run(
            [str(self.box.there / "bin" / "cargo"), "--version"],
            env=remote_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(cargo_ver.returncode, 0)
        self.assertIn("cargo 1.93.1", cargo_ver.stdout)

        java_ver = subprocess.run(
            [str(self.box.there / "bin" / "java"), "-version"],
            env=remote_env,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(java_ver.returncode, 0)
        self.assertIn('openjdk version "25.0.1"', java_ver.stderr)

    def test_status_edge_cases(self) -> None:
        # Missing config
        r_missing = self.box.run("status")
        self.assertEqual(r_missing.returncode, 0)
        self.assertIn("local:", r_missing.stdout)
        self.assertIn("no config", r_missing.stdout)
        self.assertNotIn("remote-run: exit", r_missing.stderr)

        # Broken config
        self.box.config_path.parent.mkdir(parents=True, exist_ok=True)
        self.box.config_path.write_text("[local", encoding="utf-8")
        r_bad = self.box.run("status")
        self.assertEqual(r_bad.returncode, 0)
        self.assertIn("config error:", r_bad.stdout + r_bad.stderr)
        self.assertNotIn("remote-run: exit", r_bad.stderr)

        # Valid config with zero machines and local slot check (must not create lock file)
        self.box.config(machines=[])
        default_lock = self.box.here / ".local" / "state" / "build-forge" / "slot.lock"
        self.assertFalse(default_lock.exists())
        r_empty = self.box.run("status")
        self.assertEqual(r_empty.returncode, 0)
        self.assertIn("slot free", r_empty.stdout)
        self.assertFalse(default_lock.exists())

        # Local slot busy + unfit machine reason shown
        self.box.config(machines=[{"name": "hot", "max_load": 0}])
        with self.box.busy_here():
            r_busy = self.box.run("status")
        self.assertEqual(r_busy.returncode, 0)
        self.assertIn("slot busy", r_busy.stdout)
        self.assertRegex(r_busy.stdout, r"hot: .*load")

    def test_probe_all_serializes_timeout_termination(self) -> None:
        r_out, w_out = os.pipe()
        r_in, w_in = os.pipe()
        r_err, w_err = os.pipe()
        overlaps: list[str] = []
        active_lock = threading.Lock()
        active_calls = 0

        class _GuardedProc:
            def __init__(self) -> None:
                self.stdin = os.fdopen(w_in, "wb")
                self.stdout = os.fdopen(r_out, "rb")
                self.stderr = os.fdopen(r_err, "rb")
                self._w_out = w_out
                self._r_in = r_in
                self._w_err = w_err
                self._dead = False
                self.returncode: int | None = None

            def _enter(self, name: str) -> None:
                nonlocal active_calls
                with active_lock:
                    if active_calls > 0:
                        overlaps.append(name)
                    active_calls += 1

            def _leave(self) -> None:
                nonlocal active_calls
                with active_lock:
                    active_calls -= 1

            def poll(self) -> int | None:
                self._enter("poll")
                try:
                    time.sleep(0.02)
                    return self.returncode
                finally:
                    self._leave()

            def terminate(self) -> None:
                self._enter("terminate")
                try:
                    if not self._dead:
                        self._dead = True
                        for fd in (self._w_out, self._r_in, self._w_err):
                            try:
                                os.close(fd)
                            except OSError:
                                pass
                    time.sleep(0.08)
                    self.returncode = -15
                finally:
                    self._leave()

            def kill(self) -> None:
                self.terminate()

            def wait(self, timeout: float | None = None) -> int:
                self._enter("wait")
                try:
                    time.sleep(0.05)
                    if self.returncode is None:
                        raise subprocess.TimeoutExpired(["ssh"], timeout or 0.0)
                    return self.returncode
                finally:
                    self._leave()

        fake_proc = _GuardedProc()
        silent = Machine(name="silent", ssh="silent.example", root="~/cache")
        with mock.patch("remote_run.machine.open_helper", return_value=fake_proc):
            (result,) = probe_all([silent], timeout=0.15)
        self.assertIn("no answer", result.error or "")
        self.assertEqual(overlaps, [])

    def test_probe_all_terminates_ssh_on_keyboard_interrupt(self) -> None:
        silent = Machine(name="silent", ssh="silent.example", root=str(self.box.there / "cache"))
        spawned: list[subprocess.Popen[bytes]] = []
        spawned_event = threading.Event()
        real_open_helper = open_helper

        def _tracking_open_helper(*args: object, **kwargs: object) -> subprocess.Popen[bytes]:
            orig_on_spawn = kwargs.get("on_spawn")

            def _wrapped_on_spawn(proc: subprocess.Popen[bytes]) -> None:
                if callable(orig_on_spawn):
                    orig_on_spawn(proc)
                spawned.append(proc)
                spawned_event.set()

            kwargs["on_spawn"] = _wrapped_on_spawn
            return real_open_helper(*args, **kwargs)

        real_join = threading.Thread.join
        interrupted = False

        def _interrupt_join(self_thread: threading.Thread, timeout: float | None = None) -> None:
            nonlocal interrupted
            if not interrupted and threading.current_thread() is threading.main_thread():
                spawned_event.wait(timeout=5.0)
                interrupted = True
                raise KeyboardInterrupt()
            real_join(self_thread, timeout=timeout)

        try:
            with (
                mock.patch("remote_run.machine.open_helper", side_effect=_tracking_open_helper),
                mock.patch.object(threading.Thread, "join", _interrupt_join),
            ):
                with self.assertRaises(KeyboardInterrupt):
                    probe_all([silent], timeout=10.0)

            self.assertEqual(len(spawned), 1)
            self.assertIsNotNone(
                spawned[0].poll(),
                "spawned ssh process must be terminated when KeyboardInterrupt interrupts probe_all()",
            )
        finally:
            for proc in spawned:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)


if __name__ == "__main__":
    unittest.main()
