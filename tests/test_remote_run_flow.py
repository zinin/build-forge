from __future__ import annotations

import io
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
import unittest
from dataclasses import replace
from pathlib import Path
from typing import Callable
from unittest import mock

from remote_run import cli, config, journal, machine, session, snapshot, worktree
from remote_run.helper import FileLock
from remote_run.timing import Timing
from tests.remote_fakes import FAST, Sandbox

BUILD = ("--", "./gradlew", "build")


class FlowTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)
        # Tests that call cli.main() in this process must not see the environment of whoever runs them:
        # inside `herdr-review exclusive`, for example, every run would stay here
        env = mock.patch.dict(os.environ, self.box._base_env(), clear=True)
        env.start()
        self.addCleanup(env.stop)
        self.box.config()
        self.box.write("marker", "ok")
        self.journal = self.box.here / ".local" / "state" / "build-forge" / "remote-run.jsonl"

    def unlist_repository(self) -> None:
        self.box.config(repo={"path": str(self.box.here / "other-repo")})

    # --- 10 prescribed tests from Task 9 brief (verbatim) ---

    def test_first_stays_and_second_leaves(self) -> None:
        self.assertIn("running here", self.box.run(*BUILD).stderr)
        with self.box.busy_here():
            self.assertIn('running on "laptop"', self.box.run(*BUILD).stderr)

    def test_what_never_leaves(self) -> None:
        with self.box.busy_here():
            for args in (
                ("--", "./gradlew", "test", "--tests", "A"),
                ("--here", "--", "./gradlew", "build"),
            ):
                with self.subTest(args=args):
                    self.assertIn("running here", self.box.run(*args).stderr)
            self.unlist_repository()
            self.assertIn("not in the config", self.box.run(*BUILD).stderr)

    def test_free_slot_is_not_enough_when_the_config_says_so(self) -> None:
        for local in ({"keep_first": False}, {"max_load": 0}):
            with self.subTest(local=local):
                self.box.config(local=local)
                self.assertIn('running on "laptop"', self.box.run(*BUILD).stderr)

    def test_every_refusal_is_named_and_the_run_goes_on_here(self) -> None:
        self.box.config(
            repo={"before": ["false"]},
            machines=[
                {"name": "far", "ssh": "unreachable.example"},
                {"name": "hot", "max_load": 0},
                {"name": "odd"},
            ],
        )
        with self.box.busy_here():
            r = self.box.run(*BUILD)
        self.assertEqual((r.returncode, len(self.box.calls())), (0, 1))
        for text in ("far: ", "hot: load", '"odd" did not start: before', "running here"):
            self.assertIn(text, r.stderr)

    def test_on(self) -> None:
        self.assertIn('running on "laptop"', self.box.run("--on", "laptop", *BUILD).stderr)
        self.box.config(machine={"max_load": 0})
        self.assertEqual(
            (
                self.box.run("--on", "laptop", *BUILD).returncode,
                self.box.run("--on", "nobody", *BUILD).returncode,
            ),
            (75, 2),
        )

    def test_nothing_runs_twice_after_a_lost_connection(self) -> None:
        self.box.write("slow", "60")
        with self.box.busy_here():
            p = self.box.start(*BUILD)
            self.box.wait_for(self.box.started)
            self.box.cut()
            p.wait(15)
        self.assertEqual((p.returncode, len(self.box.calls())), (75, 1))

    def test_second_session_in_the_same_worktree_stays(self) -> None:
        self.box.write("slow", "3")
        with self.box.busy_here():
            first = self.box.start(*BUILD)
            self.box.wait_for(self.box.started)
            second = self.box.run(*BUILD)
            first.wait(15)
        self.assertIn("worktree", second.stderr)
        self.assertIn("running here", second.stderr)

    def test_fresh_starts_from_an_empty_folder(self) -> None:
        self.box.run("--on", "laptop", *BUILD)
        (self.box.tree() / "build/cache").touch()
        self.box.run("--on", "laptop", "--fresh", *BUILD)
        self.assertFalse((self.box.tree() / "build/cache").exists())

    def test_explain_runs_nothing(self) -> None:
        with self.box.busy_here():
            r = self.box.run("--explain", *BUILD)
        self.assertEqual((r.returncode, self.box.calls()), (0, []))
        self.assertIn('would run on "laptop"', r.stderr)

    def test_journal_keeps_tasks_but_no_values(self) -> None:
        self.box.run("--on", "laptop", *BUILD, "-Psecret=hunter2")
        text = self.journal.read_text()
        record = json.loads(text)
        self.assertEqual(
            (record["tasks"], record["where"], record["code"], self.journal.stat().st_mode & 0o777),
            (["build"], "laptop", 0, 0o600),
        )
        self.assertNotIn("hunter2", text)
        self.assertIn("build", self.box.run("status").stdout)

    def restrict(self, *machines: dict[str, object]) -> None:
        """Configure machines next to a second repository, /elsewhere, that this worktree does not belong to."""
        self.box.config(machines=machines)
        with self.box.config_path.open("a", encoding="utf-8") as f:
            f.write('\n[[repo]]\npath = "/elsewhere"\ncargo = ["test"]\n')

    def test_a_machine_takes_only_its_repositories(self) -> None:
        # "picky" cannot be reached: naming the repository as the reason proves that it was not even asked
        picky = {"name": "picky", "ssh": "unreachable.example", "repos": ["/elsewhere"]}
        self.restrict(picky, {"name": "laptop", "repos": ["/elsewhere", str(self.box.repo)]})
        with self.box.busy_here():
            r = self.box.run(*BUILD)
        self.assertIn("picky: does not take this repository", r.stderr)
        self.assertIn('running on "laptop"', r.stderr)

        self.restrict(picky)
        with self.box.busy_here():
            r = self.box.run(*BUILD)
            explained = self.box.run("--explain", *BUILD)
        self.assertIn("running here: no machine fit", r.stderr)
        self.assertIn("picky: does not take this repository", explained.stderr)
        self.assertIn("would run here: no machine fit", explained.stderr)

    def test_on_does_not_override_the_repositories_of_a_machine(self) -> None:
        self.restrict({"repos": ["/elsewhere"]})
        for explain in ((), ("--explain",)):
            with self.subTest(explain=explain):
                r = self.box.run("--on", "laptop", *explain, *BUILD)
                self.assertEqual((r.returncode, self.box.calls()), (75, []))
                self.assertIn('"laptop" did not start: it does not take this repository', r.stderr)

    def test_status_names_the_only_repositories(self) -> None:
        self.restrict({"repos": ["/elsewhere"]}, {"name": "any"}, {"name": "far", "ssh": "unreachable.example", "repos": ["/elsewhere"]})
        lines = {line.split(":")[0]: line for line in self.box.run("status").stdout.splitlines()}
        self.assertTrue(lines["laptop"].startswith("laptop: fits"), lines["laptop"])
        self.assertTrue(lines["laptop"].endswith("; takes only /elsewhere"), lines["laptop"])
        self.assertTrue(lines["far"].endswith("; takes only /elsewhere"), lines["far"])
        self.assertNotIn("takes only", lines["any"])

    # --- Additional edge-case and regression tests ---

    def test_journal_rotation_at_one_mib_and_last_spans_backup(self) -> None:
        from remote_run import journal

        with mock.patch.dict(os.environ, {"HOME": str(self.box.here)}):
            # Missing journal returns [] without creating any state directory or files
            self.assertEqual(journal.last(5), [])
            self.assertEqual(journal.last(0), [])
            self.assertFalse(self.journal.parent.exists())

            # Enforce 0o600 even under permissive umask and pre-existing loose permissions
            self.journal.parent.mkdir(parents=True, exist_ok=True)
            self.journal.write_text("", encoding="utf-8")
            self.journal.chmod(0o644)
            old_umask = os.umask(0o000)
            try:
                for idx in range(3):
                    journal.append(
                        {
                            "time": f"2026-12-29T00:00:0{idx}Z",
                            "repo": "r",
                            "tree": "t",
                            "tasks": [f"old-{idx}"],
                            "where": "here",
                            "reason": "local slot",
                            "skipped": [],
                            "slot": False,
                            "transfer_sec": 0.0,
                            "run_sec": 1.0,
                            "code": 0,
                        }
                    )
            finally:
                os.umask(old_umask)

            self.assertEqual(stat.S_IMODE(self.journal.stat().st_mode), 0o600)

            # Pad current journal to >= 1 MiB with valid JSON lines + a corrupt line
            filler = json.dumps({"tasks": ["pad"], "where": "here", "code": 0, "reason": "x" * 2000}) + "\n"
            with open(self.journal, "a", encoding="utf-8") as fh:
                fh.write("not valid json\n")
                fh.write("[1, 2, 3]\n")
                while self.journal.stat().st_size < 1024 * 1024:
                    fh.write(filler)
                fh.write(
                    json.dumps(
                        {
                            "time": "2026-12-29T00:10:00Z",
                            "tasks": ["before-rotate-1"],
                            "where": "laptop",
                            "code": 0,
                        }
                    )
                    + "\n"
                )
                fh.write(
                    json.dumps(
                        {
                            "time": "2026-12-29T00:10:01Z",
                            "tasks": ["before-rotate-2"],
                            "where": "laptop",
                            "code": 1,
                        }
                    )
                    + "\n"
                )

            # Next append rotates the >=1 MiB file to .1 and writes the new entry to fresh 0600 file
            journal.append(
                {
                    "time": "2026-12-29T00:10:02Z",
                    "repo": "r",
                    "tree": "t",
                    "tasks": ["after-rotate-1"],
                    "where": "laptop",
                    "reason": "local slot is busy",
                    "skipped": [],
                    "slot": True,
                    "transfer_sec": 0.5,
                    "run_sec": 2.0,
                    "code": 0,
                }
            )
            journal.append(
                {
                    "time": "2026-12-29T00:10:03Z",
                    "repo": "r",
                    "tree": "t",
                    "tasks": ["after-rotate-2"],
                    "where": "here",
                    "reason": "local slot",
                    "skipped": [],
                    "slot": False,
                    "transfer_sec": 0.0,
                    "run_sec": 1.2,
                    "code": 2,
                }
            )

            backup = self.journal.with_name(self.journal.name + ".1")
            self.assertTrue(backup.exists())
            self.assertEqual(stat.S_IMODE(self.journal.stat().st_mode), 0o600)
            self.assertEqual(stat.S_IMODE(backup.stat().st_mode), 0o600)
            self.assertLess(self.journal.stat().st_size, 1024 * 1024)

            recent = journal.last(4)
            self.assertEqual(
                [item["tasks"] for item in recent],
                [["before-rotate-1"], ["before-rotate-2"], ["after-rotate-1"], ["after-rotate-2"]],
            )

        # `remote-run status` prints only the last 5 runs (spanning rotated backup) and no `exit N`
        status = self.box.run("status")
        self.assertEqual(status.returncode, 0)
        self.assertNotIn("remote-run: exit", status.stderr)
        for token in ("before-rotate-1", "before-rotate-2", "after-rotate-1", "after-rotate-2"):
            self.assertIn(token, status.stdout)
        self.assertNotIn("old-0", status.stdout)

    def test_light_runs_explain_and_status_do_not_write_journal(self) -> None:
        default_lock = self.box.here / ".local" / "state" / "build-forge" / "slot.lock"
        r_explain_free = self.box.run("--explain", *BUILD)
        self.assertEqual((r_explain_free.returncode, self.box.calls()), (0, []))
        self.assertIn("would run here", r_explain_free.stderr)
        self.assertFalse(default_lock.exists(), "--explain must not create slot.lock")

        self.assertEqual(self.box.run("--", "./gradlew", "test", "--tests", "A").returncode, 0)
        self.assertEqual(self.box.run("--here", "--", "./gradlew", "test", "--tests", "A").returncode, 0)
        self.assertEqual(self.box.calls(), [str(self.box.repo), str(self.box.repo)])

        r_explain_on_fit = self.box.run("--on", "laptop", "--explain", *BUILD)
        self.assertEqual((r_explain_on_fit.returncode, self.box.calls()), (0, [str(self.box.repo), str(self.box.repo)]))
        self.assertIn('would run on "laptop"', r_explain_on_fit.stderr)

        self.box.config(machines=[{"name": "hot", "max_load": 0}])
        r_explain_on_unfit = self.box.run("--on", "hot", "--explain", *BUILD)
        self.assertEqual((r_explain_on_unfit.returncode, self.box.calls()), (75, [str(self.box.repo), str(self.box.repo)]))
        self.assertIn("hot: load", r_explain_on_unfit.stderr)

        with self.box.busy_here():
            r_explain_none = self.box.run("--explain", *BUILD)
        self.assertEqual(r_explain_none.returncode, 0)
        self.assertIn("hot: load", r_explain_none.stderr)
        self.assertIn("would run here", r_explain_none.stderr)

        self.assertEqual(self.box.run("status").returncode, 0)
        self.assertFalse(self.journal.exists())

    def test_unsupported_snapshot_falls_back_automatically_and_fails_75_under_on(self) -> None:
        self.box.write(".gitattributes", "*.bin filter=lfs\n")
        self.box.write("data.bin", b"binary")

        r_on = self.box.run("--on", "laptop", *BUILD)
        self.assertEqual((r_on.returncode, self.box.calls()), (75, []))
        self.assertIn("filter", r_on.stderr)
        self.assertEqual(r_on.stderr.splitlines()[-1], "remote-run: exit 75")

        with self.box.busy_here():
            r_auto = self.box.run(*BUILD)
        self.assertEqual((r_auto.returncode, self.box.calls()), (0, [str(self.box.repo)]))
        self.assertIn("filter", r_auto.stderr)
        self.assertIn("running here", r_auto.stderr)

        records = [json.loads(line) for line in self.journal.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(records[-1]["where"], "here")
        self.assertTrue(records[-1]["slot"])

    def test_snapshot_taken_once_across_candidates_and_sending_line_printed(self) -> None:
        self.box.config(
            machines=[
                {"name": "m1", "ssh": "laptop.example"},
                {"name": "m2", "ssh": "laptop.example"},
            ]
        )
        take_calls = 0
        real_take = snapshot.take

        def _counting_take(wt: worktree.Worktree, store: Path) -> snapshot.Snapshot:
            nonlocal take_calls
            take_calls += 1
            return real_take(wt, store)

        run_order: list[str] = []

        def _fake_run_on(
            m: config.Machine,
            job: session.Job,
            timing: object,
            say: object,
        ) -> session.Outcome:
            run_order.append(m.name)
            if m.name == "m1":
                return session.Outcome(state="not started", reason="toolchain mismatch: JDK 17")
            return session.Outcome(state="finished", code=0, transfer_sec=0.4, run_sec=1.5)

        fake_probes = [
            machine.Probe(
                machine=config.Machine(name="m1", ssh="laptop.example", root=str(self.box.there / "cache"), max_load=1000),
                load=0.2,
                cpus=12,
                memory_gib=42.0,
                disk_gib=500.0,
                slots_free=1,
                git="2.45.0",
            ),
            machine.Probe(
                machine=config.Machine(name="m2", ssh="laptop.example", root=str(self.box.there / "cache"), max_load=1000),
                load=0.4,
                cpus=8,
                memory_gib=32.0,
                disk_gib=500.0,
                slots_free=1,
                git="2.45.0",
            ),
        ]

        stderr_buf = io.StringIO()
        orig_cwd = os.getcwd()
        os.chdir(self.box.repo)
        try:
            with (
                mock.patch.dict(
                    os.environ,
                    {
                        "HOME": str(self.box.here),
                        "GIT_CONFIG_NOSYSTEM": "1",
                        "GIT_CONFIG_GLOBAL": "/dev/null",
                    },
                ),
                self.box.busy_here(),
                mock.patch.object(machine, "probe_all", return_value=fake_probes),
                mock.patch.object(snapshot, "take", side_effect=_counting_take),
                mock.patch.object(session, "run_on", side_effect=_fake_run_on),
                mock.patch("sys.stderr", stderr_buf),
            ):
                rc = cli.main(list(BUILD), timing=FAST)
        finally:
            os.chdir(orig_cwd)

        err = stderr_buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertEqual(take_calls, 1)
        self.assertEqual(run_order, ["m1", "m2"])
        self.assertIn('sending the tree to "m1": local slot is busy (load 0.2 of 12, 42 GiB memory free)', err)
        self.assertIn('"m1" did not start: toolchain mismatch: JDK 17', err)
        self.assertIn('sending the tree to "m2": local slot is busy (load 0.4 of 8, 32 GiB memory free)', err)

        record = json.loads(self.journal.read_text(encoding="utf-8").strip())
        self.assertEqual(record["where"], "m2")
        self.assertTrue(record["slot"])
        self.assertEqual(record["tasks"], ["build"])
        self.assertTrue(any("m1" in item for item in record["skipped"]))

    def test_on_works_inside_exclusive_while_automatic_stays_here(self) -> None:
        with self.box.busy_here():
            r_explain = self.box.run("--explain", *BUILD, env={"HERDR_REVIEW_EXCLUSIVE": "1"})
            self.assertEqual((r_explain.returncode, self.box.calls()), (0, []))
            self.assertIn("would run here: inside herdr-review exclusive", r_explain.stderr)

            r_auto = self.box.run(*BUILD, env={"HERDR_REVIEW_EXCLUSIVE": "1"})
            self.assertEqual(r_auto.returncode, 0)
            self.assertIn("running here: inside herdr-review exclusive", r_auto.stderr)

            r_on = self.box.run("--on", "laptop", *BUILD, env={"HERDR_REVIEW_EXCLUSIVE": "1"})
            self.assertEqual(r_on.returncode, 0)
            self.assertIn('running on "laptop"', r_on.stderr)

        self.assertEqual(self.box.calls(), [str(self.box.repo), str(self.box.tree())])

    def test_two_simultaneous_heavy_runs_split_between_here_and_laptop(self) -> None:
        self.box.write("slow", "60")
        first = self.box.start(*BUILD)
        self.addCleanup(lambda: (first.terminate(), first.wait(timeout=5)) if first.poll() is None else None)
        self.box.wait_for(self.box.started)
        self.assertTrue(self.box.slot_taken())

        # Remove slow so the second (offloaded) run completes quickly
        (self.box.repo / "slow").unlink()
        second = self.box.run(*BUILD)
        first.terminate()
        res_first = self.box.finish(first)

        self.assertEqual(second.returncode, 0)
        self.assertIn('running on "laptop"', second.stderr)
        self.assertIn("running here: local slot", res_first.stderr)
        self.assertEqual(self.box.calls(), [str(self.box.repo), str(self.box.tree())])

        records = [json.loads(line) for line in self.journal.read_text(encoding="utf-8").splitlines()]
        by_where = {rec["where"]: rec for rec in records}
        self.assertIn("laptop", by_where)
        self.assertIn("here", by_where)
        self.assertTrue(by_where["laptop"]["slot"])
        self.assertFalse(by_where["here"]["slot"])

    def test_acquire_shared_tree_lock_signal_during_finally_restores_handlers_and_releases_lock(self) -> None:
        lock_path = self.box.here / "trees" / "sig-finally.lock"
        lock = FileLock(str(lock_path))
        self.addCleanup(lock.release)

        orig_handlers = {sig: signal.getsignal(sig) for sig in cli._WAIT_SIGNALS}
        real_signal = signal.signal
        installed_handlers: dict[int, object] = {}
        fired = False

        def _signal_with_race(sig: int, handler: object) -> object:
            nonlocal fired
            prev = real_signal(sig, handler)
            if handler is not orig_handlers.get(sig):
                installed_handlers[sig] = handler
            elif not fired and len(cli._WAIT_SIGNALS) >= 2 and sig == cli._WAIT_SIGNALS[0]:
                # Simulate SIGTERM arriving right after the first handler was restored in finally:
                fired = True
                other_sig = signal.SIGTERM if signal.SIGTERM != sig else cli._WAIT_SIGNALS[1]
                other_handler = installed_handlers.get(other_sig)
                if callable(other_handler):
                    other_handler(other_sig, None)
            return prev

        try:
            with mock.patch("remote_run.cli.signal.signal", side_effect=_signal_with_race):
                with self.assertRaises(cli._WaitCancelled) as ctx:
                    cli._acquire_shared_tree_lock(lock)
        finally:
            for sig, handler in orig_handlers.items():
                real_signal(sig, handler)

        self.assertTrue(fired)
        expected_sig = signal.SIGTERM if signal.SIGTERM != cli._WAIT_SIGNALS[0] else cli._WAIT_SIGNALS[1]
        self.assertEqual(ctx.exception.signum, int(expected_sig))
        # Every signal handler must have been restored despite the signal during finally:
        for sig, handler in orig_handlers.items():
            self.assertEqual(signal.getsignal(sig), handler)
        # Lock must have been released so an exclusive acquirer succeeds immediately:
        probe_lock = FileLock(str(lock_path))
        self.addCleanup(probe_lock.release)
        self.assertTrue(probe_lock.acquire(shared=False, wait=0))
        probe_lock.release()

        # Verify _run_here handles _WaitCancelled cleanly and does not execute here.run
        with (
            mock.patch.dict(os.environ, {"HOME": str(self.box.here)}),
            mock.patch.object(cli, "_acquire_shared_tree_lock", side_effect=cli._WaitCancelled(signal.SIGTERM)),
            mock.patch.object(cli.here, "run") as mock_here_run,
        ):
            wt = worktree.find(self.box.repo)
            cmd = cli.commands.resolve(["./gradlew", "build"], self.box.repo, self.box.repo)
            rc = cli._run_here(cmd, self.box.repo, wt, timing=FAST)
        self.assertEqual(rc, 128 + int(signal.SIGTERM))
        mock_here_run.assert_not_called()

    def test_fallback_records_live_local_slot_state(self) -> None:
        lock_path = self.box.here / ".local" / "state" / "build-forge" / "slot.lock"
        holder = FileLock(str(lock_path))
        self.addCleanup(holder.release)
        unfit_machine = config.Machine(
            name="far", ssh="unreachable.example", root=str(self.box.there / "cache")
        )
        unfit_probe = [machine.Probe(machine=unfit_machine, error="Connection timed out")]

        orig_cwd = os.getcwd()
        os.chdir(self.box.repo)
        try:
            env = {
                "HOME": str(self.box.here),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            }
            # Case A: slot was busy in Step 2, freed during probing -> Step 5 acquires it (slot=False)
            self.box.config(machines=[{"name": "far", "ssh": "unreachable.example"}])
            self.assertTrue(holder.acquire(wait=0))

            def _probe_releases_slot(*_args: object, **_kwargs: object) -> list[machine.Probe]:
                holder.release()
                return unfit_probe

            with (
                mock.patch.dict(os.environ, env),
                mock.patch.object(machine, "probe_all", side_effect=_probe_releases_slot),
                mock.patch.object(cli, "_run_here", return_value=0),
                mock.patch("sys.stderr", io.StringIO()),
            ):
                rc_a = cli.main(list(BUILD), timing=FAST)
            self.assertEqual(rc_a, 0)

            # Case B: keep_first=False, slot free in Step 2, becomes busy during probing -> Step 5 overlaps (slot=True)
            self.box.config(
                local={"keep_first": False},
                machines=[{"name": "far", "ssh": "unreachable.example"}],
            )

            def _probe_takes_slot(*_args: object, **_kwargs: object) -> list[machine.Probe]:
                self.assertTrue(holder.acquire(wait=0))
                return unfit_probe

            try:
                with (
                    mock.patch.dict(os.environ, env),
                    mock.patch.object(machine, "probe_all", side_effect=_probe_takes_slot),
                    mock.patch.object(cli, "_run_here", return_value=0),
                    mock.patch("sys.stderr", io.StringIO()),
                ):
                    rc_b = cli.main(list(BUILD), timing=FAST)
            finally:
                holder.release()
            self.assertEqual(rc_b, 0)
        finally:
            os.chdir(orig_cwd)

        records = [json.loads(line) for line in self.journal.read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(records), 2)
        self.assertEqual((records[0]["where"], records[0]["slot"]), ("here", False))
        self.assertEqual((records[1]["where"], records[1]["slot"]), ("here", True))

    def test_snapshot_failure_distinguishes_unsupported_from_git_error_without_duplicate_line(self) -> None:
        fit_probe = [
            machine.Probe(
                machine=config.Machine(
                    name="laptop",
                    ssh="laptop.example",
                    root=str(self.box.there / "cache"),
                    max_load=1000,
                ),
                load=0.2,
                cpus=12,
                memory_gib=42.0,
                disk_gib=500.0,
                slots_free=1,
                git="2.45.0",
            )
        ]
        orig_cwd = os.getcwd()
        os.chdir(self.box.repo)
        try:
            env = {
                "HOME": str(self.box.here),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            }
            for exc, expected_label, forbidden_label in (
                (snapshot.Unsupported("sparse checkout"), "snapshot unsupported: sparse checkout", "snapshot failed:"),
                (worktree.GitError("fatal: bad object"), "snapshot failed: fatal: bad object", "snapshot unsupported:"),
            ):
                with self.subTest(exc=type(exc).__name__):
                    stderr_buf = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, env),
                        self.box.busy_here(),
                        mock.patch.object(machine, "probe_all", return_value=fit_probe),
                        mock.patch.object(snapshot, "take", side_effect=exc),
                        mock.patch.object(cli, "_run_here", return_value=0),
                        mock.patch("sys.stderr", stderr_buf),
                    ):
                        rc = cli.main(list(BUILD), timing=FAST)
                    err = stderr_buf.getvalue()
                    self.assertEqual(rc, 0)
                    self.assertIn(f"remote-run: running here: {expected_label}", err)
                    self.assertNotIn(forbidden_label, err)
                    self.assertNotIn("cannot snapshot worktree", err)
                    self.assertEqual(err.count(str(exc)), 1)
        finally:
            os.chdir(orig_cwd)

    def test_status_prints_question_mark_for_null_code(self) -> None:
        self.journal.parent.mkdir(parents=True, exist_ok=True)
        self.journal.write_text(
            json.dumps(
                {
                    "time": None,
                    "where": None,
                    "tasks": ["build"],
                    "code": None,
                    "run_sec": None,
                }
            )
            + "\n",
            encoding="utf-8",
        )
        self.journal.chmod(0o600)
        status = self.box.run("status")
        self.assertEqual(status.returncode, 0)
        self.assertIn("build", status.stdout)
        self.assertIn("exit ?", status.stdout)
        self.assertNotIn("exit None", status.stdout)

    def test_keyboard_interrupt_during_probing_exits_130_cleanly(self) -> None:
        orig_cwd = os.getcwd()
        os.chdir(self.box.repo)
        try:
            env = {
                "HOME": str(self.box.here),
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": "/dev/null",
            }
            for argv in (list(BUILD), ["--on", "laptop", *BUILD]):
                with self.subTest(argv=argv):
                    stderr_buf = io.StringIO()
                    with (
                        mock.patch.dict(os.environ, env),
                        self.box.busy_here(),
                        mock.patch.object(machine, "probe_all", side_effect=KeyboardInterrupt),
                        mock.patch("sys.stderr", stderr_buf),
                    ):
                        rc = cli.main(argv, timing=FAST)
                    self.assertEqual(rc, 130)
                    self.assertEqual(stderr_buf.getvalue().splitlines()[-1], "remote-run: exit 130")
        finally:
            os.chdir(orig_cwd)

    def cancel_when(self, reached: Callable[[], object], sig: signal.Signals) -> subprocess.CompletedProcess[str]:
        with self.box.busy_here():
            p = self.box.start(*BUILD, timing=replace(FAST, probe=10))
            self.box.wait_for(reached)
            p.send_signal(sig)
            return self.box.finish(p)

    def test_cancelled_while_probing_prints_the_last_line(self) -> None:
        self.box.config(machine={"ssh": "silent.example"})
        for sig, code in ((signal.SIGTERM, 143), (signal.SIGHUP, 129), (signal.SIGINT, 130)):
            with self.subTest(sig=sig.name):
                r = self.cancel_when(self.box._ssh_pids, sig)
                last = (r.stderr.splitlines() or [""])[-1]
                self.assertEqual((r.returncode, last), (code, f"remote-run: exit {code}"))
                self.assertEqual(self.box._ssh_pids(), [])

    def test_cancelled_snapshot_is_not_left_behind(self) -> None:
        adding = self.box.root / "adding"
        real_git = shutil.which("git") or "/usr/bin/git"
        self.box._write_executable(
            self.box.here / "bin" / "git",
            f'#!/bin/sh\ncase " $* " in *" add -A "*) : > {shlex.quote(str(adding))}; exec sleep 30;; esac\nexec {real_git} "$@"\n',
        )
        r = self.cancel_when(adding.exists, signal.SIGTERM)
        self.assertEqual((r.returncode, self.box.calls()), (143, []))
        self.assertEqual(list(self.box._tmp_dir.glob("remote-run-snap-*")), [])

    def test_unexpected_error_is_not_a_red_build(self) -> None:
        orig_cwd = os.getcwd()
        os.chdir(self.box.repo)
        stderr_buf = io.StringIO()
        try:
            with (
                self.box.path_env(),
                mock.patch.object(session, "run_on", side_effect=RuntimeError("boom")),
                mock.patch("sys.stderr", stderr_buf),
            ):
                rc = cli.main(["--on", "laptop", *BUILD], timing=FAST)
        finally:
            os.chdir(orig_cwd)
        self.assertEqual((rc, stderr_buf.getvalue().splitlines()[-1]), (75, "remote-run: exit 75"))
        self.assertIn("boom", stderr_buf.getvalue())

    def test_acquire_shared_tree_lock_emits_waiting_notice(self) -> None:
        lock_path = self.box.here / "trees" / "wait-notice.lock"
        holder = FileLock(str(lock_path))
        waiter = FileLock(str(lock_path))
        self.addCleanup(holder.release)
        self.addCleanup(waiter.release)
        self.assertTrue(holder.acquire(shared=False, wait=0))

        def _release_soon() -> None:
            time.sleep(0.5)
            holder.release()

        t = threading.Thread(target=_release_soon)
        stderr_buf = io.StringIO()
        t.start()
        try:
            with mock.patch("sys.stderr", stderr_buf):
                cli._acquire_shared_tree_lock(waiter, Timing(notice=0.15))
        finally:
            t.join(timeout=5.0)
        self.assertIn("remote-run: still waiting for worktree lock", stderr_buf.getvalue())

    def test_journal_handles_surrogate_escape_and_non_oserror(self) -> None:
        journal.append(
            {
                "tasks": ["build"],
                "where": "here",
                "reason": "bad \udcff path",
                "code": 0,
            }
        )
        entries = journal.last(1)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0]["reason"], "bad ? path")

        wt = worktree.find(self.box.repo)
        assert wt is not None
        stderr_buf = io.StringIO()
        with (
            mock.patch.object(
                journal,
                "append",
                side_effect=UnicodeEncodeError("utf-8", "\udcff", 0, 1, "surrogates"),
            ),
            mock.patch("sys.stderr", stderr_buf),
        ):
            cli._record_journal(
                wt=wt,
                tasks=["build"],
                where="here",
                reason="ok",
                skipped=[],
                slot=False,
                transfer_sec=0.0,
                run_sec=0.1,
                code=0,
            )
        self.assertIn("remote-run: could not write journal:", stderr_buf.getvalue())

    def test_snapshot_oserror_refuses_cleanly_under_on_and_falls_back_in_auto(self) -> None:
        fit_probe = [
            machine.Probe(
                machine=config.Machine(
                    name="laptop",
                    ssh="laptop.example",
                    root=str(self.box.there / "cache"),
                    max_load=1000,
                ),
                load=0.2,
                cpus=12,
                memory_gib=42.0,
                disk_gib=500.0,
                slots_free=1,
                git="2.45.0",
            )
        ]
        orig_cwd = os.getcwd()
        os.chdir(self.box.repo)
        try:
            for target_obj, attr_name in (
                (tempfile, "TemporaryDirectory"),
                (snapshot, "take"),
            ):
                with self.subTest(source=f"{target_obj.__name__}.{attr_name}"):
                    # --on laptop -> clean 75 refusal, no traceback
                    stderr_on = io.StringIO()
                    with (
                        mock.patch.object(machine, "probe_all", return_value=fit_probe),
                        mock.patch.object(
                            target_obj,
                            attr_name,
                            side_effect=OSError("No space left on device"),
                        ),
                        mock.patch("sys.stderr", stderr_on),
                    ):
                        rc_on = cli.main(["--on", "laptop", *BUILD], timing=FAST)
                    err_on = stderr_on.getvalue()
                    self.assertEqual(rc_on, 75)
                    self.assertIn('"laptop" did not start: No space left on device', err_on)
                    self.assertNotIn("Traceback", err_on)
                    self.assertEqual(err_on.splitlines()[-1], "remote-run: exit 75")

                    # auto-offload -> fallback locally with snapshot failed, no traceback, no leaked tempdir
                    stderr_auto = io.StringIO()
                    with (
                        self.box.busy_here(),
                        mock.patch.object(machine, "probe_all", return_value=fit_probe),
                        mock.patch.object(
                            target_obj,
                            attr_name,
                            side_effect=OSError("No space left on device"),
                        ),
                        mock.patch.object(cli, "_run_here", return_value=0),
                        mock.patch("sys.stderr", stderr_auto),
                    ):
                        rc_auto = cli.main(list(BUILD), timing=FAST)
                    err_auto = stderr_auto.getvalue()
                    self.assertEqual(rc_auto, 0)
                    self.assertIn("remote-run: running here: snapshot failed: No space left on device", err_auto)
                    self.assertNotIn("Traceback", err_auto)
                    self.assertEqual(list(self.box._tmp_dir.glob("remote-run-snap-*")), [])
        finally:
            os.chdir(orig_cwd)

    def test_failing_before_output_goes_to_stderr_not_journal(self) -> None:
        self.box.config(
            repo={
                "before": [
                    "python3",
                    "-c",
                    "import sys; sys.stderr.write('line1\\nSECRET_BEFORE_ERR\\n'); sys.exit(4)",
                ]
            }
        )
        r_on = self.box.run("--on", "laptop", *BUILD)
        self.assertEqual(r_on.returncode, 75)
        self.assertIn("line1; SECRET_BEFORE_ERR", r_on.stderr)
        for line in r_on.stderr.splitlines():
            if "SECRET_BEFORE_ERR" in line:
                self.assertTrue(line.startswith("remote-run: "), line)

        text = self.journal.read_text(encoding="utf-8")
        self.assertNotIn("SECRET_BEFORE_ERR", text)
        record = json.loads(text.splitlines()[-1])
        self.assertEqual(record["reason"], "before command exited with status 4")
        self.assertEqual(
            record["skipped"],
            ['"laptop" did not start: before command exited with status 4'],
        )

        # Also check auto-offload fallback keeps before stderr out of journal skipped
        with self.box.busy_here():
            r_auto = self.box.run(*BUILD)
        self.assertEqual(r_auto.returncode, 0)
        self.assertIn("SECRET_BEFORE_ERR", r_auto.stderr)
        full_journal = self.journal.read_text(encoding="utf-8")
        self.assertNotIn("SECRET_BEFORE_ERR", full_journal)
        auto_rec = json.loads(full_journal.splitlines()[-1])
        self.assertIn(
            '"laptop" did not start: before command exited with status 4',
            auto_rec["skipped"],
        )

    def test_cargo_offload_ignores_local_only_java_home(self) -> None:
        vals_cargo, _ = session.forwarded(
            {"JAVA_HOME": "/local/only", "RUSTFLAGS": "-g"}, [], tool="cargo"
        )
        self.assertNotIn("JAVA_HOME", vals_cargo)
        self.assertEqual(vals_cargo["RUSTFLAGS"], "-g")

        vals_explicit, _ = session.forwarded(
            {"JAVA_HOME": "/local/only"}, ["JAVA_HOME"], tool="cargo"
        )
        self.assertEqual(vals_explicit["JAVA_HOME"], "/local/only")

        vals_gradle, _ = session.forwarded({"JAVA_HOME": "/local/only"}, [], tool="gradle")
        self.assertEqual(vals_gradle["JAVA_HOME"], "/local/only")

        local_only_jdk = self.box.here / "local-only-jdk"
        (local_only_jdk / "bin").mkdir(parents=True, exist_ok=True)
        (local_only_jdk / "bin" / "java").write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
        (local_only_jdk / "bin" / "java").chmod(0o755)
        self.assertFalse((self.box.there / "local-only-jdk").exists())

        r_on = self.box.run("--on", "laptop", "--", "cargo", "test", env={"JAVA_HOME": str(local_only_jdk)})
        self.assertEqual(r_on.returncode, 0, r_on.stderr)
        self.assertIn('running on "laptop"', r_on.stderr)
        self.assertNotIn("JAVA_HOME", r_on.stderr)

        with self.box.busy_here():
            r_auto = self.box.run("--", "cargo", "test", env={"JAVA_HOME": str(local_only_jdk)})
        self.assertEqual(r_auto.returncode, 0, r_auto.stderr)
        self.assertIn('running on "laptop"', r_auto.stderr)
        self.assertNotIn("JAVA_HOME", r_auto.stderr)
        self.assertEqual(self.box.calls(), [str(self.box.tree()), str(self.box.tree())])

    def test_launch_handshake_controls_fallback_on_drop_and_refusal(self) -> None:
        from remote_run import helper as helper_mod

        self.box.config(
            machines=[
                {"name": "m1", "ssh": "laptop.example"},
                {"name": "m2", "ssh": "laptop.example"},
            ]
        )
        m1 = config.Machine(name="m1", ssh="laptop.example", root=str(self.box.there / "cache"), max_load=1000)
        m2 = config.Machine(name="m2", ssh="laptop.example", root=str(self.box.there / "cache"), max_load=1000)
        fit_probes = [
            machine.Probe(machine=m, load=0.2, cpus=8, memory_gib=32.0, disk_gib=500.0, slots_free=1, git="2.45.0")
            for m in (m1, m2)
        ]

        def _fake_proc(messages: list[dict[str, object]]) -> object:
            out_buf = io.BytesIO()
            w = helper_mod.Channel(io.BytesIO(), out_buf)
            for item in messages:
                w.send_json(item)
            out_buf.seek(0)

            class _Proc:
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

            return _Proc()

        ready = {"type": "ready", "tree_dir": "/remote/tree", "bares": {"": "/r/root.git"}}
        orig_cwd = os.getcwd()
        os.chdir(self.box.repo)
        try:
            # 1. Drop after prepared -> launch on m1 exits 75 and does NOT try m2 or fall back locally
            tried: list[str] = []

            def _open_drop_after_launch(m: config.Machine, _mode: str, **_kw: object) -> object:
                tried.append(m.name)
                return _fake_proc([ready, {"type": "prepared"}])

            stderr_1 = io.StringIO()
            with (
                self.box.busy_here(),
                mock.patch.object(machine, "probe_all", return_value=fit_probes),
                mock.patch.object(machine, "open_helper", side_effect=_open_drop_after_launch),
                mock.patch.object(snapshot, "push"),
                mock.patch.object(cli, "_run_here", return_value=0) as mock_local,
                mock.patch("sys.stderr", stderr_1),
            ):
                rc1 = cli.main(list(BUILD), timing=FAST)
            self.assertEqual(rc1, 75)
            self.assertEqual(tried, ["m1"])
            mock_local.assert_not_called()

            # 2. Explicit refused after launch (Popen OSError) tries m2 and falls back locally
            tried.clear()

            def _open_refused_after_launch(m: config.Machine, _mode: str, **_kw: object) -> object:
                tried.append(m.name)
                return _fake_proc(
                    [ready, {"type": "prepared"}, {"type": "refused", "reason": "gradlew: No such file"}]
                )

            stderr_2 = io.StringIO()
            with (
                self.box.busy_here(),
                mock.patch.object(machine, "probe_all", return_value=fit_probes),
                mock.patch.object(machine, "open_helper", side_effect=_open_refused_after_launch),
                mock.patch.object(snapshot, "push"),
                mock.patch.object(cli, "_run_here", return_value=0) as mock_local,
                mock.patch("sys.stderr", stderr_2),
            ):
                rc2 = cli.main(list(BUILD), timing=FAST)
            self.assertEqual(rc2, 0)
            self.assertEqual(tried, ["m1", "m2"])
            mock_local.assert_called_once()

            # 3. Drop before prepared (during lay_out/before) tries m2 and falls back locally
            tried.clear()

            def _open_drop_before_prepared(m: config.Machine, _mode: str, **_kw: object) -> object:
                tried.append(m.name)
                return _fake_proc([ready])

            stderr_3 = io.StringIO()
            with (
                self.box.busy_here(),
                mock.patch.object(machine, "probe_all", return_value=fit_probes),
                mock.patch.object(machine, "open_helper", side_effect=_open_drop_before_prepared),
                mock.patch.object(snapshot, "push"),
                mock.patch.object(cli, "_run_here", return_value=0) as mock_local,
                mock.patch("sys.stderr", stderr_3),
            ):
                rc3 = cli.main(list(BUILD), timing=FAST)
            self.assertEqual(rc3, 0)
            self.assertEqual(tried, ["m1", "m2"])
            mock_local.assert_called_once()
        finally:
            os.chdir(orig_cwd)


if __name__ == "__main__":
    unittest.main()
