"""Regression tests for importing MCP without a console."""
import os
from pathlib import Path
import subprocess
import sys
import unittest
from unittest.mock import patch

SYSTEM = Path(__file__).resolve().parent
sys.path.insert(0, str(SYSTEM))
import ariadne_mcp


class McpStreamsTests(unittest.TestCase):
    def test_import_and_identity_without_standard_streams(self):
        script = """
import sys
sys.stdin = sys.stdout = sys.stderr = None
import ariadne_mcp
assert callable(ariadne_mcp.identity_system_prefix)
try:
    ariadne_mcp.configure_stdio()
except RuntimeError:
    pass
else:
    raise AssertionError("missing stdio must be reported at transport startup")
"""
        result = subprocess.run([sys.executable, "-B", "-c", script], cwd=SYSTEM,
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_stdio_configures_available_streams(self):
        from unittest.mock import Mock
        stdin, stdout = Mock(), Mock()
        with patch.object(sys, "stdin", stdin), patch.object(sys, "stdout", stdout):
            ariadne_mcp.configure_stdio()
        stdin.reconfigure.assert_called_once_with(encoding="utf-8")
        stdout.reconfigure.assert_called_once_with(encoding="utf-8")


if __name__ == "__main__":
    unittest.main()
