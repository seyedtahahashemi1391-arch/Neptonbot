import unittest

from tools.autopilot_agent import allowed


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


if __name__ == "__main__":
    unittest.main()
