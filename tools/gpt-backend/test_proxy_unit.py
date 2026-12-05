import configparser
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
UNIT = ROOT / "tools/gpt-backend/claude-code-proxy.service"


def environment_lines(text):
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.lstrip().startswith(("#", ";"))
        and line.strip().startswith("Environment=")
    ]


class ClaudeCodeProxyUnitTest(unittest.TestCase):
    def setUp(self):
        self.service = UNIT.read_text()

    def test_unit_file_parses_with_service_section(self):
        parser = configparser.ConfigParser(strict=False, interpolation=None)
        parser.optionxform = str
        parser.read_string(self.service)
        self.assertIn("Service", parser.sections())
        self.assertIn("Unit", parser.sections())

    def test_service_keeps_loopback_and_sets_upstream_effort(self):
        self.assertIn("Environment=CCP_BIND_ADDRESS=127.0.0.1", self.service)
        self.assertIn("Environment=CCP_CODEX_EFFORT=high", self.service)

    def test_bind_address_is_loopback_only_active_line(self):
        binds = [line for line in environment_lines(self.service) if "CCP_BIND_ADDRESS" in line]
        self.assertEqual(binds, ["Environment=CCP_BIND_ADDRESS=127.0.0.1"])

    def test_no_wildcard_bind_anywhere(self):
        self.assertIsNone(re.search(r"0\.0\.0\.0|::(?!1)", self.service))
        self.assertNotIn("CCP_BIND_ADDRESS=0.0.0.0", self.service)

    def test_effort_is_high_and_set_once(self):
        efforts = [line for line in environment_lines(self.service) if "CCP_CODEX_EFFORT" in line]
        self.assertEqual(efforts, ["Environment=CCP_CODEX_EFFORT=high"])

    def test_environment_lines_are_in_service_section(self):
        service_part = self.service.split("[Service]", 1)[1].split("\n[", 1)[0]
        self.assertIn("Environment=CCP_BIND_ADDRESS=127.0.0.1", service_part)
        self.assertIn("Environment=CCP_CODEX_EFFORT=high", service_part)

    def test_exec_start_runs_proxy_serve(self):
        self.assertRegex(
            self.service,
            r"(?m)^ExecStart=%h/\.local/bin/claude-code-proxy serve\b",
        )


if __name__ == "__main__":
    unittest.main()
