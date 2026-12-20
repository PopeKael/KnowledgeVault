"""Offline checks for staged Vault model admission."""
import os
import unittest
from contextlib import nullcontext
from unittest.mock import patch

import ariadne_embeddings as embeddings


class VaultResourceLifecycleTests(unittest.TestCase):
    def test_legacy_core_keeps_cpu_embedding_profile(self):
        with patch.dict(os.environ, {"ARIADNE_VAULT_HOST_STAGED_EMBED": "0"}), \
             patch.object(embeddings, "host_inference_lease") as lease:
            self.assertEqual(embeddings._embed_options("nomic-embed-text")["num_gpu"], 0)
            with embeddings._embed_lease("nomic-embed-text", "http://127.0.0.1:11434"):
                pass
            lease.assert_not_called()

    def test_staged_core_requires_host_gpu_admission(self):
        with patch.dict(os.environ, {"ARIADNE_VAULT_HOST_STAGED_EMBED": "1"}), \
             patch.object(embeddings, "host_inference_lease", return_value=nullcontext()) as lease:
            self.assertNotIn("num_gpu", embeddings._embed_options("nomic-embed-text"))
            with embeddings._embed_lease("nomic-embed-text", "http://127.0.0.1:11434"):
                pass
            lease.assert_called_once_with("nomic-embed-text", "http://127.0.0.1:11434",
                                          context_length=embeddings.EMBED_CONTEXT_TOKENS,
                                          allow_calibration=False)


if __name__ == "__main__":
    unittest.main()
