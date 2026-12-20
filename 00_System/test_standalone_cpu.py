import os
import unittest
from pathlib import Path
from unittest.mock import patch

from ariadne_embeddings import _embed_options, host_inference_lease, standalone_cpu


class StandaloneCpuTests(unittest.TestCase):
    def test_explicit_mode_and_loopback_only(self):
        with patch.dict(os.environ, {"KNOWLEDGEVAULT_STANDALONE_CPU": "1"}, clear=True):
            self.assertTrue(standalone_cpu("http://127.0.0.1:11434"))
            self.assertTrue(standalone_cpu("http://[::1]:11434"))
            self.assertEqual(_embed_options("any-model")["num_gpu"], 0)
            with host_inference_lease("test", "http://localhost:11434"):
                pass
            for url in ("http://localhost.example", "http://127.0.0.1.example", "https://example.org",
                        "http://user@localhost", "http://localhost/path"):
                with self.assertRaises(RuntimeError):
                    standalone_cpu(url)

    def test_host_configuration_conflicts(self):
        for name in ("ARIADNE_CONTROL_PLANE", "ARIADNE_VAULT_HOST_STAGED_EMBED"):
            with patch.dict(os.environ, {"KNOWLEDGEVAULT_STANDALONE_CPU": "1", name: "1"}, clear=True):
                with self.assertRaises(RuntimeError):
                    standalone_cpu()

    def test_default_does_not_enable_standalone(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(standalone_cpu())


if __name__ == "__main__":
    unittest.main()
