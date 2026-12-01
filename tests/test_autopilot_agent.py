import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from tools.autopilot_agent import allowed, validate, validate_workspace_paths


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


if __name__ == "__main__":
    unittest.main()
