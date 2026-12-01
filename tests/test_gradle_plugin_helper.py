import http.client
import importlib.util
import io
import json
import pathlib
import sys
import tempfile
import unittest
import urllib.error
from contextlib import ExitStack, redirect_stdout
from unittest.mock import MagicMock, patch

HELPER_PATH = (
    pathlib.Path(__file__).resolve().parent.parent
    / "skills"
    / "gradle-plugin-updater"
    / "scripts"
    / "gradle_plugin_helper.py"
)


def load_helper():
    spec = importlib.util.spec_from_file_location("gradle_plugin_helper", HELPER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_urlopen_response(html: str):
    response = MagicMock()
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    response.read.return_value = html.encode("utf-8")
    return response


class TestGradlePluginHelper(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helper = load_helper()

    def test_search_plugins_parses_unique_ids(self):
        html = (
            '<html><body>'
            '<a href="/plugin/org.liquibase.gradle">Liquibase</a>'
            '<a href="/plugin/org.liquibase.gradle">Liquibase duplicate</a>'
            '<a href="/plugin/org.liquibase.gradle/version/2.2.0">2.2.0</a>'
            '</body></html>'
        )
        with patch.object(
            self.helper, "urlopen", return_value=make_urlopen_response(html)
        ):
            result = self.helper.search_plugins("liquibase")

        self.assertIs(result["success"], True)
        self.assertEqual(
            result["plugins"],
            [
                {
                    "id": "org.liquibase.gradle",
                    "url": "https://plugins.gradle.org/plugin/org.liquibase.gradle",
                }
            ],
        )

    def test_get_plugin_versions_parses_links_and_latest_tag(self):
        html = (
            '<html><body>'
            '<p id="plugin-id-version">3.0.2</p>'
            '<a href="/plugin/org.liquibase.gradle/3.0.1">3.0.1</a>'
            '</body></html>'
        )
        with patch.object(
            self.helper, "urlopen", return_value=make_urlopen_response(html)
        ):
            result = self.helper.get_plugin_versions("org.liquibase.gradle")

        self.assertIs(result["success"], True)
        self.assertEqual(result["latest_version"], "3.0.2")
        self.assertEqual(result["versions"][:2], ["3.0.2", "3.0.1"])

    def test_get_plugin_versions_quotes_plugin_id(self):
        html = '<html><body><p id="plugin-id-version">1.0.0</p></body></html>'
        with patch.object(
            self.helper, "urlopen", return_value=make_urlopen_response(html)
        ) as mock_urlopen:
            result = self.helper.get_plugin_versions("bad id")

        self.assertIs(result["success"], True)
        self.assertEqual(result["plugin_id"], "bad id")
        mock_urlopen.assert_called_once()
        req = mock_urlopen.call_args[0][0]
        self.assertEqual(req.full_url, "https://plugins.gradle.org/plugin/bad%20id")

    def test_get_plugin_versions_page_without_version_info_is_parse_error(self):
        html = "<html><body><p>Proxy at 10.0.0.1 is unavailable</p></body></html>"
        with patch.object(
            self.helper, "urlopen", return_value=make_urlopen_response(html)
        ):
            result = self.helper.get_plugin_versions("org.liquibase.gradle")

        self.assertIs(result["success"], False)
        self.assertEqual(result["error_type"], "parse")
        self.assertNotIn("latest_version", result)

    def _assert_error_cases(self, url, call_fn):
        cases = [
            (
                "not_found",
                urllib.error.HTTPError(url, 404, "Not Found", {}, io.BytesIO(b"")),
                "not_found",
                "HTTP error 404:",
            ),
            (
                "http_500",
                urllib.error.HTTPError(
                    url, 500, "Internal Server Error", {}, io.BytesIO(b"")
                ),
                "http",
                "HTTP error 500:",
            ),
            ("url_error", urllib.error.URLError("DNS error"), "network", "URL error:"),
            ("timeout", TimeoutError("timed out"), "network", "Network error:"),
            (
                "os_error",
                OSError("connection reset"),
                "network",
                "Network error:",
            ),
            (
                "invalid_url",
                http.client.InvalidURL("bad"),
                "unexpected",
                "Invalid URL:",
            ),
            (
                "incomplete_read",
                http.client.IncompleteRead(b"partial"),
                "network",
                "Network error:",
            ),
            ("unexpected", RuntimeError("boom"), "unexpected", "Unexpected error:"),
        ]
        for label, exc, expected_type, expected_prefix in cases:
            with self.subTest(label=label):
                with patch.object(self.helper, "urlopen", side_effect=exc):
                    result = call_fn()

                self.assertIs(result["success"], False)
                self.assertEqual(result.get("error_type"), expected_type)
                self.assertTrue(
                    result.get("error", "").startswith(expected_prefix),
                    f"Expected error starting with {expected_prefix!r}, got {result.get('error')!r}",
                )
                if isinstance(exc, urllib.error.HTTPError):
                    self.assertTrue(exc.fp.closed)

    def test_versions_error_types_404_500_network_timeout_unexpected(self):
        self._assert_error_cases(
            "https://plugins.gradle.org/plugin/org.liquibase.gradle",
            lambda: self.helper.get_plugin_versions("org.liquibase.gradle"),
        )

    def test_search_error_types(self):
        self._assert_error_cases(
            "https://plugins.gradle.org/search?term=liquibase",
            lambda: self.helper.search_plugins("liquibase"),
        )

    def test_find_gradle_files_excludes_ignored_dirs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            (root / "build.gradle.kts").write_text("", encoding="utf-8")
            (root / "app").mkdir()
            (root / "app" / "build.gradle").write_text("", encoding="utf-8")

            for ignored in (".git", ".gradle", "build", "node_modules"):
                ignored_dir = root / ignored
                ignored_dir.mkdir()
                (ignored_dir / "build.gradle").write_text("", encoding="utf-8")

            found = self.helper.find_gradle_files(tmpdir)

        rel_found = sorted(
            pathlib.Path(p).relative_to(tmpdir).as_posix() for p in found
        )
        self.assertEqual(rel_found, ["app/build.gradle", "build.gradle.kts"])

    def test_find_gradle_files_includes_settings_and_version_catalogs(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            root = pathlib.Path(tmpdir)
            (root / "build.gradle.kts").write_text("", encoding="utf-8")
            (root / "settings.gradle.kts").write_text("", encoding="utf-8")
            (root / "gradle").mkdir()
            (root / "gradle" / "libs.versions.toml").write_text("", encoding="utf-8")
            (root / "gradle" / "test.versions.toml").write_text("", encoding="utf-8")
            (root / "gradle" / "wrapper.properties").write_text("", encoding="utf-8")
            (root / "gradle" / "other.toml").write_text("", encoding="utf-8")
            (root / "sub").mkdir()
            (root / "sub" / "settings.gradle").write_text("", encoding="utf-8")

            ignored_dir = root / "build" / "gradle"
            ignored_dir.mkdir(parents=True)
            (ignored_dir / "libs.versions.toml").write_text("", encoding="utf-8")
            (root / "build" / "settings.gradle.kts").write_text("", encoding="utf-8")

            found = self.helper.find_gradle_files(tmpdir)

        rel_found = sorted(
            pathlib.Path(p).relative_to(tmpdir).as_posix() for p in found
        )
        self.assertEqual(
            rel_found,
            [
                "build.gradle.kts",
                "gradle/libs.versions.toml",
                "gradle/test.versions.toml",
                "settings.gradle.kts",
                "sub/settings.gradle",
            ],
        )

    def test_cli_exits_nonzero_on_failure_and_zero_on_success(self):
        with self.subTest("versions URLError"):
            stdout = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(
                        sys,
                        "argv",
                        ["gradle_plugin_helper.py", "versions", "org.liquibase.gradle"],
                    )
                )
                stack.enter_context(
                    patch.object(
                        self.helper,
                        "urlopen",
                        side_effect=urllib.error.URLError("Network is unreachable"),
                    )
                )
                stack.enter_context(redirect_stdout(stdout))
                with self.assertRaises(SystemExit) as ctx:
                    self.helper.main()

            self.assertEqual(ctx.exception.code, 1)
            payload = json.loads(stdout.getvalue())
            self.assertIs(payload["success"], False)
            self.assertEqual(payload.get("error_type"), "network")

        with self.subTest("no command"):
            stdout = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(sys, "argv", ["gradle_plugin_helper.py"])
                )
                stack.enter_context(redirect_stdout(stdout))
                with self.assertRaises(SystemExit) as ctx:
                    self.helper.main()

            self.assertEqual(ctx.exception.code, 1)
            payload = json.loads(stdout.getvalue())
            self.assertIs(payload["success"], False)
            self.assertEqual(payload["error_type"], "usage")

        with self.subTest("search missing term"):
            stdout = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(sys, "argv", ["gradle_plugin_helper.py", "search"])
                )
                stack.enter_context(redirect_stdout(stdout))
                with self.assertRaises(SystemExit) as ctx:
                    self.helper.main()

            self.assertEqual(ctx.exception.code, 1)
            payload = json.loads(stdout.getvalue())
            self.assertIs(payload["success"], False)
            self.assertEqual(payload["error_type"], "usage")

        with self.subTest("missing argument"):
            stdout = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(sys, "argv", ["gradle_plugin_helper.py", "versions"])
                )
                stack.enter_context(redirect_stdout(stdout))
                with self.assertRaises(SystemExit) as ctx:
                    self.helper.main()

            self.assertEqual(ctx.exception.code, 1)
            payload = json.loads(stdout.getvalue())
            self.assertIs(payload["success"], False)
            self.assertEqual(payload["error_type"], "usage")

        with self.subTest("unknown command"):
            stdout = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(sys, "argv", ["gradle_plugin_helper.py", "bogus"])
                )
                stack.enter_context(redirect_stdout(stdout))
                with self.assertRaises(SystemExit) as ctx:
                    self.helper.main()

            self.assertEqual(ctx.exception.code, 1)
            payload = json.loads(stdout.getvalue())
            self.assertIs(payload["success"], False)
            self.assertEqual(payload["error_type"], "usage")

        with self.subTest("find-files success"):
            with tempfile.TemporaryDirectory() as tmpdir:
                (pathlib.Path(tmpdir) / "build.gradle").write_text("", encoding="utf-8")
                stdout = io.StringIO()
                with ExitStack() as stack:
                    stack.enter_context(
                        patch.object(
                            sys,
                            "argv",
                            ["gradle_plugin_helper.py", "find-files", tmpdir],
                        )
                    )
                    stack.enter_context(redirect_stdout(stdout))
                    try:
                        self.helper.main()
                    except SystemExit as exc:
                        self.assertEqual(exc.code, 0)

                payload = json.loads(stdout.getvalue())
                self.assertIs(payload["success"], True)
                self.assertEqual(payload["count"], 1)


if __name__ == "__main__":
    unittest.main()
