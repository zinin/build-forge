from __future__ import annotations

import re
import shlex
import tempfile
import unittest
from pathlib import Path

from remote_run.commands import Command, Verdict, classify
from remote_run.config import Repo

GRADLE_HEAVY = [
    "build",
    "check test",
    ":core:integrationTest",
    "build checkLicense --console plain",
    "build --continue -Pa=1 --max-workers 4",
    "-p app build",
]
GRADLE_HERE = [
    "",
    "assemble",
    "bootJar",
    "checkLicense",
    "clean build",
    "spotlessApply check",
    "build -x test",
    "build --dry-run",
    "build -m",
    "help --task build",
    "test --tests A",
    "build --write-locks",
    "build --update-locks a:b",
    "build --write-verification-metadata sha256",
    "build --init-script i.gradle",
    "build -PgoldenWrite=true",
    "build -Pout=/tmp/x",
    "build -Pout=~/x",
    "-p ../other build",
    "build --offline",
    "build --no-such-option",
]
CARGO_HEAVY = [
    "test",
    "+nightly test",
    "--locked test",
    "test --workspace --no-fail-fast",
    "test -- --test-threads=1",
    "test -- --test-threads 1",
    "test -- --nocapture --skip slow --format terse",
    "clippy --workspace --all-targets -- -D warnings",
]
CARGO_HERE = [
    "build",
    "fmt",
    "test --no-run",
    "test -p core",
    "test --package core",
    "test --lib",
    "test --bin app",
    "test --test api",
    "test --example demo",
    "test some_name",
    "clippy --fix",
    "test --config net.offline=true",
    "test --manifest-path x/Cargo.toml",
    "test --target-dir out",
    "test --target x86_64-pc-windows-msvc",
    "test --offline",
    "test -- /tmp/x",
    "test -- some_name",
    "test --workspace -- --exact a::b",
    "test -- --test-threads 1 some_name",
    "test -- --skip slow some_name",
]


class CommandClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="remote-run-cmd-")
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve() / "repo"
        self.root.mkdir()
        self.repo = Repo(
            path=self.root,
            gradle=("build", "check", "test", "integrationTest"),
            gradle_with=("checkLicense", "ktlintCheck"),
            cargo=("test", "clippy"),
            local_if=(re.compile(r"-P\w+Write=true"),),
        )

    def verdict(self, tool: str, line: str, *, cwd: Path | None = None, repo: Repo | None = None) -> Verdict:
        program = "./gradlew" if tool == "gradle" else "cargo"
        argv = (program, *shlex.split(line))
        cmd = Command(tool=tool, argv=argv, program="gradlew" if tool == "gradle" else "cargo")
        return classify(cmd, self.repo if repo is None else repo, self.root if cwd is None else cwd, self.root)

    def test_tables(self) -> None:
        for tool, lines, heavy in (
            ("gradle", GRADLE_HEAVY, True),
            ("gradle", GRADLE_HERE, False),
            ("cargo", CARGO_HEAVY, True),
            ("cargo", CARGO_HERE, False),
        ):
            for line in lines:
                with self.subTest(tool=tool, line=line):
                    self.assertIs(self.verdict(tool, line).heavy, heavy)

    def test_says_what_decided(self) -> None:
        self.assertIn("bootJar", self.verdict("gradle", "build bootJar").reason)
        self.assertEqual(
            self.verdict("gradle", ":core:test checkLicense").tasks,
            (":core:test", "checkLicense"),
        )
        self.assertEqual(self.verdict("cargo", "+nightly --locked test").tasks, ("test",))

    def test_path_may_leave_the_directory_but_not_the_root(self) -> None:
        (self.root / "app").mkdir()
        (self.root / "lib").mkdir()
        (self.root / "sub").mkdir()
        repo_name = self.root.name
        self.assertTrue(self.verdict("gradle", "-p ../lib build", cwd=self.root / "app").heavy)
        self.assertFalse(self.verdict("gradle", "-p ../../outside build", cwd=self.root / "app").heavy)
        self.assertFalse(self.verdict("gradle", f"-p ../{repo_name}/sub build", cwd=self.root).heavy)
        self.assertFalse(self.verdict("gradle", f"-p ../../{repo_name}/lib build", cwd=self.root / "app").heavy)
        self.assertFalse(self.verdict("gradle", f"build -Pout=../{repo_name}/sub", cwd=self.root).heavy)
        self.assertTrue(self.verdict("cargo", "test -- --logfile=../lib/log", cwd=self.root / "app").heavy)
        self.assertFalse(self.verdict("cargo", "test -- --logfile=../../outside", cwd=self.root / "app").heavy)
        self.assertFalse(self.verdict("cargo", f"test -- --logfile=../{repo_name}/sub", cwd=self.root).heavy)

    def test_member_crate_is_not_the_whole_workspace(self) -> None:
        (self.root / "Cargo.toml").write_text("[workspace]\nmembers = ['crates/a']\n", encoding="utf-8")
        member = self.root / "crates" / "a"
        (member / "src").mkdir(parents=True)
        (member / "Cargo.toml").write_text("[package]\nname = 'a'\n", encoding="utf-8")

        self.assertFalse(self.verdict("cargo", "test", cwd=member).heavy)
        self.assertFalse(self.verdict("cargo", "test", cwd=member / "src").heavy)
        self.assertTrue(self.verdict("cargo", "test --workspace", cwd=member).heavy)
        self.assertTrue(self.verdict("cargo", "test --all", cwd=member).heavy)
        self.assertTrue(self.verdict("cargo", "test", cwd=self.root).heavy)

    def test_single_crate_subdir_without_nested_manifest_stays_heavy(self) -> None:
        (self.root / "Cargo.toml").write_text("[package]\nname = 'solo'\n", encoding="utf-8")
        (self.root / "src").mkdir()
        self.assertTrue(self.verdict("cargo", "test", cwd=self.root / "src").heavy)

    def test_gradle_toggle_forms_and_value_syntaxes(self) -> None:
        heavy_lines = [
            "build --no-continue --no-parallel --no-build-cache --no-configuration-cache",
            "build --no-configure-on-demand --no-daemon --no-scan --no-watch-fs",
            "build --parallel --build-cache --configuration-cache --configure-on-demand --daemon --scan --watch-fs",
            "build --rerun --rerun-tasks --refresh-dependencies --stacktrace --full-stacktrace",
            "build --info --debug --quiet --warn --profile -s -S -i -d -q -w",
            "build --console=plain --warning-mode all --max-workers=4 --priority=low --configuration-cache-problems=warn",
            "--project-dir=app build",
            "-p=app build",
            "-papp build",
            "build --project-prop a=1 --system-prop b=2 -P c=3 -D d=4 -De=5",
        ]
        for line in heavy_lines:
            with self.subTest(line=line):
                self.assertTrue(self.verdict("gradle", line).heavy)

        here_lines = [
            "build --console",
            "build -p",
            "build -P",
            "build -D",
            "-p= build",
            "--project-dir= build",
            "-p../other build",
            "--project-dir=../other build",
            "build -P/tmp/x",
            "build --",
            "build --daemon=true",
        ]
        for line in here_lines:
            with self.subTest(line=line):
                self.assertFalse(self.verdict("gradle", line).heavy)

    def test_gradle_project_dir_symlink_outside_root_stays_here(self) -> None:
        outside = self.root.parent / "outside"
        outside.mkdir()
        (self.root / "escape").symlink_to(outside)
        self.assertFalse(self.verdict("gradle", "-p escape build").heavy)
        self.assertFalse(self.verdict("gradle", "--project-dir=escape build").heavy)

    def test_cargo_allowed_flags_and_edge_cases(self) -> None:
        heavy_lines = [
            "test --all --all-targets --all-features --no-default-features --release -r",
            "test --locked --no-fail-fast --keep-going --verbose -v -vv --quiet -q --no-deps",
            "test --features a,b -F c -Fd --profile dev --jobs 4 -j4 --color=always --message-format short --exclude slow",
            "+stable --locked -q --color always test",
        ]
        for line in heavy_lines:
            with self.subTest(line=line):
                self.assertTrue(self.verdict("cargo", line).heavy)

        here_lines = [
            "",
            "+nightly",
            "-- test",
            "test --frozen",
            "test --features",
            "test -F",
            "test -j",
            "test --exclude",
            "test -- ~/secret",
            "test -- --output=/tmp/out",
            "test -- ../outside",
            "test +nightly",
            "+nightly +stable test",
            "test -vvv",
        ]
        for line in here_lines:
            with self.subTest(line=line):
                self.assertFalse(self.verdict("cargo", line).heavy)

    def test_local_if_applies_after_cargo_separator(self) -> None:
        repo = Repo(
            path=self.root,
            cargo=("test",),
            local_if=(re.compile(r"--bless"),),
        )
        verdict = self.verdict("cargo", "test -- --bless", repo=repo)
        self.assertFalse(verdict.heavy)
        self.assertIn("--bless", verdict.reason)

    def test_unknown_tool_stays_here(self) -> None:
        cmd = Command(tool="maven", argv=("mvn", "test"), program="mvn")
        self.assertFalse(classify(cmd, self.repo, self.root, self.root).heavy)

    def test_gradle_local_if_matches_all_property_spellings(self) -> None:
        local_spellings = (
            "build -PgoldenWrite=true",
            "build -P goldenWrite=true",
            "build -P=goldenWrite=true",
            "build --project-prop=goldenWrite=true",
            "build --project-prop goldenWrite=true",
            "build -Dorg.gradle.project.goldenWrite=true",
            "build -D org.gradle.project.goldenWrite=true",
            "build -D=org.gradle.project.goldenWrite=true",
            "build --system-prop=org.gradle.project.goldenWrite=true",
            "build --system-prop org.gradle.project.goldenWrite=true",
        )
        for line in local_spellings:
            with self.subTest(line=line):
                v = self.verdict("gradle", line)
                self.assertFalse(v.heavy)
                self.assertIn("local_if", v.reason)

        for heavy_line in (
            "build -Dorg.gradle.other.goldenWrite=true",
            "build --project-prop other=true",
            "build --system-prop org.gradle.project.other=true",
        ):
            with self.subTest(heavy_line=heavy_line):
                self.assertTrue(self.verdict("gradle", heavy_line).heavy)

    def test_cargo_test_query_flags_after_separator_are_not_heavy(self) -> None:
        for line in (
            "test -- --list",
            "test -- --help",
            "test -- -h",
            "test --workspace -- --nocapture --list",
            "test -- --test-threads 1 --help",
        ):
            with self.subTest(line=line):
                v = self.verdict("cargo", line)
                self.assertFalse(v.heavy)
                self.assertTrue(v.reason)

        # --list passed as the value of --skip is not the query flag
        self.assertTrue(self.verdict("cargo", "test -- --skip --list").heavy)


if __name__ == "__main__":
    unittest.main()
