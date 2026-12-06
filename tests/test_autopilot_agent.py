import json
import tempfile
import unittest
import urllib.error
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from tools import autopilot_agent
from tools.autopilot_agent import PatchApplyError, allowed, ask, request_valid_patch, validate, validate_workspace_paths


class AutoPilotPathAllowlistTests(unittest.TestCase):
    def test_allows_only_intended_python_sources(self):
        self.assertTrue(allowed("bot.py"))
        self.assertTrue(allowed("platform_soroush.py"))
        self.assertTrue(allowed("tests/test_runtime.py"))

    def test_rejects_workflows_dependencies_and_configuration(self):
        self.assertFalse(allowed(".github/workflows/autopilot.yml"))
        self.assertFalse(allowed("requirements.txt"))
        self.assertFalse(allowed("AUTOPILOT.md"))

    def test_rejects_traversal_and_absolute_paths(self):
        self.assertFalse(allowed("tests/../../.github/workflows/pwn.yml"))
        self.assertFalse(allowed("/tmp/pwn.py"))
        self.assertFalse(allowed("tests\\..\\bot.py"))

    @patch("tools.autopilot_agent.subprocess.run", return_value=SimpleNamespace(returncode=0))
    def test_accepts_valid_allowlisted_patch(self, _run):
        patch_text = (
            "diff --git a/bot.py b/bot.py\n"
            "--- a/bot.py\n"
            "+++ b/bot.py\n"
            "@@ -1 +1 @@\n-old\n+new\n"
        )
        validate(patch_text)

    def test_rejects_destination_hidden_in_patch_headers(self):
        patch_text = (
            "diff --git a/bot.py b/bot.py\n"
            "--- a/bot.py\n"
            "+++ b/.github/workflows/pwn.yml\n"
            "@@ -1 +1 @@\n-old\n+new\n"
        )
        with self.assertRaises(RuntimeError):
            validate(patch_text)

    def test_workspace_validation_accepts_regular_allowlisted_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "tests").mkdir()
            (root / "tests" / "test_ok.py").write_text("pass", encoding="utf-8")
            validate_workspace_paths(["tests/test_ok.py"], root=root)

    def test_workspace_validation_rejects_symlink_target(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.py"
            outside.write_text("pass", encoding="utf-8")
            (root / "tests").mkdir()
            (root / "tests" / "test_link.py").symlink_to(outside)
            with self.assertRaises(RuntimeError):
                validate_workspace_paths(["tests/test_link.py"], root=root)

    def test_rejects_rename_even_when_both_paths_are_allowed(self):
        patch_text = (
            "diff --git a/bot.py b/tests/test_new.py\n"
            "--- a/bot.py\n"
            "+++ b/tests/test_new.py\n"
            "@@ -1 +1 @@\n-old\n+new\n"
        )
        with self.assertRaises(RuntimeError):
            validate(patch_text)


class AutoPilotPatchRepairTests(unittest.TestCase):
    @patch("tools.autopilot_agent.validate")
    @patch("tools.autopilot_agent.ask")
    def test_retries_once_only_for_patch_context_failure(self, mocked_ask, mocked_validate):
        mocked_ask.side_effect = [
            {"summary": "First attempt", "patch": "diff --git a/bot.py b/bot.py"},
            {"summary": "Repaired patch", "patch": "diff --git a/bot.py b/bot.py"},
        ]
        mocked_validate.side_effect = [PatchApplyError("hunk context mismatch"), None]

        result = request_valid_patch("task policy", "exact source")

        self.assertEqual(result["summary"], "Repaired patch")
        self.assertEqual(mocked_ask.call_count, 2)
        repair_prompt = mocked_ask.call_args.args[0]
        self.assertIn("one attempt only", repair_prompt)
        self.assertIn("hunk context mismatch", repair_prompt)
        mocked_validate.assert_has_calls([
            unittest.mock.call("diff --git a/bot.py b/bot.py"),
            unittest.mock.call("diff --git a/bot.py b/bot.py"),
        ])

    @patch("tools.autopilot_agent.validate", side_effect=RuntimeError("prohibited path"))
    @patch("tools.autopilot_agent.ask", return_value={
        "summary": "Unsafe attempt", "patch": "diff --git a/.github/x b/.github/x"
    })
    def test_does_not_retry_policy_validation_failures(self, mocked_ask, _mocked_validate):
        with self.assertRaisesRegex(RuntimeError, "prohibited path"):
            request_valid_patch("task policy", "exact source")
        mocked_ask.assert_called_once()


class AutoPilotCloudflareRequestTests(unittest.TestCase):
    def setUp(self):
        self.account = patch.object(autopilot_agent, "ACCOUNT", "test-account")
        self.token = patch.object(autopilot_agent, "TOKEN", "test-token")
        self.account.start()
        self.token.start()
        self.addCleanup(self.account.stop)
        self.addCleanup(self.token.stop)

    @patch("tools.autopilot_agent.urllib.request.urlopen")
    def test_request_uses_bounded_json_mode_without_thinking(self, urlopen):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps({
            "choices": [{"message": {"content": json.dumps({
                "summary": "Add a focused test",
                "patch": ""
            })}}]
        }).encode("utf-8")
        urlopen.return_value = response

        result = ask("Improve tests", "source context")

        request = urlopen.call_args.args[0]
        payload = json.loads(request.data.decode("utf-8"))
        self.assertEqual(result["summary"], "Add a focused test")
        self.assertEqual(payload["max_completion_tokens"], 2500)
        self.assertEqual(payload["chat_template_kwargs"], {"enable_thinking": False})
        self.assertEqual(payload["response_format"], {"type": "json_object"})
        self.assertEqual(payload["temperature"], 0.0)
        self.assertEqual(request.get_header("Authorization"), "Bearer test-token")
        self.assertEqual(urlopen.call_args.kwargs["timeout"], 180)

    @patch("tools.autopilot_agent.urllib.request.urlopen", side_effect=TimeoutError())
    def test_timeout_has_actionable_error(self, _urlopen):
        with self.assertRaisesRegex(RuntimeError, "timed out after 180 seconds"):
            ask("Improve tests", "source context")

    @patch("tools.autopilot_agent.urllib.request.urlopen")
    def test_http_error_reports_status_without_leaking_response(self, urlopen):
        urlopen.side_effect = urllib.error.HTTPError(
            "https://example.invalid", 401, "Unauthorized", hdrs=None, fp=None
        )
        with self.assertRaisesRegex(RuntimeError, "HTTP 401"):
            ask("Improve tests", "source context")

    @patch("tools.autopilot_agent.urllib.request.urlopen")
    def test_invalid_content_reports_only_sanitized_shape(self, urlopen):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps({
            "id": "secret-response-id",
            "choices": [{"message": {"content": None}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 12, "completion_tokens": 3},
        }).encode("utf-8")
        urlopen.return_value = response

        with self.assertRaisesRegex(RuntimeError, "content_type.*NoneType") as caught:
            ask("Improve tests", "source context")

        message = str(caught.exception)
        self.assertIn('"choices_count": 1', message)
        self.assertIn('"finish_reason": "stop"', message)
        self.assertNotIn("secret-response-id", message)
        self.assertNotIn("prompt_tokens", message)
        self.assertNotIn("usage_keys", message)
        self.assertNotIn("source context", message)

    @patch("tools.autopilot_agent.urllib.request.urlopen")
    def test_missing_choices_reports_response_shape(self, urlopen):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = json.dumps({"result": {"status": "ok"}}).encode("utf-8")
        urlopen.return_value = response

        with self.assertRaisesRegex(RuntimeError, "choices_type.*NoneType"):
            ask("Improve tests", "source context")

    @patch("tools.autopilot_agent.urllib.request.urlopen")
    def test_invalid_outer_json_has_specific_error(self, urlopen):
        response = MagicMock()
        response.__enter__.return_value = response
        response.read.return_value = b"not-json"
        urlopen.return_value = response
        with self.assertRaisesRegex(RuntimeError, "non-JSON response"):
            ask("Improve tests", "source context")


class AutoPilotContextSafetyTests(unittest.TestCase):
    def test_context_prioritizes_complete_bot_test_and_never_truncates_files(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "tests").mkdir()
            (root / "tests" / "test_bot.py").write_text("COMPLETE_TEST_SOURCE\\n", encoding="utf-8")
            (root / "bot.py").write_text("BOT_SOURCE_MUST_NOT_BE_PARTIAL\\n", encoding="utf-8")

            with patch("tools.autopilot_agent.ROOT", root), patch(
                "tools.autopilot_agent.MAX_CONTEXT", 60
            ):
                source = autopilot_agent.context()

            self.assertIn("===== tests/test_bot.py =====", source)
            self.assertIn("COMPLETE_TEST_SOURCE", source)
            self.assertNotIn("BOT_SOURCE_MUST_NOT_BE_PARTIAL", source)

    @patch("tools.autopilot_agent.validate", side_effect=PatchApplyError("context mismatch"))
    @patch("tools.autopilot_agent.ask", side_effect=[
        {"summary": "unsafe patch", "patch": "diff --git invalid"},
        {"summary": "still unsafe", "patch": "diff --git invalid"},
    ])
    @patch("builtins.print")
    def test_invalid_patch_after_single_repair_is_skipped_safely(
        self, _print, mocked_ask, _mocked_validate
    ):
        result = request_valid_patch("task policy", "complete source")

        self.assertEqual(result["patch"], "")
        self.assertEqual(mocked_ask.call_count, 2)


if __name__ == "__main__":
    unittest.main()
