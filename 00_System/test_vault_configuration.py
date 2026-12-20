"""Regression tests for private configuration and separate vault roots."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

from init_vault import initialize_vault
from run_rebuild_pilot import load_domains
from knowledgevault_config import (DEFAULT_DOMAINS, DEFAULT_IDENTITY, identity_kernel_path,
                                   pilot_selection_names, retrieval_cases_path)

SYSTEM = Path(__file__).resolve().parent


class VaultConfigurationTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.vault = Path(self.temp.name) / "vault"
        self.env = patch.dict(os.environ, {}, clear=False)
        self.env.start()
        self.addCleanup(self.env.stop)
        os.environ.pop("ARIADNE_IDENTITY_KERNEL", None)

    def test_empty_vault_is_ready_and_refuses_overwrite(self):
        initialize_vault(self.vault)
        self.assertEqual(json.loads((self.vault / "00_System/library.json").read_text()), [])
        self.assertTrue(load_domains(self.vault))
        self.assertEqual(identity_kernel_path(self.vault), self.vault / "00_System/identity-kernel.md")
        with self.assertRaises(FileExistsError):
            initialize_vault(self.vault)

    def test_private_identity_and_vocabulary_take_precedence(self):
        initialize_vault(self.vault)
        private = self.vault / "00_System/identity-kernel.md"
        private.write_text("id: test-person\nversion: 2.0\n## Runtime injection block\nPrivate test guidance.\n"
                           "## Change control\n", encoding="utf-8")
        (self.vault / "00_System/DomainVocabulary.json").write_text(
            json.dumps({"domains": [{"name": "Local test domain"}]}), encoding="utf-8")
        self.assertEqual(load_domains(self.vault), ["Local test domain"])
        env = {**os.environ, "ARIADNE_VAULT_ROOT": str(self.vault), "PYTHONDONTWRITEBYTECODE": "1"}
        code = ("import sys; sys.path.insert(0, sys.argv[1]); import ariadne_mcp as m; "
                "text, meta = m.identity_kernel_runtime(); "
                "assert meta['id'] == 'test-person' and meta['version'] == '2.0'; "
                "assert 'Private test guidance' in text")
        subprocess.run([sys.executable, "-B", "-c", code, str(SYSTEM)], env=env, check=True)

    def test_legacy_identity_and_explicit_override(self):
        self.vault.mkdir()
        legacy = self.vault / "Ariadne Identity Kernel v1.0.0.md"
        legacy.write_text("legacy", encoding="utf-8")
        self.assertEqual(identity_kernel_path(self.vault), legacy)
        override = self.vault / "custom.md"
        override.write_text("custom", encoding="utf-8")
        with patch.dict(os.environ, {"ARIADNE_IDENTITY_KERNEL": "custom.md"}):
            self.assertEqual(identity_kernel_path(self.vault), override)
        with patch.dict(os.environ, {"ARIADNE_IDENTITY_KERNEL": "missing.md"}):
            with self.assertRaises(FileNotFoundError):
                identity_kernel_path(self.vault)

    def test_optional_private_pilot_selection(self):
        initialize_vault(self.vault)
        self.assertEqual(pilot_selection_names(self.vault), set())
        path = self.vault / "00_System/pilot-selection.json"
        path.write_text(json.dumps({"post_snapshot_names": ["sample.md"]}), encoding="utf-8")
        self.assertEqual(pilot_selection_names(self.vault), {"sample.md"})
        path.write_text(json.dumps({"post_snapshot_names": ["../outside.md"]}), encoding="utf-8")
        with self.assertRaises(ValueError):
            pilot_selection_names(self.vault)

    def test_framework_defaults_available_for_existing_vault(self):
        self.vault.mkdir()
        self.assertEqual(identity_kernel_path(self.vault), DEFAULT_IDENTITY)
        self.assertTrue(DEFAULT_DOMAINS.is_file())
        self.assertTrue(load_domains(self.vault))

    def test_private_retrieval_cases_override_examples(self):
        initialize_vault(self.vault)
        local = self.vault / "00_System/evaluation/retrieval_cases.json"
        local.parent.mkdir()
        local.write_text('{"version": 1, "cases": []}', encoding="utf-8")
        self.assertEqual(retrieval_cases_path(self.vault), local)


if __name__ == "__main__":
    unittest.main()
