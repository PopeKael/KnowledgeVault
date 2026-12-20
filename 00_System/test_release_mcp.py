"""Exercise MCP against a synthetic vault without touching production data."""
import importlib.metadata
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

SYSTEM = Path(__file__).resolve().parent


def has_http_sdk():
    try:
        return importlib.metadata.version("mcp") == "2.0.0"
    except importlib.metadata.PackageNotFoundError:
        return False


class ReleaseMcpTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / "vault"
        self.env = {k: v for k, v in os.environ.items() if not k.startswith("ARIADNE_")}
        self.env.update(ARIADNE_VAULT_ROOT=str(self.vault), PYTHONDONTWRITEBYTECODE="1")
        subprocess.run([sys.executable, str(SYSTEM / "init_example.py"), str(self.vault)],
                       env=self.env, check=True, capture_output=True)

    def test_stdio_search(self):
        requests = [
            {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2024-11-05"}},
            {"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call",
             "params": {"name": "search_knowledge_chunks", "arguments": {"query": "basil watering"}}},
        ]
        result = subprocess.run([sys.executable, str(SYSTEM / "ariadne_mcp.py")],
                                input="".join(json.dumps(r) + "\n" for r in requests),
                                env=self.env, text=True, capture_output=True, check=True)
        replies = [json.loads(line) for line in result.stdout.splitlines()]
        self.assertIn("search_knowledge_chunks", [t["name"] for t in replies[1]["result"]["tools"]])
        search = json.loads(replies[2]["result"]["content"][0]["text"])
        self.assertGreater(search["match_count"], 0)

    @unittest.skipUnless(has_http_sdk(), "MCP 2.0.0 SDK not installed")
    def test_http_auth_and_tools(self):
        self.env["ARIADNE_MCP_BEARER_TOKEN"] = "synthetic-test-" + "x" * 40
        script = """
import os, sys
sys.path.insert(0, sys.argv[1])
from ariadne_mcp_http import build_app
from starlette.testclient import TestClient
with TestClient(build_app(), base_url="http://127.0.0.1:8790") as client:
    assert client.post("/mcp", json={}).status_code == 401
    headers = {"Authorization": "Bearer " + os.environ["ARIADNE_MCP_BEARER_TOKEN"],
               "Accept": "application/json, text/event-stream"}
    response = client.post("/mcp", headers=headers,
                           json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    assert response.status_code == 200, response.status_code
    assert any(t["name"] == "search_knowledge_chunks" for t in response.json()["result"]["tools"])
"""
        result = subprocess.run([sys.executable, "-c", script, str(SYSTEM)],
                                env=self.env, text=True, capture_output=True)
        self.assertEqual(result.returncode, 0, result.stderr)


if __name__ == "__main__":
    unittest.main()
