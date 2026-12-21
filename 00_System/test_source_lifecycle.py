"""Multiple daily runs with real integration, indexing and MCP reads in a temporary vault."""
import json
import sys
import tempfile
import unittest
from contextlib import ExitStack, redirect_stdout
from io import StringIO
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ariadne_embeddings as embeddings
import ariadne_mcp as mcp
import daily_rebuild_ingest as daily
import integrate_rebuild as integration
from vault_rebuild import source_record
from vault_source_lifecycle import plan_sources


class SourceLifecycleTests(unittest.TestCase):
    def test_consecutive_runs_and_branches(self):
        with tempfile.TemporaryDirectory() as tmp, ExitStack() as stack:
            root = Path(tmp)
            inbox = root / "Inbox"
            inbox.mkdir()
            library = root / "00_System/library.json"
            calls = []
            vectors = []
            def put(name, body, url="https://chatgpt.com/c/one"):
                path = inbox / name
                path.write_text(f"---\ntitle: Same title\nsource: {url}\n---\n{body}\n", encoding="utf-8")
                return path
            def model(_root, record, _domains):
                calls.append(record["canonical_content_sha256"])
                if len(calls) == 1:
                    put("arrived.md", "## User\nFirst question\n## Assistant\nFirst answer")
                sid = record["stable_source_id"]
                proposal = {"proposed_domains": ["Projects"], "summary": "Detailed source evidence.",
                            "entities": [], "people": [], "concepts": ["archive"], "links": [],
                            "confidence": 0.9, "notes": ""}
                return ({"stable_source_id": sid, "relative_path": record["relative_path"],
                         "status": "accepted", "reason": None, "proposal": proposal,
                         "generic_candidates_held": {}}, {"stable_source_id": sid})
            def embed(text, _model):
                vectors.append(text)
                return [0.1, 0.2]
            def integrate(command, **_kwargs):
                with patch.object(sys, "argv", ["integrate", "--vault", str(root),
                                                "--run-dir", command[command.index("--run-dir") + 1], "--merge-existing", "--stage-publication"]):
                    integration.main()
            def chunks(*args, **kwargs):
                with patch.object(mcp, "ROOT", root), patch.object(mcp, "LIBRARY_PATH", library), \
                     patch.object(mcp, "CORPUS_ROOTS", tuple(root / f for f in ("Processed", "Inbox", "Failed"))):
                    return mcp.chunk_records(*args, **kwargs)
            stack.enter_context(patch.object(daily, "verify_model_available"))
            stack.enter_context(patch.object(daily, "load_domains", return_value=["Projects"]))
            stack.enter_context(patch.object(daily, "run_record", side_effect=model))
            stack.enter_context(patch.object(daily.subprocess, "run", side_effect=integrate))
            stack.enter_context(patch.object(daily, "chunk_records", side_effect=chunks))
            stack.enter_context(patch.object(daily, "build_index",
                side_effect=lambda *a, **k: embeddings.build_index(*a, **k, embed=embed)))
            stack.enter_context(redirect_stdout(StringIO()))
            def run():
                with patch.object(sys, "argv", ["daily", "--vault", str(root)]):
                    self.assertEqual(daily.main(), 0)
            def rows():
                return json.loads(library.read_text(encoding="utf-8"))

            put("one.md", "## User\nFirst question\n## Assistant\nFirst answer")
            run()
            first = rows()[0]
            self.assertEqual(len(rows()), 1)
            completion = json.loads((root / daily.REPORT_REL / "daily-completion.json").read_text(encoding="utf-8"))
            self.assertEqual(completion["queued_after_snapshot"], ["arrived.md"])
            put("renamed.md", "## User\nFirst question\n## Assistant\nFirst answer")
            before = (len(calls), len(vectors))
            run()
            self.assertEqual((len(calls), len(vectors)), before)
            self.assertFalse((inbox / "renamed.md").exists())
            self.assertTrue(list((root / "Archive/Duplicates").glob("*.md")))
            put("extended.md", "## User\nFirst question\n## Assistant\nFirst answer\n## User\nFollow-up")
            with patch.object(daily, "build_index", side_effect=RuntimeError("embedding interrupted")):
                with self.assertRaisesRegex(RuntimeError, "embedding interrupted"):
                    run()
            self.assertEqual(rows()[0]["content_sha256"], first["content_sha256"])
            model_count = len(calls)
            run()
            self.assertEqual(len(calls), model_count)
            self.assertEqual(len(rows()), 1)
            self.assertEqual(rows()[0]["document_id"], first["document_id"])
            self.assertNotEqual(rows()[0]["content_sha256"], first["content_sha256"])
            put("old-again.md", "## User\nFirst question\n## Assistant\nFirst answer")
            before = (len(calls), len(vectors))
            run()
            self.assertEqual((len(calls), len(vectors)), before)
            put("branch.md", "## User\nFirst question\n## Assistant\nAlternative answer")
            put("other.md", "## User\nDifferent conversation", "https://chatgpt.com/c/two")
            run()
            self.assertEqual(len(rows()), 3)
            branch = next(r for r in rows() if r.get("branch_of"))
            self.assertEqual(branch["branch_of"], first["document_id"])
            put("branch-extension.md", "## User\nFirst question\n## Assistant\nAlternative answer\n## User\nBranch follow-up")
            run()
            self.assertEqual(len(rows()), 3)
            self.assertEqual(next(r for r in rows() if r.get("branch_of"))["document_id"], branch["document_id"])
            with patch.object(mcp, "ROOT", root), patch.object(mcp, "LIBRARY_PATH", library), \
                 patch.object(mcp, "CORPUS_ROOTS", tuple(root / f for f in ("Processed", "Inbox", "Failed"))):
                self.assertIn("Follow-up", mcp.get_document({"document_id": first["document_id"]})["content"])
                self.assertIn("Alternative answer", mcp.get_document({"document_id": branch["document_id"]})["content"])
            index = embeddings.load_index(root)
            self.assertEqual({e["document_id"] for e in index["entries"].values()},
                             {r["document_id"] for r in rows()})
            graph = json.loads((root / daily.DATA_REL / "semantic-relationships.json").read_text(encoding="utf-8"))
            self.assertTrue(all(e["source"] in {r["processed_path"] for r in rows()} for e in graph))
            before = (len(calls), len(vectors))
            run()
            self.assertEqual((len(calls), len(vectors)), before)

    def test_handover_accepted_copy_is_not_late(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            name = "Archive_Repackaging_Handover.md"
            for folder in ("Inbox", "Processed"):
                (root / folder).mkdir()
                (root / folder / name).write_text("# Archive handover\nA legitimate project document.\n", encoding="utf-8")
            rec = source_record(root, "Processed", root / "Processed" / name)
            lib = [{"document_id": rec["stable_source_id"], "stable_source_id": rec["stable_source_id"],
                    "content_sha256": rec["canonical_content_sha256"], "processed_path": rec["relative_path"],
                    "workflow_status": "accepted", "retrieval_status": "active"}]
            library = root / "00_System/library.json"
            library.parent.mkdir()
            library.write_text(json.dumps(lib), encoding="utf-8")
            manifest = daily.inbox_manifest(root)
            self.assertEqual(manifest["records"], [])
            self.assertEqual(manifest["inbox_snapshot"][0]["relative_path"], "Inbox/" + name)
            with patch.object(sys, "argv", ["daily", "--vault", str(root)]), redirect_stdout(StringIO()):
                self.assertEqual(daily.main(), 0)
            self.assertFalse((root / "Inbox" / name).exists())
            self.assertTrue((root / "Processed" / name).is_file())
            self.assertTrue(list((root / "Archive/Duplicates").glob("*.md")))


if __name__ == "__main__":
    unittest.main()
