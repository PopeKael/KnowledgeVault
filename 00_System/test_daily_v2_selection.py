"""Focused, offline tests for the Process Inbox v2 selection guard."""
from __future__ import annotations

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parent))
import daily_rebuild_ingest as daily
from vault_rebuild import source_record


class DailyV2SelectionTests(unittest.TestCase):
    def source(self, root: Path, name: str, body: str, identity: str = "") -> dict:
        path = root / "Inbox" / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(f"---\ntitle: {name}\nsource: {identity}\n---\n{body}\n", encoding="utf-8")
        return source_record(root, "Inbox", path)

    def state(self, root: Path, records: list[dict], accepted: list[dict] = (),
              failures: list[dict] = (), superseded: list[dict] = ()) -> None:
        base = root / "00_System/Data/full-vault-rebuild-v2"
        base.mkdir(parents=True, exist_ok=True)
        library = [{"document_id": r["stable_source_id"], "stable_source_id": r["stable_source_id"],
                    "content_sha256": r["canonical_content_sha256"], "processed_path": r["relative_path"],
                    "workflow_status": "accepted", "retrieval_status": "active"} for r in accepted]
        for row in library:
            source = root / row["processed_path"]
            if source.is_file():
                destination = root / "Processed" / source.name
                destination.parent.mkdir(exist_ok=True)
                shutil.copy2(source, destination)
                row["processed_path"] = destination.relative_to(root).as_posix()
        (base / "catalogue.json").write_text(json.dumps({"records": records, "library": library}), encoding="utf-8")
        (root / "00_System/library.json").write_text(json.dumps(library), encoding="utf-8")
        (base / "failures.json").write_text(json.dumps(failures), encoding="utf-8")
        (base / "revision-lineage.json").write_text(json.dumps({"groups": [{"superseded": superseded}]}), encoding="utf-8")

    def snapshot(self, root: Path) -> dict:
        return {p.relative_to(root).as_posix(): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def test_fifty_accepted_two_manual_selected_none_without_mutations(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            records = [self.source(root, f"{i}.md", f"Unique content {i}") for i in range(52)]
            failures = [{"path": records[i]["relative_path"], "review_required": True,
                         "reingest_status": "manual_review" if i == 50 else "partial_requires_review"}
                        for i in (50, 51)]
            self.state(root, records, records[:50], failures)
            before = self.snapshot(root)
            manifest = daily.inbox_manifest(root)
            self.assertEqual(manifest["records"], [])
            self.assertEqual(manifest["v2_selection"]["skipped_counts"],
                             {"accepted": 50, "manual_review": 2, "accounted_for": 0})
            self.assertEqual(manifest["v2_selection"]["selected_count"], 0)
            self.assertEqual(manifest["deduplication"]["superseded_file_count"], 0)
            self.assertEqual(before, self.snapshot(root))
            with patch.object(sys, "argv", ["daily_rebuild_ingest.py", "--vault", str(root)]), \
                    patch.object(daily, "verify_model_available") as preflight, \
                    patch.object(daily, "run_record") as enrich, \
                    patch.object(daily.subprocess, "run") as integrate, \
                    patch.object(daily, "build_index") as embed:
                self.assertEqual(daily.main(), 0)
                for action in (preflight, enrich, integrate, embed):
                    action.assert_not_called()
            after = self.snapshot(root)
            self.assertTrue(all(after.get(path) == data for path, data in before.items()
                                if not path.startswith("Inbox/") or path in {"Inbox/50.md", "Inbox/51.md"}))
            self.assertEqual(len(list((root / "Archive/Duplicates").glob("*.md"))), 50)

    def test_new_revision_same_identity_and_new_source_remain_selected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = self.source(root, "same.md", "Old revision", "https://example.com/same")
            self.state(root, [old], [old])
            new = self.source(root, "same.md", "New revision", "https://example.com/same")
            fresh = self.source(root, "fresh.md", "Never ingested", "https://example.com/new")
            manifest = daily.inbox_manifest(root)
            self.assertEqual({r["relative_path"] for r in manifest["records"]},
                             {new["relative_path"], fresh["relative_path"]})

    def test_renamed_copy_with_different_identity_matches_accepted_hash(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.source(root, "copy.md", "Known content")
            represented = {**record, "stable_source_id": "url:https://example.com/original",
                           "relative_path": "Processed/original.md"}
            self.state(root, [represented], [represented])
            manifest = daily.inbox_manifest(root)
            self.assertEqual(manifest["records"], [])
            self.assertEqual(manifest["v2_selection"]["skipped_counts"]["accepted"], 1)

    def test_superseded_and_other_accounted_content_are_not_selected(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = self.source(root, "superseded-copy.md", "Superseded content")
            unresolved = self.source(root, "retryable.md", "V2 unresolved content")
            self.state(root, [unresolved], superseded=[{
                "path": "Processed/older-name.md", "sha256": old["canonical_content_sha256"]}])
            manifest = daily.inbox_manifest(root)
            self.assertEqual(manifest["records"], [])
            self.assertEqual(manifest["v2_selection"]["skipped_counts"]["accounted_for"], 2)

    def test_accepted_retry_uses_live_catalogue_not_stale_failure_label(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.source(root, "retry.md", "Now accepted")
            self.state(root, [record], [record], [{"path": record["relative_path"], "review_required": True}])
            manifest = daily.inbox_manifest(root)
            self.assertEqual(manifest["v2_selection"]["skipped_counts"]["accepted"], 1)
            self.assertEqual(manifest["v2_selection"]["skipped_counts"]["manual_review"], 0)

    def test_accounted_copy_is_removed_before_duplicate_archival_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            old = self.source(root, "old.md", "Already accepted", "https://example.com/same")
            new = self.source(root, "new.md", "New content", "https://example.com/same")
            self.state(root, [old], [old])
            manifest = daily.inbox_manifest(root)
            self.assertEqual([r["relative_path"] for r in manifest["records"]], [new["relative_path"]])
            self.assertEqual(manifest["deduplication"]["superseded_file_count"], 0)
            self.assertTrue((root / old["relative_path"]).exists())

    def test_without_v2_state_previous_selection_remains_available(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.source(root, "new.md", "New source")
            self.assertEqual(daily.inbox_manifest(root)["records"], [record])

    def test_invalid_existing_v2_state_fails_before_selection(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            record = self.source(root, "one.md", "Content")
            self.state(root, [record], [record])
            path = root / "00_System/Data/full-vault-rebuild-v2/catalogue.json"
            path.write_text("{", encoding="utf-8")
            with self.assertRaises(json.JSONDecodeError):
                daily.inbox_manifest(root)


if __name__ == "__main__":
    unittest.main()
