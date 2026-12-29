from __future__ import annotations

import dataclasses
import os
import shutil
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from remote_run import config
from remote_run.config import ConfigError, Local, Machine, default_config_path, load, state_dir
from remote_run.worktree import find
from tests.remote_fakes import REPO_ROOT, Sandbox


class ConfigTests(unittest.TestCase):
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
        self.box.config()

    def test_example_is_valid(self) -> None:
        c = load(REPO_ROOT / "skills/build/references/remote.example.toml")
        assert c is not None
        m = c.machines[0]
        self.assertEqual((c.local.keep_first, c.local.max_load), (True, 0.75))
        self.assertEqual(
            (m.name, m.slots, m.max_load, m.min_free_memory_gib, m.min_free_disk_gib, m.max_minutes),
            ("laptop", 1, 0.5, 16, 100, 60),
        )
        self.assertEqual(m.root, "~/.cache/build-forge/remote")
        self.assertEqual(c.local.lock, self.box.here / ".local/state/herdr-review/runs/exclusive.lock")

    def load_text(self, text: str) -> config.Config:
        path = self.box.here / "machine-repos.toml"
        path.write_text(text, encoding="utf-8")
        c = load(path)
        assert c is not None
        return c

    def test_machine_repositories(self) -> None:
        machine = '[[machine]]\nname = "a"\nssh = "h"\nroot = "~/r"\n'
        repos = '[[repo]]\npath = "/x"\n[[repo]]\npath = "~/y"\n'
        c = self.load_text(machine + 'repos = ["~/y"]\n' + repos)
        x, y = c.repos
        self.assertEqual((c.machines[0].takes(x), c.machines[0].takes(y)), (False, True))
        anything = self.load_text(machine + repos).machines[0]
        self.assertEqual((anything.takes(x), anything.takes(y)), (True, True))

        for value, reason in (
            ('["/z"]', "/z"),
            ("[]", "at least one"),
            ('"/x"', "list of strings"),
            ('["x"]', "absolute path"),
        ):
            with self.subTest(value=value):
                with self.assertRaises(ConfigError) as caught:
                    self.load_text(machine + f"repos = {value}\n" + repos)
                self.assertIn("machine[0].repos", str(caught.exception))
                self.assertIn(reason, str(caught.exception))

    def test_error_names_the_place(self) -> None:
        cases = (
            ("[local]\nmax_lod = 1", "max_lod"),
            ('[[machine]]\nname = "a"\nroot = "~/r"', "ssh"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "/"', "root"),
            ('[[repo]]\npath = "relative"', "path"),
            ('[[repo]]\npath = "/x"\nlocal_if = ["("]', "local_if"),
            ('[[repo]]\npath = "/x"\ncargo = "test"', "cargo"),
            ("unknown_top = 1", "unknown_top"),
            ("local = 1", "local"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~"', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/"', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "//"', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "//a/.."', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~///"', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~//etc"', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~ /cache"', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~foo/cache"', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/.."', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = ""', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "cache"', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/a/.."', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "/a/.."', "root"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/r"\n[[machine]]\nname = "a"\nssh = "h2"\nroot = "~/r2"', "name"),
            ('[local]\nmax_load = true', "max_load"),
            ('[local]\nmax_load = -0.1', "max_load"),
            ('[local]\nmax_load = nan', "max_load"),
            ('[local]\nkeep_first = 1', "keep_first"),
            ('[local]\nlock = "relative.lock"', "lock"),
            ('[local]\nlock = "//"', "lock"),
            ('[local]\nlock = "/a/.."', "lock"),
            ('[local]\nlock = "~/."', "lock"),
            ('[local]\nlock = "~/a/.."', "lock"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/r"\nslots = 0', "slots"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/r"\nslots = true', "slots"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/r"\nmax_minutes = 0', "max_minutes"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/r"\nmin_free_memory_gib = -1', "min_free_memory_gib"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/r"\nmin_free_disk_gib = -1', "min_free_disk_gib"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/r"\nenv = { A = 1 }', "env"),
            ('[[machine]]\nname = "a"\nssh = "h"\nroot = "~/r"\nunknown_key = 1', "unknown_key"),
            ('[[repo]]\npath = "/x"\nunknown_repo_key = []', "unknown_repo_key"),
            ('[[repo]]\ngradle = ["build"]', "path"),
            ('[[repo]]\npath = "/x"\ngradle = [1]', "gradle"),
        )
        for text, word in cases:
            with self.subTest(text=text), self.assertRaisesRegex(ConfigError, word):
                load(self.box.write("c.toml", text))

    def test_worktree_belongs_to_the_repository_and_a_clone_does_not(self) -> None:
        self.box.git("worktree", "add", "-q", str(self.box.here / "wt"))
        self.box.git("clone", "-q", str(self.box.repo), str(self.box.here / "clone"))
        c = load(self.box.config_path)
        assert c is not None
        wt = find(self.box.here / "wt")
        clone = find(self.box.here / "clone")
        assert wt is not None and clone is not None
        self.assertIsNotNone(c.repo_for(wt))
        self.assertIsNone(c.repo_for(clone))

    def test_broken_config_and_old_python_do_not_stop_the_run(self) -> None:
        with mock.patch("remote_run.config.tomllib", None), self.assertRaisesRegex(ConfigError, "3.11"):
            load(self.box.config_path)
        self.box.config_path.write_text("[local", encoding="utf-8")
        r = self.box.run("--", "./gradlew", "build")
        self.assertEqual(r.returncode, 0)
        self.assertIn("remote-run: config error:", r.stderr)
        self.assertEqual(r.stderr.count("remote-run: running here: config error:"), 1)

    def test_missing_config_returns_none_and_paths_follow_home(self) -> None:
        self.box.config_path.unlink()
        self.assertIsNone(load())
        self.assertEqual(default_config_path(), self.box.here / ".config/build-forge/remote.toml")
        self.assertEqual(state_dir(), self.box.here / ".local/state/build-forge")
        self.assertEqual(Local().lock, self.box.here / ".local/state/build-forge/slot.lock")

        other_home = self.box.root / "other-home"
        other_home.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(other_home)}):
            self.assertEqual(default_config_path(), other_home / ".config/build-forge/remote.toml")
            self.assertEqual(Local().lock, other_home / ".local/state/build-forge/slot.lock")

    def test_non_linux_raises_config_error_when_config_exists_and_returns_none_without(self) -> None:
        with mock.patch.object(config.sys, "platform", "darwin"):
            with self.assertRaisesRegex(ConfigError, "Linux"):
                load(self.box.config_path)
            self.box.config_path.unlink()
            self.assertIsNone(load(self.box.config_path))

    def test_tilde_expansion_and_immutability(self) -> None:
        cfg_file = self.box.write(
            "tilde.toml",
            (
                '[local]\nlock = "~/my.lock"\n'
                '[[machine]]\nname = "m"\nssh = "h"\nroot = "~/remote-cache"\nenv = { FOO = "bar" }\n'
                '[[repo]]\npath = "~/repo"\ngradle = ["build"]\n'
            ),
        )
        c = load(cfg_file)
        assert c is not None
        self.assertEqual(c.local.lock, self.box.here / "my.lock")
        self.assertEqual(c.machines[0].root, "~/remote-cache")
        self.assertEqual(c.repos[0].path, self.box.here / "repo")
        self.assertEqual(c.machines[0].env["FOO"], "bar")
        with self.assertRaises(dataclasses.FrozenInstanceError):
            c.local.max_load = 1.0  # type: ignore[misc]
        with self.assertRaises(TypeError):
            c.machines[0].env["FOO"] = "baz"  # type: ignore[index]
        m = Machine(name="x", ssh="h", root="~/r", env={"A": "1"})
        with self.assertRaises(TypeError):
            m.env["A"] = "2"  # type: ignore[index]

    def test_cli_reports_classification_and_repo_membership_reasons(self) -> None:
        r_light = self.box.run("--", "./gradlew", "test", "--tests", "A")
        self.assertEqual(r_light.returncode, 0)
        self.assertEqual(r_light.stderr.count("remote-run: running here: not a heavy command:"), 1)
        self.assertIn("--tests", r_light.stderr)

        r_heavy = self.box.run("--", "./gradlew", "build")
        self.assertEqual(r_heavy.returncode, 0)
        self.assertEqual(r_heavy.stderr.count("remote-run: running here:"), 1)

        clone = self.box.here / "unlisted-clone"
        self.box.git("clone", "-q", str(self.box.repo), str(clone))
        r_unlisted = self.box.run("--", "./gradlew", "build", cwd=clone)
        self.assertEqual(r_unlisted.returncode, 0)
        self.assertEqual(r_unlisted.stderr.count("remote-run: running here: this repository is not in the config"), 1)

        # Outside git with config present -> not in config
        (self.box.here / "gradlew").write_bytes((self.box.repo / "gradlew").read_bytes())
        (self.box.here / "gradlew").chmod(0o755)
        r_outside = self.box.run("--", "./gradlew", "build", cwd=self.box.here)
        self.assertEqual(r_outside.returncode, 0)
        self.assertEqual(r_outside.stderr.count("remote-run: running here: this repository is not in the config"), 1)

        # Linked worktree IS recognized as part of the configured repo
        wt_path = self.box.here / "linked-wt"
        self.box.git("worktree", "add", "-q", str(wt_path))
        r_wt = self.box.run("--", "./gradlew", "bootJar", cwd=wt_path)
        self.assertEqual(r_wt.returncode, 0)
        self.assertIn("remote-run: running here: not a heavy command:", r_wt.stderr)
        self.assertIn("bootJar", r_wt.stderr)

    def test_sandbox_config_overrides_produce_valid_toml(self) -> None:
        self.box.config(
            local={"keep_first": False, "max_load": 0},
            machine={"env": {"TZ": "UTC"}, "max_minutes": 0.02},
            repo={"pass_env": ["APP_TOKEN"], "before": ["false"]},
        )
        c = load(self.box.config_path)
        assert c is not None
        self.assertEqual((c.local.keep_first, c.local.max_load), (False, 0.0))
        self.assertEqual((c.machines[0].max_minutes, c.machines[0].env["TZ"]), (0.02, "UTC"))
        self.assertEqual((c.repos[0].pass_env, c.repos[0].before), (("APP_TOKEN",), ("false",)))

        self.box.config(
            machines=[
                {"name": "laptop"},
                {"name": "far", "ssh": "unreachable.example", "max_load": 0},
            ]
        )
        c2 = load(self.box.config_path)
        assert c2 is not None
        self.assertEqual([m.name for m in c2.machines], ["laptop", "far"])
        self.assertEqual(c2.machines[1].ssh, "unreachable.example")
        self.assertEqual(c2.machines[1].max_load, 0.0)

        self.box.config(machines=[])
        c3 = load(self.box.config_path)
        assert c3 is not None
        self.assertEqual(c3.machines, ())

    def test_machine_env_uses_default_factory_and_imports_on_python_311(self) -> None:
        env_field = next(f for f in dataclasses.fields(Machine) if f.name == "env")
        self.assertIs(env_field.default, dataclasses.MISSING)
        self.assertIsNot(env_field.default_factory, dataclasses.MISSING)
        m = Machine(name="laptop", ssh="laptop.example", root="~/cache")
        self.assertEqual(dict(m.env), {})

        py311 = shutil.which("python3.11")
        if py311 is not None:
            env = {
                "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
                "PYTHONPATH": str(REPO_ROOT),
            }
            proc = subprocess.run(
                [
                    py311,
                    "-c",
                    "import remote_run.config as c; m = c.Machine('laptop', 'laptop.example', '~/cache'); assert dict(m.env) == {}",
                ],
                cwd=REPO_ROOT,
                env=env,
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)

    def test_expanduser_overflow_and_deep_toml_raise_config_error(self) -> None:
        bad_user_repo = self.box.write(
            "bad-user-repo.toml",
            '[[repo]]\npath = "~nonexistent_user_zzz/app"\n',
        )
        with self.assertRaisesRegex(ConfigError, "path"):
            load(bad_user_repo)

        with mock.patch.object(Path, "home", side_effect=RuntimeError("no home")):
            lock_cfg = self.box.write("no-home-lock.toml", '[local]\nlock = "/tmp/slot.lock"\n')
            with self.assertRaisesRegex(ConfigError, "lock"):
                load(lock_cfg)

        huge_int_cfg = self.box.write(
            "huge-int.toml",
            f"[local]\nmax_load = {'9' * 400}\n",
        )
        with self.assertRaisesRegex(ConfigError, "max_load.*finite"):
            load(huge_int_cfg)

        deep_toml = self.box.write(
            "deep.toml",
            "a = " + ("[" * 2000) + ("]" * 2000) + "\n",
        )
        with self.assertRaisesRegex(ConfigError, "invalid TOML"):
            load(deep_toml)

    def test_invalid_report_patterns_raise_config_error(self) -> None:
        invalid_patterns = (
            "/build/reports",
            "../x",
            ".git/config",
            "a/.git/b",
            "build\\reports",
            "",
            "   ",
            "./",
            ".",
            "a//b",
            "./../x",
            "a/./b",
        )
        for pattern in invalid_patterns:
            with self.subTest(pattern=pattern):
                escaped = pattern.replace("\\", "\\\\")
                cfg_file = self.box.write(
                    "bad-reports.toml",
                    f'[[repo]]\npath = "/x"\nreports = ["{escaped}"]\n',
                )
                with self.assertRaisesRegex(ConfigError, r"repo\[0\]\.reports: invalid report pattern"):
                    load(cfg_file)

        valid_cfg = self.box.write(
            "good-reports.toml",
            '[[repo]]\npath = "/x"\nreports = ["build/reports", "**/build/reports/", "./sub/out"]\n',
        )
        loaded = load(valid_cfg)
        assert loaded is not None
        self.assertEqual(loaded.repos[0].reports, ("build/reports", "**/build/reports/", "./sub/out"))

    def test_machine_ssh_destination_validation(self) -> None:
        invalid_ssh = (
            "ssh://user@host:2222",
            "2001:db8::1",
            "[2001:db8::1]",
            "[laptop]",
            "foo/bar",
            "foo\\bar",
            "user@",
            "@host",
            "a@b@c",
            "user@-host",
            "-laptop",
            "lap top",
        )
        for dest in invalid_ssh:
            with self.subTest(dest=dest):
                escaped = dest.replace("\\", "\\\\")
                cfg_file = self.box.write(
                    "bad-ssh.toml",
                    f'[[machine]]\nname = "laptop"\nssh = "{escaped}"\nroot = "~/cache"\n',
                )
                with self.assertRaisesRegex(ConfigError, r"machine\[0\]\.ssh:.*~/\.ssh/config"):
                    load(cfg_file)

        valid_ssh = (
            "laptop",
            "laptop.example",
            "user@laptop.example",
            "192.0.2.10",
        )
        for dest in valid_ssh:
            with self.subTest(valid_dest=dest):
                cfg_file = self.box.write(
                    "good-ssh.toml",
                    f'[[machine]]\nname = "laptop"\nssh = "{dest}"\nroot = "~/cache"\n',
                )
                loaded = load(cfg_file)
                assert loaded is not None
                self.assertEqual(loaded.machines[0].ssh, dest)


if __name__ == "__main__":
    unittest.main()
