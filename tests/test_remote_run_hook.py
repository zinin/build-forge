from __future__ import annotations

import io
import json
import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from remote_run import hook
from tests.remote_fakes import REPO_ROOT, Sandbox

STOPPED = [
    "./gradlew build",
    "cd app && ../gradlew build --console=plain",
    "export JAVA_HOME=/x && ./gradlew check 2>&1 | tail -50",
    "JAVA_HOME=/x timeout 1800 nice -n 10 ./gradlew test > out.log 2>&1",
    'date -Is && ./gradlew build; echo "exit $?"',
    "cargo test --workspace",
]

PASSED = [
    "./gradlew test --tests A",
    "remote-run -- ./gradlew build",
    "remote-run --here -- ./gradlew build",
    "herdr-review exclusive -- ./gradlew build",
    "./gradlew build && ./gradlew check",
    "for i in 1 2; do ./gradlew build; done",
    "if true; then ./gradlew build; fi",
    "sh -c './gradlew build'",
    "echo './gradlew build'",
    "cat <<EOF\n./gradlew build\nEOF",
    "(cd app && ../gradlew build)",
    "./gradlew build &",
    "./gradlew $TASKS build",
    "cd $DIR && ./gradlew build",
    "ssh host ./gradlew build",
    "git commit -m 'run ./gradlew build'",
]


class ParseTests(unittest.TestCase):
    def test_simple_and_wrapped_calls(self) -> None:
        cases = [
            ("./gradlew build", hook.SimpleCall(None, ("./gradlew", "build"))),
            (
                "cd app && ../gradlew build --console=plain",
                hook.SimpleCall("app", ("../gradlew", "build", "--console=plain")),
            ),
            (
                "cd a && cd b && ../../gradlew build",
                hook.SimpleCall("a/b", ("../../gradlew", "build")),
            ),
            (
                "cd a && cd /abs/dir && ./gradlew build",
                hook.SimpleCall("/abs/dir", ("./gradlew", "build")),
            ),
            (
                "cd app && ../gradlew build && cd ..",
                hook.SimpleCall("app", ("../gradlew", "build")),
            ),
            (
                "export JAVA_HOME=/x && ./gradlew check 2>&1 | tail -50",
                hook.SimpleCall(None, ("./gradlew", "check")),
            ),
            (
                "export JAVA_HOME=/x\n./gradlew check",
                hook.SimpleCall(None, ("./gradlew", "check")),
            ),
            (
                "./gradlew build \\\n  --console=plain",
                hook.SimpleCall(None, ("./gradlew", "build", "--console=plain")),
            ),
            (
                "./gradlew build # comment\necho done",
                hook.SimpleCall(None, ("./gradlew", "build")),
            ),
            (
                "./gradlew build; echo done",
                hook.SimpleCall(None, ("./gradlew", "build")),
            ),
            (
                'echo ";" && ./gradlew build',
                hook.SimpleCall(None, ("./gradlew", "build")),
            ),
            (
                'echo "(" && ./gradlew build',
                hook.SimpleCall(None, ("./gradlew", "build")),
            ),
            (
                "echo '`foo`' && ./gradlew build",
                hook.SimpleCall(None, ("./gradlew", "build")),
            ),
            (
                'export JAVA_HOME=/x && cd app && ../gradlew build; echo "exit $?"',
                hook.SimpleCall("app", ("../gradlew", "build")),
            ),
            (
                "./gradlew test --max-workers 4 > out.log 2>&1",
                hook.SimpleCall(None, ("./gradlew", "test", "--max-workers", "4")),
            ),
            (
                "JAVA_HOME=/x timeout 1800 nice -n 10 ./gradlew test > out.log 2>&1",
                hook.SimpleCall(None, ("./gradlew", "test")),
            ),
            (
                "timeout -k 10 -s TERM --foreground 30m nice --adjustment=5 time -p ./gradlew check &> all.log",
                hook.SimpleCall(None, ("./gradlew", "check")),
            ),
            (
                "time JAVA_HOME=/x ./gradlew build",
                hook.SimpleCall(None, ("./gradlew", "build")),
            ),
            (
                "2>&1 ./gradlew build >> log.txt",
                hook.SimpleCall(None, ("./gradlew", "build")),
            ),
            (
                "./gradlew build >| out.log &>> all.log < /dev/null",
                hook.SimpleCall(None, ("./gradlew", "build")),
            ),
            (
                "gradle build",
                hook.SimpleCall(None, ("gradle", "build")),
            ),
            (
                "cargo test --workspace",
                hook.SimpleCall(None, ("cargo", "test", "--workspace")),
            ),
            (
                "./gradlew build | tail -50",
                hook.SimpleCall(None, ("./gradlew", "build")),
            ),
        ]
        for command, expected in cases:
            with self.subTest(command=command):
                self.assertEqual(hook.parse(command), expected)

    def test_rejected_forms_return_none(self) -> None:
        rejected = [
            "",
            "   \n  ",
            "# just a comment",
            './gradlew "build',
            "./gradlew build \\",
            "(./gradlew build)",
            "{ ./gradlew build; }",
            "cat <(echo x) && ./gradlew build",
            "./gradlew build &",
            "./gradlew build &\n",
            "cat <<EOF\n./gradlew build\nEOF",
            "cat <<-EOF\n./gradlew build\nEOF",
            "cat <<< './gradlew build'",
            "if true; then ./gradlew build; fi",
            "for x in a b; do ./gradlew build; done",
            "while false; do ./gradlew build; done",
            "until true; do ./gradlew build; done",
            "case x in a) ./gradlew build ;; esac",
            "select x in a; do ./gradlew build; done",
            "function f { ./gradlew build; }",
            "[[ -f gradlew ]] && ./gradlew build",
            "sh -c './gradlew build'",
            "/bin/bash -c './gradlew build'",
            "zsh -c './gradlew build'",
            "dash -c './gradlew build'",
            "fish -c './gradlew build'",
            "ssh host ./gradlew build",
            "eval './gradlew build'",
            "exec ./gradlew build",
            "echo build | xargs ./gradlew",
            "flock /tmp/build.lock ./gradlew build",
            "remote-run -- ./gradlew build",
            "/usr/local/bin/remote-run -- ./gradlew build",
            "herdr-review exclusive -- ./gradlew build",
            "pushd app && ../gradlew build",
            "timeout 1800 sh -c './gradlew build'",
            "timeout 1800 remote-run -- ./gradlew build",
            "timeout --unknown 10 ./gradlew build",
            "nice --unknown ./gradlew build",
            "./gradlew $TASKS build",
            './gradlew "$(echo build)"',
            "./gradlew $(echo build)",
            "./gradlew `echo build`",
            './gradlew "`echo build`"',
            "echo `ls; ./gradlew build; ls`",
            "OUT=`cd app && ../gradlew build; echo ok`",
            "./$DIR/gradlew build",
            "cd $DIR && ./gradlew build",
            'cd "$DIR" && ./gradlew build',
            "cd `pwd` && ./gradlew build",
            "cd - && ./gradlew build",
            "cd && ./gradlew build",
            "cd a b && ./gradlew build",
            "cd ~/app && ./gradlew build",
            "cd app* && ./gradlew build",
            "cd app || ./gradlew build",
            "cd app | ./gradlew build",
            "test -d app && cd app; ./gradlew build",
            "test -d app && cd app\n./gradlew build",
            "test -d app && cd app && echo ok; ./gradlew build",
            "cd app && echo ok || ./gradlew build",
            "./gradlew build && ./gradlew check",
            "./gradlew test --tests A && ./gradlew build",
            "./gradlew build\ncargo test --workspace",
            "./gradlew build >",
            "./gradlew build > | tail -10",
            "&& ./gradlew build",
            "./gradlew build |",
            "yes | ./gradlew build",
            "echo y | cargo test",
            "ls -la",
            "echo './gradlew build'",
            "git commit -m 'run ./gradlew build'",
        ]
        for command in rejected:
            with self.subTest(command=command):
                self.assertIsNone(hook.parse(command))


class HookTests(unittest.TestCase):
    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)
        self.box.config()
        (self.box.repo / "app").mkdir(exist_ok=True)

    def hook(self, command: str, *, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
        payload = json.dumps(
            {
                "cwd": str(self.box.repo if cwd is None else cwd),
                "tool_input": {"command": command},
            }
        )
        return self.box.run("hook", stdin=payload)

    def registered(
        self,
        command: str,
        *,
        plugin_root: str | None = None,
        extra_env: dict[str, str] | None = None,
    ) -> subprocess.CompletedProcess[str]:
        hooks_path = REPO_ROOT / "claude-hooks" / "hooks.json"
        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        hook_cmd = data["hooks"]["PreToolUse"][0]["hooks"][0]["command"]
        payload = json.dumps(
            {
                "cwd": str(self.box.repo),
                "tool_input": {"command": command},
            }
        )
        env = {
            "HOME": str(self.box.here),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "LANG": "C.UTF-8",
            "CLAUDE_PLUGIN_ROOT": str(REPO_ROOT) if plugin_root is None else plugin_root,
        }
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            ["sh", "-c", hook_cmd],
            cwd=self.box.repo,
            env=env,
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )

    # --- 4 prescribed tests from Task 10 brief ---

    def test_tables(self) -> None:
        for commands_list, code in ((STOPPED, 2), (PASSED, 0)):
            for command in commands_list:
                with self.subTest(command=command):
                    result = self.hook(command)
                    self.assertEqual(result.returncode, code)
                    if code == 0:
                        self.assertEqual(result.stderr, "")

    def test_hint_says_where_to_put_it(self) -> None:
        result = self.hook("./gradlew build")
        self.assertEqual(result.returncode, 2)
        first_line = result.stderr.splitlines()[0]
        self.assertIn(
            'Insert "remote-run -- " right before the build command and repeat everything else unchanged',
            first_line,
        )
        self.assertIn("&& remote-run -- ./gradlew build", result.stderr)
        # A model that is offered --here takes it, and then no run ever leaves
        self.assertNotIn("--here", result.stderr)
        self.assertNotIn("remote-run: exit ", result.stderr)

    def test_failure_of_the_hook_lets_the_command_through(self) -> None:
        for bad_stdin in ("not json", "[1, 2]", "null", '"text"'):
            with self.subTest(stdin=bad_stdin):
                result = self.box.run("hook", stdin=bad_stdin)
                self.assertEqual(result.returncode, 1)
                self.assertNotIn("remote-run: exit ", result.stderr)

    def test_command_from_hooks_json(self) -> None:
        self.assertEqual(self.registered("./gradlew build").returncode, 2)
        self.box.config_path.unlink()
        r = self.registered("./gradlew build")
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        # Without config the shell wrapper exits before invoking remote-run / Python
        r_no_bin = self.registered("./gradlew build", plugin_root="/nonexistent-plugin-root")
        self.assertEqual((r_no_bin.returncode, r_no_bin.stderr), (0, ""))

    def test_claude_hook_skips_in_grok_and_codex(self) -> None:
        for env_var in ("GROK_PLUGIN_ROOT", "CODEX_THREAD_ID", "CODEX_SANDBOX"):
            with self.subTest(env_var=env_var):
                r = self.registered("./gradlew build", extra_env={env_var: "1"})
                self.assertEqual((r.returncode, r.stderr), (0, ""))

    # --- Additional edge cases ---

    def test_broken_config_passes_silently(self) -> None:
        self.box.config_path.write_text("not valid toml = = =", encoding="utf-8")
        result = self.hook("./gradlew build")
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_missing_config_in_direct_hook_passes_silently(self) -> None:
        self.box.config_path.unlink()
        result = self.hook("./gradlew build")
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_missing_fields_or_unconfigured_repo_pass_silently(self) -> None:
        for payload in (
            "{}",
            json.dumps({"cwd": str(self.box.repo)}),
            json.dumps({"cwd": str(self.box.repo), "tool_input": {}}),
            json.dumps({"cwd": str(self.box.repo), "tool_input": {"command": ""}}),
            json.dumps({"tool_input": {"command": "./gradlew build"}}),
            json.dumps({"cwd": str(self.box.here / "missing"), "tool_input": {"command": "./gradlew build"}}),
        ):
            with self.subTest(payload=payload):
                result = self.box.run("hook", stdin=payload)
                self.assertEqual((result.returncode, result.stderr), (0, ""))

        # Outside any configured repo
        outside = self.box.here / "outside"
        outside.mkdir()
        result = self.hook("cargo test --workspace", cwd=outside)
        self.assertEqual((result.returncode, result.stderr), (0, ""))

        # Nonexistent cd target inside repo
        result = self.hook("cd missing-subdir && ../gradlew build")
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_local_if_and_refused_gradlew_pass_silently(self) -> None:
        result = self.hook("./gradlew test -PgoldenWrite=true")
        self.assertEqual((result.returncode, result.stderr), (0, ""))

        outside_gradlew = self.box.here / "gradlew"
        outside_gradlew.write_text("#!/bin/sh\n", encoding="utf-8")
        outside_gradlew.chmod(0o755)
        result = self.hook("../gradlew build")
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_piped_stdin_build_passes_through(self) -> None:
        result = self.hook("yes | ./gradlew build")
        self.assertEqual((result.returncode, result.stderr), (0, ""))

    def test_unexpected_internal_error_returns_one(self) -> None:
        payload = json.dumps(
            {"cwd": str(self.box.repo), "tool_input": {"command": "./gradlew build"}}
        )
        stderr = io.StringIO()
        with mock.patch("remote_run.hook.config.load", side_effect=RuntimeError("boom")):
            code = hook.run(io.StringIO(payload), stderr)
        self.assertEqual(code, 1)

    def test_extra_cli_arg_returns_one_silently(self) -> None:
        result = self.box.run("hook", "unexpected", stdin="{}")
        self.assertEqual(result.returncode, 1)
        self.assertNotIn("remote-run: exit ", result.stderr)

    def test_backtick_substitutions_and_conditional_cd(self) -> None:
        for command in (
            "echo `ls; ./gradlew build; ls`",
            "OUT=`cd app && ../gradlew build; echo ok`",
            './gradlew "`echo build`"',
            "test -d app && cd app; ./gradlew build",
            "test -d app && cd app; ../gradlew build",
            "test -d app && cd app\n./gradlew build",
            "test -d app && cd app && echo ok; ./gradlew build",
        ):
            with self.subTest(command=command):
                result = self.hook(command)
                self.assertEqual((result.returncode, result.stderr), (0, ""))

        quoted_backtick = self.hook("echo '`foo`' && ./gradlew build")
        self.assertEqual(quoted_backtick.returncode, 2)

    def test_non_linux_and_missing_tomllib_pass_silently(self) -> None:
        payload = json.dumps(
            {"cwd": str(self.box.repo), "tool_input": {"command": "./gradlew build"}}
        )
        with self.box.path_env():
            for platform in ("darwin", "win32"):
                with self.subTest(platform=platform):
                    stderr = io.StringIO()
                    with mock.patch("remote_run.config.sys.platform", platform):
                        code = hook.run(io.StringIO(payload), stderr)
                    self.assertEqual((code, stderr.getvalue()), (0, ""))

            stderr = io.StringIO()
            with mock.patch("remote_run.config.tomllib", None):
                code = hook.run(io.StringIO(payload), stderr)
            self.assertEqual((code, stderr.getvalue()), (0, ""))

    def test_hook_without_fcntl_passes_silently_and_skips_heavy_imports(self) -> None:
        payload = json.dumps(
            {"cwd": str(self.box.repo), "tool_input": {"command": "./gradlew build"}}
        )
        env = {
            "HOME": str(self.box.here),
            "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
            "PYTHONPATH": str(REPO_ROOT),
            "LANG": "C.UTF-8",
        }

        # 1. bin/remote-run hook fast-path avoids importing remote_run.helper (and fcntl)
        bin_script = (
            "import runpy, sys\n"
            "sys.modules['fcntl'] = None\n"
            "sys.platform = 'win32'\n"
            f"sys.argv = [{str(REPO_ROOT / 'bin' / 'remote-run')!r}, 'hook']\n"
            "try:\n"
            f"    runpy.run_path({str(REPO_ROOT / 'bin' / 'remote-run')!r}, run_name='__main__')\n"
            "except SystemExit as exc:\n"
            "    assert 'remote_run.helper' not in sys.modules, 'helper should not be imported for hook'\n"
            "    sys.exit(exc.code)\n"
        )
        r_bin = subprocess.run(
            ["python3", "-c", bin_script],
            cwd=self.box.repo,
            env=env,
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual((r_bin.returncode, r_bin.stderr), (0, ""))

        # 2. remote_run.cli.main(['hook']) is also import-safe when fcntl is unavailable
        cli_script = (
            "import sys\n"
            "sys.modules['fcntl'] = None\n"
            "sys.platform = 'darwin'\n"
            "from remote_run import cli\n"
            "sys.exit(cli.main(['hook']))\n"
        )
        r_cli = subprocess.run(
            ["python3", "-c", cli_script],
            cwd=self.box.repo,
            env=env,
            input=payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual((r_cli.returncode, r_cli.stderr), (0, ""))


class AntigravityHookTests(unittest.TestCase):
    """The same decision in Antigravity's protocol: JSON on stdout, exit code always 0."""

    def setUp(self) -> None:
        self.box = Sandbox()
        self.addCleanup(self.box.close)
        self.box.config()

    def payload(
        self,
        command: str,
        *,
        tool: str = "run_command",
        cwd: Path | None = None,
        arg_cwd: str | None = None,
    ) -> str:
        args: dict[str, object] = {
            "CommandLine": command,
            "WaitMsBeforeAsync": 5000,
            "toolSummary": "Build",
        }
        if arg_cwd is not None:
            args["Cwd"] = arg_cwd
        return json.dumps(
            {
                "toolCall": {
                    "id": "toolu_01",
                    "name": tool,
                    "args": args,
                },
                "stepIdx": 19,
                "hookEventName": "PreToolUse",
                "cwd": str(self.box.repo if cwd is None else cwd),
                "workspacePaths": [str(self.box.repo)],
            }
        )

    def decision(self, stdin: str) -> dict[str, str]:
        r = self.box.run("hook", "--agy", stdin=stdin)
        self.assertEqual((r.returncode, r.stderr), (0, ""))
        return json.loads(r.stdout)

    def test_direct_heavy_build_is_denied_with_the_hint(self) -> None:
        got = self.decision(self.payload("./gradlew build"))
        self.assertEqual(got["decision"], "deny")
        self.assertIn('Insert "remote-run -- " right before the build command', got["reason"])
        self.assertIn("BypassSandbox: true", got["reason"])

    def test_everything_else_keeps_the_usual_permissions(self) -> None:
        # "allow" hands the call over to agy's own rules, "auto_approve" would skip them
        for stdin in (
            self.payload("./gradlew test --tests A"),
            self.payload("remote-run -- ./gradlew build"),
            self.payload("./gradlew build", tool="write_to_file"),
            "not json",
            "[]",
            "{}",
            '{"toolCall": {"name": "run_command"}}',
        ):
            with self.subTest(stdin=stdin[:90]):
                self.assertEqual(self.decision(stdin), {"decision": "allow"})

    def test_command_from_the_plugin_file(self) -> None:
        (group,) = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8")).values()
        (entry,) = group["PreToolUse"]
        (handler,) = entry["hooks"]
        self.assertEqual((entry["matcher"], handler["type"]), ("run_command", "command"))

        def _registered() -> str:
            r = subprocess.run(
                ["sh", "-c", handler["command"]],
                cwd=REPO_ROOT,  # agy runs a plugin's hooks in the plugin's own directory
                env={"HOME": str(self.box.here), "PATH": os.environ["PATH"], "LANG": "C.UTF-8"},
                input=self.payload("./gradlew build"),
                capture_output=True,
                text=True,
                timeout=15,
            )
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            return json.loads(r.stdout)["decision"]

        self.assertEqual(_registered(), "deny")
        self.box.config_path.unlink()
        self.assertEqual(_registered(), "allow")

    def test_run_agy_respects_relative_and_absolute_cwd_arg(self) -> None:
        (self.box.repo / "app").mkdir(exist_ok=True)
        # Relative Cwd resolving into repo from parent directory
        got_rel = self.decision(
            self.payload("./gradlew build", cwd=self.box.here, arg_cwd=self.box.repo.name)
        )
        self.assertEqual(got_rel["decision"], "deny")

        # Relative Cwd resolving to subdir inside repo
        got_sub = self.decision(
            self.payload("../gradlew build", cwd=self.box.repo, arg_cwd="app")
        )
        self.assertEqual(got_sub["decision"], "deny")

        # Absolute Cwd pointing into repo overrides outside payload cwd
        got_abs_in = self.decision(
            self.payload("./gradlew build", cwd=self.box.here, arg_cwd=str(self.box.repo))
        )
        self.assertEqual(got_abs_in["decision"], "deny")

        # Absolute Cwd pointing outside repo overrides repo payload cwd
        got_abs_out = self.decision(
            self.payload("./gradlew build", cwd=self.box.repo, arg_cwd=str(self.box.here))
        )
        self.assertEqual(got_abs_out, {"decision": "allow"})

    def test_agy_hook_allows_workspace_plugin_without_remote_run_on_path(self) -> None:
        (group,) = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8")).values()
        handler_cmd = group["PreToolUse"][0]["hooks"][0]["command"]

        ws_plugin = self.box.root / "ws" / ".agents" / "plugins" / "build-forge"
        ws_plugin.mkdir(parents=True)
        (ws_plugin / "bin").symlink_to(REPO_ROOT / "bin")

        # Create a clean PATH without remote-run (just system dirs where python3/git live)
        no_remote_run_bin = self.box.root / "clean-path-bin"
        no_remote_run_bin.mkdir()
        for tool in ("python3", "git", "sh"):
            found = os.path.realpath(
                next(
                    (
                        os.path.join(d, tool)
                        for d in os.environ.get("PATH", "/usr/bin:/bin").split(os.pathsep)
                        if os.path.isfile(os.path.join(d, tool)) and os.access(os.path.join(d, tool), os.X_OK)
                    ),
                    f"/usr/bin/{tool}",
                )
            )
            (no_remote_run_bin / tool).symlink_to(found)

        def _run_hook(cwd: Path, path_env: str) -> str:
            r = subprocess.run(
                ["sh", "-c", handler_cmd],
                cwd=cwd,
                env={"HOME": str(self.box.here), "PATH": path_env, "LANG": "C.UTF-8"},
                input=self.payload("./gradlew build"),
                capture_output=True,
                text=True,
                timeout=15,
                check=False,
            )
            self.assertEqual((r.returncode, r.stderr), (0, ""))
            return json.loads(r.stdout)["decision"]

        # Inside .agents/plugins/ without remote-run on PATH -> allow
        self.assertEqual(_run_hook(ws_plugin, str(no_remote_run_bin)), "allow")
        # Inside .agents/plugins/ with remote-run on PATH -> deny
        self.assertEqual(
            _run_hook(ws_plugin, f"{REPO_ROOT / 'bin'}{os.pathsep}{no_remote_run_bin}"),
            "deny",
        )
        # Outside .agents/plugins/ without remote-run on PATH -> deny
        self.assertEqual(_run_hook(REPO_ROOT, str(no_remote_run_bin)), "deny")


if __name__ == "__main__":
    unittest.main()
