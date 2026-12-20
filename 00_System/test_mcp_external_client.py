"""Exercise the public MCP SDK against isolated synthetic vaults."""
import asyncio
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import urllib.error
import urllib.request

try:
    import httpx2
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client
    from mcp.client.streamable_http import streamable_http_client
    HAS_SDK = True
except ImportError:
    HAS_SDK = False

SYSTEM = Path(__file__).resolve().parent


@unittest.skipUnless(HAS_SDK, "Install requirements-mcp.txt for MCP client tests")
class ExternalMcpClientTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / "vault"
        subprocess.run([sys.executable, "-B", str(SYSTEM / "init_example.py"), str(self.vault)],
                       check=True, capture_output=True)
        self.env = {**os.environ, "ARIADNE_VAULT_ROOT": str(self.vault)}

    async def check_tools(self, streams):
        async with ClientSession(*streams[:2]) as session:
            await session.initialize()
            tools = await session.list_tools()
            self.assertIn("search_knowledge_chunks", {tool.name for tool in tools.tools})
            result = await session.call_tool("search_knowledge_chunks", {"query": "basil watering"})
            self.assertFalse(result.is_error)
            self.assertIn("basil", str(result.content).lower())

    def test_stdio(self):
        async def run():
            params = StdioServerParameters(command=sys.executable,
                args=["-B", str(SYSTEM / "ariadne_mcp.py")], env=self.env)
            async with stdio_client(params) as streams:
                await self.check_tools(streams)
        asyncio.run(run())

    def test_http(self):
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        token = secrets.token_urlsafe(32)
        env = {**self.env, "ARIADNE_MCP_HOST": "127.0.0.1", "ARIADNE_MCP_PORT": str(port),
               "ARIADNE_MCP_BEARER_TOKEN": token}
        proc = subprocess.Popen([sys.executable, "-B", str(SYSTEM / "ariadne_mcp_http.py")],
                                env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        try:
            url = f"http://127.0.0.1:{port}/mcp"
            for _ in range(150):
                if proc.poll() is not None:
                    self.fail("HTTP MCP server exited before readiness")
                try:
                    urllib.request.urlopen(url, timeout=1)
                except urllib.error.HTTPError as exc:
                    if exc.code == 401:
                        break
                    raise
                except OSError:
                    time.sleep(0.2)
            else:
                self.fail("HTTP MCP server did not become ready")

            async def run():
                async with httpx2.AsyncClient(headers={"Authorization": "Bearer " + token}) as client:
                    async with streamable_http_client(url, http_client=client) as streams:
                        await self.check_tools(streams)
            asyncio.run(run())
        finally:
            proc.terminate()
            proc.wait(timeout=15)


if __name__ == "__main__":
    unittest.main()
