import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import daily_rebuild_ingest as ingest


class ResumeSelectionTests(unittest.TestCase):
    def test_published_and_unrelated_checkpoints_do_not_hide_new_inbox(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            run = root / "old"
            run.mkdir()
            (run / "source-manifest.json").write_text(json.dumps({"records": [{"stable_source_id": "old"}]}))
            state = {"run_status": "processing", "completed": {}}
            with patch.object(ingest, "inbox_manifest", return_value={"records": [{"stable_source_id": "new"}]}), \
                 patch.object(ingest, "daily_states", return_value=[(run / "state.json", state)]):
                self.assertIsNone(ingest.matching_unfinished_run(root))
            with patch.object(ingest, "inbox_manifest", return_value={"records": [{"stable_source_id": "old"}]}), \
                 patch.object(ingest, "daily_states", return_value=[(run / "state.json", state)]):
                self.assertEqual(ingest.matching_unfinished_run(root), run)
                (run / "completion-report.json").write_text("{}")
                self.assertIsNone(ingest.matching_unfinished_run(root))


if __name__ == "__main__":
    unittest.main()
