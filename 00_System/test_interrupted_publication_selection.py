"""Recovery selection after source movement and before index publication."""
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import daily_rebuild_ingest as ingest


class InterruptedPublicationTests(unittest.TestCase):
    def test_only_intact_unpublished_relocated_sources_resume(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            source = root / "Processed/source.md"
            source.parent.mkdir()
            source.write_text("Original source revision.\n", encoding="utf-8")
            digest = ingest.content_hash(source.read_text(encoding="utf-8"))
            manifest = {"records": [{"stable_source_id": "url:one",
                                      "relative_path": "Inbox/source.md",
                                      "canonical_content_sha256": digest}]}
            (run / "source-manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
            state = {"run_status": "processing", "integration_complete": True,
                     "completed": {"url:one": {}},
                     "integrated_paths": {"url:one": "Processed/source.md"}}
            states = [(run / "state.json", state)]
            with patch.object(ingest, "daily_states", return_value=states), \
                 patch.object(ingest, "inbox_manifest", return_value={"records": []}):
                self.assertIsNone(ingest.matching_unfinished_run(root))
                (run / "publication/00_System").mkdir(parents=True)
                (run / "publication/00_System/library.json").write_text("[]", encoding="utf-8")
                (run / "publication-manifest.json").write_text("{}", encoding="utf-8")
                self.assertEqual(ingest.matching_unfinished_run(root), run)
                source.write_text("Changed source revision.\n", encoding="utf-8")
                self.assertIsNone(ingest.matching_unfinished_run(root))
                source.write_text("Original source revision.\n", encoding="utf-8")
                state["publication_complete"] = True
                self.assertIsNone(ingest.matching_unfinished_run(root))
                state.pop("publication_complete")
                (run / "completion-report.json").write_text("{}", encoding="utf-8")
                self.assertIsNone(ingest.matching_unfinished_run(root))

    def test_unrelated_inbox_and_external_paths_are_not_resumed(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "run"
            run.mkdir()
            (run / "publication/00_System").mkdir(parents=True)
            (run / "publication/00_System/library.json").write_text("[]", encoding="utf-8")
            (run / "publication-manifest.json").write_text("{}", encoding="utf-8")
            (run / "source-manifest.json").write_text(json.dumps({"records": [
                {"stable_source_id": "url:one", "canonical_content_sha256": "hash"}]}), encoding="utf-8")
            state = {"run_status": "processing", "integration_complete": True,
                     "completed": {"url:one": {}}, "integrated_paths": {"url:one": "../outside.md"}}
            with patch.object(ingest, "daily_states", return_value=[(run / "state.json", state)]):
                with patch.object(ingest, "inbox_manifest", return_value={"records": [{"stable_source_id": "other"}]}):
                    self.assertIsNone(ingest.matching_unfinished_run(root))
                with patch.object(ingest, "inbox_manifest", return_value={"records": []}):
                    self.assertIsNone(ingest.matching_unfinished_run(root))


if __name__ == "__main__":
    unittest.main()
