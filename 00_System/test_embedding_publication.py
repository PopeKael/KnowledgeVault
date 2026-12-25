"""Offline publication-safety tests; all index writes use temporary vaults."""
from __future__ import annotations

import copy
import io
import sys
import tempfile
import unittest
from pathlib import Path
from contextlib import redirect_stdout
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ariadne_embeddings as embeddings
import ariadne_mcp as retrieval
import daily_rebuild_ingest as daily


class EmbeddingPublicationTests(unittest.TestCase):
    def chunk(self, name: str, text: str, path: str | None = None) -> dict:
        return {"path": path or f"Processed/{name}.md", "document_id": name,
                "chunk_id": name + "#chunk-0", "heading": "Document", "content": text,
                "content_hash": embeddings.chunk_hash("Document", text)}

    def seed(self, root: Path, chunks: list[dict]) -> bytes:
        embeddings.build_index(root, chunks, rebuild=True, embed=lambda *_: [0.1, 0.2])
        return embeddings.index_path(root).read_bytes()

    def failure(self, *_):
        raise RuntimeError("simulated local embedding failure")

    def test_failed_new_embeddings_leave_previous_index_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = self.chunk("old", "Previously accepted evidence")
            before = self.seed(root, [old])
            with self.assertRaisesRegex(RuntimeError, "not published.*previous index unchanged.*simulated local embedding failure"):
                embeddings.build_index(root, [old, self.chunk("new", "New evidence")], embed=self.failure)
            self.assertEqual(embeddings.index_path(root).read_bytes(), before)

    def test_failed_replacement_embeddings_leave_previous_index_byte_identical(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = self.chunk("old", "Previously accepted evidence", path="Inbox/old.md")
            before = self.seed(root, [old])
            replacement = self.chunk("old", "Changed evidence", path="Processed/old.md")
            with self.assertRaisesRegex(RuntimeError, "not published.*previous index unchanged"):
                embeddings.build_index(root, [replacement], embed=self.failure)
            self.assertEqual(embeddings.index_path(root).read_bytes(), before)
            self.assertEqual(next(iter(embeddings.load_index(root)["entries"].values()))["path"], "Inbox/old.md")

    def test_successful_incremental_update_publishes_and_reuses_old_vectors(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = self.chunk("old", "Previously accepted evidence")
            before = self.seed(root, [old])
            previous_entry = copy.deepcopy(next(iter(embeddings.load_index(root)["entries"].values())))
            embed = Mock(return_value=[0.3, 0.4])
            result = embeddings.build_index(root, [old, self.chunk("new", "New evidence")], embed=embed)
            embed.assert_called_once()
            self.assertEqual(result["indexed"], 1)
            self.assertEqual(result["skipped"], 1)
            self.assertEqual(result["failed"], 0)
            entries = embeddings.load_index(root)["entries"]
            self.assertEqual(len(entries), 2)
            self.assertEqual(entries[previous_entry["key"]], previous_entry)
            self.assertNotEqual(embeddings.index_path(root).read_bytes(), before)

    def test_late_batch_failure_cannot_publish_incremental_checkpoints(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = self.chunk("old", "Previously accepted evidence")
            before = self.seed(root, [old])
            calls = 0
            def embed(*_):
                nonlocal calls
                calls += 1
                if calls == 33:
                    raise RuntimeError("late batch failure")
                return [0.3, 0.4]
            chunks = [old] + [self.chunk(f"new-{i}", f"New evidence {i}") for i in range(33)]
            with patch.object(embeddings, "atomic_write", wraps=embeddings.atomic_write) as publish, \
                    self.assertRaisesRegex(RuntimeError, "not published"):
                embeddings.build_index(root, chunks, embed=embed, checkpoint_batches=True)
            publish.assert_not_called()
            self.assertEqual(embeddings.index_path(root).read_bytes(), before)

    def test_incomplete_embedding_response_cannot_publish(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = self.chunk("old", "Previously accepted evidence")
            before = self.seed(root, [old])
            with patch.object(embeddings, "ollama_embed_many", return_value=[]), \
                    self.assertRaisesRegex(RuntimeError, "replacement is incomplete"):
                embeddings.build_index(root, [old, self.chunk("new", "New evidence")])
            self.assertEqual(embeddings.index_path(root).read_bytes(), before)

    def test_unreadable_previous_index_is_not_replaced_incrementally(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            chunk = self.chunk("old", "Previously accepted evidence")
            before = self.seed(root, [chunk])
            with patch.object(embeddings, "load_index", return_value=None), \
                    self.assertRaisesRegex(RuntimeError, "previous index could not be read"):
                embeddings.build_index(root, [chunk], embed=lambda *_: [0.3, 0.4])
            self.assertEqual(embeddings.index_path(root).read_bytes(), before)

    def check_source_failure(self, root: Path, missing: bool) -> None:
        old = self.chunk("old", "Previously accepted evidence")
        before = self.seed(root, [old])
        source = root / "Processed/old.md"
        source.parent.mkdir(parents=True)
        source.write_text("Previously accepted evidence\n\n", encoding="utf-8")
        record = {"document_id": "old", "processed_path": "Processed/old.md"}
        if missing:
            source.unlink()
        real_read_text = Path.read_text
        def read_text(path, *args, **kwargs):
            if not missing and path == source:
                raise PermissionError("simulated source read failure")
            return real_read_text(path, *args, **kwargs)
        with patch.object(retrieval, "ROOT", root), \
                patch.object(retrieval, "CORPUS_ROOTS", ((root / "Processed").resolve(),)), \
                patch.object(Path, "read_text", new=read_text), \
                patch.object(embeddings, "atomic_write", wraps=embeddings.atomic_write) as publish, \
                self.assertRaisesRegex(RuntimeError, "source .*previous index unchanged"):
            chunks = retrieval.chunk_records([record], strict=True)
            embeddings.build_index(root, chunks, embed=lambda *_: [0.3, 0.4])
        publish.assert_not_called()
        self.assertEqual(embeddings.index_path(root).read_bytes(), before)

    def test_missing_source_aborts_before_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            self.check_source_failure(Path(temp), missing=True)

    def test_source_read_failure_aborts_before_publication(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            self.check_source_failure(Path(temp), missing=False)

    def test_process_inbox_propagates_embedding_failure_instead_of_reporting_completion(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = self.chunk("old", "Previously accepted evidence")
            before = self.seed(root, [old])
            record = {"stable_source_id": "new", "relative_path": "Inbox/new.md"}
            manifest = {"records": [record], "validation": {"unreadable_count": 0},
                        "deduplication": {"resolved_conflict_count": 0, "superseded_file_count": 0}}
            output = io.StringIO()
            with patch.object(sys, "argv", ["daily_rebuild_ingest.py", "--vault", str(root)]), \
                        patch.object(daily, "inbox_manifest", return_value=manifest), \
                    patch.object(daily, "verify_model_available"), \
                    patch.object(daily, "write_manifest"), \
                    patch.object(daily, "archive_superseded_records", return_value=[]), \
                    patch.object(daily, "atomic_json"), \
                    patch.object(daily, "load_domains", return_value=[]), \
                    patch.object(daily, "run_record", return_value=({"status": "accepted", "reason": None}, {})), \
                    patch.object(daily, "materialise"), \
                    patch.object(daily.subprocess, "run"), \
                    patch.object(daily, "chunk_records", return_value=[old, self.chunk("new", "New evidence")]) as collect, \
                    patch.object(embeddings, "ollama_embed_many", side_effect=RuntimeError("simulated failure")), \
                    redirect_stdout(output), self.assertRaisesRegex(RuntimeError, "not published"):
                daily.main()
            collect.assert_called_once_with(strict=True)
            self.assertNotIn("ingestion complete", output.getvalue())
            self.assertEqual(embeddings.index_path(root).read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
