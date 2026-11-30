import http.client
import importlib.util
import io
import json
import pathlib
import ssl
import sys
import unittest
import urllib.error
from contextlib import ExitStack, redirect_stdout
from unittest.mock import MagicMock, patch

HELPER_PATH = (
    pathlib.Path(__file__).resolve().parent.parent
    / "skills"
    / "google-maven-updater"
    / "scripts"
    / "google_maven_helper.py"
)


def load_helper():
    spec = importlib.util.spec_from_file_location("google_maven_helper", HELPER_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def make_urlopen_response(body: bytes):
    response = MagicMock()
    response.__enter__.return_value = response
    response.__exit__.return_value = False
    response.read.return_value = body
    return response


class TestGoogleMavenHelper(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.helper = load_helper()

    def test_groups_success(self):
        xml_body = b"<metadata><androidx.core/><com.google.android.material/></metadata>"
        with patch.object(
            self.helper.urllib.request,
            "urlopen",
            return_value=make_urlopen_response(xml_body),
        ):
            result = self.helper.get_all_groups()

        self.assertIsInstance(result, dict)
        self.assertIs(result["success"], True)
        self.assertEqual(result["total"], 2)
        self.assertEqual(
            result["groups"], ["androidx.core", "com.google.android.material"]
        )

    def test_groups_network_error_not_swallowed(self):
        with patch.object(
            self.helper.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("Temporary failure in name resolution"),
        ):
            result = self.helper.get_all_groups()

        self.assertIsInstance(result, dict)
        self.assertIs(result["success"], False)
        self.assertEqual(result["error_type"], "network")
        self.assertIn("Network error", result["error"])

    def test_groups_http_404_and_http_exception(self):
        with self.subTest("master-index 404"):
            err_404 = urllib.error.HTTPError(
                "https://dl.google.com/dl/android/maven2/master-index.xml",
                404,
                "Not Found",
                {},
                io.BytesIO(b""),
            )
            with patch.object(
                self.helper.urllib.request, "urlopen", side_effect=err_404
            ):
                result = self.helper.get_all_groups()

            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "not_found")
            self.assertTrue(err_404.fp.closed)

        with self.subTest("http.client.IncompleteRead"):
            with patch.object(
                self.helper.urllib.request,
                "urlopen",
                side_effect=http.client.IncompleteRead(b"partial"),
            ):
                result = self.helper.get_all_groups()

            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "network")
            self.assertIn("Network error", result["error"])

    def test_search_success(self):
        xml_body = b"<metadata><androidx.core/><androidx.compose.ui/><com.google.android.material/></metadata>"
        with patch.object(
            self.helper.urllib.request,
            "urlopen",
            return_value=make_urlopen_response(xml_body),
        ):
            result = self.helper.search_groups("Compose")

        self.assertIs(result["success"], True)
        self.assertEqual(result["term"], "Compose")
        self.assertEqual(result["total"], 1)
        self.assertEqual(result["groups"], ["androidx.compose.ui"])

    def test_search_propagates_timeout_and_parse_errors(self):
        with self.subTest("timeout"):
            with patch.object(
                self.helper.urllib.request,
                "urlopen",
                side_effect=TimeoutError("timed out"),
            ):
                result = self.helper.search_groups("compose")

            self.assertIsInstance(result, dict)
            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "network")

        with self.subTest("parse"):
            with patch.object(
                self.helper.urllib.request,
                "urlopen",
                return_value=make_urlopen_response(b"<html>not xml"),
            ):
                result = self.helper.search_groups("compose")

            self.assertIsInstance(result, dict)
            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "parse")

    def test_artifacts_http_404_vs_503(self):
        with self.subTest("http 404"):
            err_404 = urllib.error.HTTPError(
                "https://dl.google.com/dl/android/maven2/no/such/group/group-index.xml",
                404,
                "Not Found",
                {},
                io.BytesIO(b""),
            )
            with patch.object(
                self.helper.urllib.request, "urlopen", side_effect=err_404
            ):
                result = self.helper.get_group_artifacts("no.such.group")

            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "not_found")
            self.assertIn("Group not found", result["error"])
            self.assertTrue(err_404.fp.closed)

        with self.subTest("http 503"):
            err_503 = urllib.error.HTTPError(
                "https://dl.google.com/dl/android/maven2/androidx/core/group-index.xml",
                503,
                "Service Unavailable",
                {},
                io.BytesIO(b""),
            )
            with patch.object(
                self.helper.urllib.request, "urlopen", side_effect=err_503
            ):
                result = self.helper.get_group_artifacts("androidx.core")

            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "http")
            self.assertIn("503", result["error"])
            self.assertTrue(err_503.fp.closed)

    def test_artifacts_network_error_does_not_report_group_not_found(self):
        with patch.object(
            self.helper.urllib.request,
            "urlopen",
            side_effect=urllib.error.URLError("Network is unreachable"),
        ):
            result = self.helper.get_group_artifacts("androidx.core")

        self.assertIs(result["success"], False)
        self.assertEqual(result["error_type"], "network")
        self.assertNotIn("Group not found", result["error"])

    def test_latest_and_versions_sorting_and_prerelease_filtering(self):
        xml_body = (
            b"<androidx.core>"
            b'<core-ktx versions="1.9.0,1.10.0,1.11.0-alpha01,1.10.1"/>'
            b"</androidx.core>"
        )
        with patch.object(
            self.helper.urllib.request,
            "urlopen",
            side_effect=lambda *args, **kwargs: make_urlopen_response(xml_body),
        ):
            latest_stable = self.helper.get_latest_version(
                "androidx.core", "core-ktx", stable_only=True
            )
            latest_any = self.helper.get_latest_version(
                "androidx.core", "core-ktx", stable_only=False
            )
            versions_res = self.helper.get_artifact_versions(
                "androidx.core", "core-ktx"
            )
            missing_latest = self.helper.get_latest_version(
                "androidx.core", "nonexistent"
            )
            missing_versions = self.helper.get_artifact_versions(
                "androidx.core", "nonexistent"
            )

        self.assertIs(latest_stable["success"], True)
        self.assertEqual(latest_stable["latest_version"], "1.10.1")

        self.assertIs(latest_any["success"], True)
        self.assertEqual(latest_any["latest_version"], "1.11.0-alpha01")

        self.assertIs(versions_res["success"], True)
        self.assertEqual(versions_res["latest_stable"], "1.10.1")
        self.assertEqual(versions_res["latest_any"], "1.11.0-alpha01")

        self.assertIs(missing_latest["success"], False)
        self.assertEqual(missing_latest["error_type"], "not_found")

        self.assertIs(missing_versions["success"], False)
        self.assertEqual(missing_versions["error_type"], "not_found")

    def test_latest_empty_versions_returns_not_found(self):
        xml_body = b'<androidx.core><core-ktx versions=""/></androidx.core>'
        with patch.object(
            self.helper.urllib.request,
            "urlopen",
            return_value=make_urlopen_response(xml_body),
        ):
            result = self.helper.get_latest_version("androidx.core", "core-ktx")

        self.assertIs(result["success"], False)
        self.assertEqual(result["error_type"], "not_found")
        self.assertIn("No versions found", result["error"])

    def test_html_proxy_response_returns_parse_error(self):
        html_body = b"<html><head></head><body><p>Proxy unavailable</p></body></html>"
        cases = (
            ("get_all_groups", lambda: self.helper.get_all_groups()),
            ("search_groups", lambda: self.helper.search_groups("compose")),
            ("get_group_artifacts", lambda: self.helper.get_group_artifacts("androidx.core")),
            (
                "get_latest_version",
                lambda: self.helper.get_latest_version("androidx.core", "core-ktx"),
            ),
        )
        for label, call_fn in cases:
            with self.subTest(call=label):
                with patch.object(
                    self.helper.urllib.request,
                    "urlopen",
                    return_value=make_urlopen_response(html_body),
                ):
                    result = call_fn()

                self.assertIs(result["success"], False)
                self.assertEqual(result["error_type"], "parse")

    def test_group_url_quoting_and_error_classification(self):
        with self.subTest("group with space is percent-encoded"):
            err_404 = urllib.error.HTTPError(
                "https://dl.google.com/dl/android/maven2/androidx%20core/group-index.xml",
                404,
                "Not Found",
                {},
                io.BytesIO(b""),
            )
            with patch.object(
                self.helper.urllib.request, "urlopen", side_effect=err_404
            ) as mock_urlopen:
                self.helper.get_group_artifacts("androidx core")

            mock_urlopen.assert_called_once()
            requested_url = mock_urlopen.call_args[0][0]
            self.assertIn("androidx%20core", requested_url)
            self.assertTrue(err_404.fp.closed)

        with self.subTest("group with non-ASCII character is percent-encoded"):
            err_404 = urllib.error.HTTPError(
                "https://dl.google.com/dl/android/maven2/androidx/c%D0%BEre/group-index.xml",
                404,
                "Not Found",
                {},
                io.BytesIO(b""),
            )
            with patch.object(
                self.helper.urllib.request, "urlopen", side_effect=err_404
            ) as mock_urlopen:
                self.helper.get_group_artifacts("androidx.c\u043ere")

            mock_urlopen.assert_called_once()
            requested_url = mock_urlopen.call_args[0][0]
            self.assertTrue(requested_url.isascii())
            self.assertIn("androidx/c%D0%BEre", requested_url)
            self.assertTrue(err_404.fp.closed)

        with self.subTest("InvalidURL classified as unexpected"):
            with patch.object(
                self.helper.urllib.request,
                "urlopen",
                side_effect=http.client.InvalidURL("bad"),
            ):
                result = self.helper.get_all_groups()

            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "unexpected")

        with self.subTest("ValueError classified as unexpected"):
            with patch.object(
                self.helper.urllib.request,
                "urlopen",
                side_effect=ValueError("boom"),
            ):
                result = self.helper.get_all_groups()

            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "unexpected")

        with self.subTest("unknown XML encoding classified as parse"):
            xml_body = b'<?xml version="1.0" encoding="bogus-enc"?><metadata/>'
            with patch.object(
                self.helper.urllib.request,
                "urlopen",
                return_value=make_urlopen_response(xml_body),
            ):
                result = self.helper.get_all_groups()

            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "parse")

        with self.subTest("SSLError preserves message without None"):
            with patch.object(
                self.helper.urllib.request,
                "urlopen",
                side_effect=ssl.SSLError("record layer failure"),
            ):
                result = self.helper.get_all_groups()

            self.assertIs(result["success"], False)
            self.assertEqual(result["error_type"], "network")
            self.assertIn("record layer failure", result["error"])
            self.assertNotIn("None", result["error"])

    def test_cli_exits_nonzero_on_failure_and_zero_on_success(self):
        with self.subTest("latest network failure"):
            stdout = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(
                        sys,
                        "argv",
                        [
                            "google_maven_helper.py",
                            "latest",
                            "androidx.core",
                            "core-ktx",
                        ],
                    )
                )
                stack.enter_context(
                    patch.object(
                        self.helper.urllib.request,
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
            self.assertEqual(payload["error_type"], "network")

        with self.subTest("latest success"):
            xml_body = (
                b"<androidx.core>"
                b'<core-ktx versions="1.9.0,1.10.1"/>'
                b"</androidx.core>"
            )
            stdout = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(
                        sys,
                        "argv",
                        [
                            "google_maven_helper.py",
                            "latest",
                            "androidx.core",
                            "core-ktx",
                        ],
                    )
                )
                stack.enter_context(
                    patch.object(
                        self.helper.urllib.request,
                        "urlopen",
                        return_value=make_urlopen_response(xml_body),
                    )
                )
                stack.enter_context(redirect_stdout(stdout))
                try:
                    self.helper.main()
                except SystemExit as exc:
                    self.assertEqual(exc.code, 0)

            payload = json.loads(stdout.getvalue())
            self.assertIs(payload["success"], True)
            self.assertEqual(payload["latest_version"], "1.10.1")

        with self.subTest("latest --include-prerelease success"):
            xml_body = (
                b"<androidx.core>"
                b'<core-ktx versions="1.9.0,1.10.1,1.11.0-alpha01"/>'
                b"</androidx.core>"
            )
            stdout = io.StringIO()
            with ExitStack() as stack:
                stack.enter_context(
                    patch.object(
                        sys,
                        "argv",
                        [
                            "google_maven_helper.py",
                            "latest",
                            "androidx.core",
                            "core-ktx",
                            "--include-prerelease",
                        ],
                    )
                )
                stack.enter_context(
                    patch.object(
                        self.helper.urllib.request,
                        "urlopen",
                        return_value=make_urlopen_response(xml_body),
                    )
                )
                stack.enter_context(redirect_stdout(stdout))
                try:
                    self.helper.main()
                except SystemExit as exc:
                    self.assertEqual(exc.code, 0)

            payload = json.loads(stdout.getvalue())
            self.assertIs(payload["success"], True)
            self.assertIs(payload["stable_only"], False)
            self.assertEqual(payload["latest_version"], "1.11.0-alpha01")

        usage_error_cases = (
            ("no command", ["google_maven_helper.py"], "No command provided"),
            ("search missing term", ["google_maven_helper.py", "search"], "Search term required"),
            ("artifacts missing group", ["google_maven_helper.py", "artifacts"], "Group name required"),
            ("versions missing args", ["google_maven_helper.py", "versions"], "Group and artifact required"),
            ("versions missing artifact", ["google_maven_helper.py", "versions", "androidx.core"], "Group and artifact required"),
            ("latest missing args", ["google_maven_helper.py", "latest"], "Group and artifact required"),
            ("latest missing artifact", ["google_maven_helper.py", "latest", "androidx.core"], "Group and artifact required"),
            ("unknown command", ["google_maven_helper.py", "bogus"], "Unknown command: bogus"),
        )
        for label, argv, expected_error in usage_error_cases:
            with self.subTest(usage=label):
                stdout = io.StringIO()
                with ExitStack() as stack:
                    stack.enter_context(patch.object(sys, "argv", argv))
                    stack.enter_context(redirect_stdout(stdout))
                    with self.assertRaises(SystemExit) as ctx:
                        self.helper.main()

                self.assertEqual(ctx.exception.code, 1)
                payload = json.loads(stdout.getvalue())
                self.assertIs(payload["success"], False)
                self.assertEqual(payload["error_type"], "usage")
                self.assertEqual(payload["error"], expected_error)
                if label == "no command":
                    self.assertIn("usage", payload)

        for argv in (
            ["google_maven_helper.py", "groups"],
            ["google_maven_helper.py", "search", "compose"],
            ["google_maven_helper.py", "artifacts", "androidx.core"],
            ["google_maven_helper.py", "versions", "androidx.core", "core-ktx"],
        ):
            with self.subTest(command=argv[1]):
                stdout = io.StringIO()
                with ExitStack() as stack:
                    stack.enter_context(patch.object(sys, "argv", argv))
                    stack.enter_context(
                        patch.object(
                            self.helper.urllib.request,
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
                self.assertEqual(payload["error_type"], "network")


if __name__ == "__main__":
    unittest.main()
