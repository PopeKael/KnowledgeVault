"""Lightweight, recoverable logical discard of a single source revision."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timezone
from pathlib import Path

from vault_rebuild import content_hash

BLOCKS = Path("00_System/Data/vault-v2/discarded-revisions")


def now():
    return datetime.now(timezone.utc).isoformat()


def valid_hash(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def block_path(root, digest):
    if not valid_hash(digest):
        raise ValueError("Invalid source revision hash.")
    return root / BLOCKS / (digest + ".json")


def blocks(root):
    return {p.stem: json.loads(p.read_text(encoding="utf-8"))
            for p in (root / BLOCKS).glob("*.json") if valid_hash(p.stem)}


def is_discarded(root, digest):
    return valid_hash(digest) and block_path(root, digest).is_file()


def blocked_hashes(root):
    return {p.stem for p in (root / BLOCKS).glob("*.json") if valid_hash(p.stem)}


def assert_allowed(root, records):
    for record in records:
        digest = record.get("canonical_content_sha256") or record.get("content_sha256")
        if is_discarded(root, digest):
            raise RuntimeError("Checkpoint or publication contains a discarded revision. Start a new run from current sources.")


def pending_rows(root):
    return [b["pending_row"] for b in blocks(root).values() if b.get("state") == "pending" and b.get("pending_row")]


def _managed(root, relative):
    path = (root / relative).resolve()
    path.relative_to(root.resolve())
    return path


def _matches(path, digest):
    return path.is_file() and content_hash(path.read_text(encoding="utf-8-sig")) == digest


def discard(root, row, *, confirmed=False):
    from rebuild_lock import ingestion_lock
    from run_rebuild import atomic_json

    if confirmed is not True:
        raise ValueError("Explicit confirmation is required to discard a document.")
    digest, sid = row["canonical_content_sha256"], row["stable_source_id"]
    journal = block_path(root, digest)
    identity = hashlib.sha256(sid.encode()).hexdigest()
    with ingestion_lock(root, allow_discard_pending=True, operation="discard"):
        previous = json.loads(journal.read_text(encoding="utf-8")) if journal.is_file() else None
        if previous and previous.get("source_id_hash") != identity:
            raise ValueError("This revision belongs to another source identity.")
        if previous and previous.get("state") == "complete":
            return previous["result"]
        source = _managed(root, row["path"])
        if source.parent not in {root.resolve() / folder for folder in ("Failed", "Processed", "Inbox")}:
            raise ValueError("Source is outside managed source folders.")
        stem = source.stem.encode("utf-8")[:140].decode("utf-8", errors="ignore")
        destination = _managed(root, (Path("Failed/Discarded") / (digest + "--" + stem + source.suffix)).as_posix())
        if previous and previous.get("destination") not in (None, destination.relative_to(root.resolve()).as_posix()):
            raise ValueError("The pending discard destination changed.")
        if source.exists() and not _matches(source, digest):
            raise ValueError("The source changed. Discard was stopped.")
        if destination.exists() and not _matches(destination, digest):
            raise ValueError("The discard destination contains a different source.")
        if not source.exists() and not _matches(destination, digest):
            raise ValueError("The source and verified destination are both missing.")
        library_path = root / "00_System/library.json"
        library = json.loads(library_path.read_text(encoding="utf-8-sig")) if library_path.is_file() else []
        if not isinstance(library, list):
            raise ValueError("The active catalogue could not be read.")
        if any(r.get("content_sha256") == digest and r.get("document_id") != sid for r in library):
            raise ValueError("This revision is shared by another catalogue document.")
        relative = destination.relative_to(root.resolve()).as_posix()
        pending = {"state": "pending", "source_id_hash": identity, "content_sha256": digest,
                   "review_key": row["key"], "started_at": (previous or {}).get("started_at", now()),
                   "destination": relative, "pending_row": {k: row.get(k) for k in
                   ("stable_source_id", "canonical_content_sha256", "path", "reason", "outcome_status", "state_reference")}}
        # The durable block gates retrieval and future checkpoints before moving the source.
        atomic_json(journal, pending)
        print("Discard: moving source to Failed/Discarded.", flush=True)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if source.exists():
            if destination.exists():
                if source.read_bytes() != destination.read_bytes():
                    raise ValueError("The destination has different source bytes. Both files were preserved.")
                source.unlink()  # Both copies were verified to contain the same revision.
            else:
                source.rename(destination)
        if not _matches(destination, digest) or source.exists():
            raise RuntimeError("Source move could not be verified. Retry the pending discard.")
        print("Discard: excluding the revision from the active catalogue.", flush=True)
        kept = [r for r in library if not (r.get("document_id") == sid and r.get("content_sha256") == digest)]
        if len(kept) != len(library):
            atomic_json(library_path, kept)
        actual = json.loads(library_path.read_text(encoding="utf-8-sig")) if library_path.is_file() else []
        if any(r.get("document_id") == sid and r.get("content_sha256") == digest for r in actual) or not is_discarded(root, digest):
            raise RuntimeError("Retrieval exclusion could not be verified. Retry the pending discard.")
        result = {"source_deleted": False, "source_preserved": True, "final_source_path": relative,
                  "catalogue_entries_removed": len(library) - len(kept), "retrieval_verified": True,
                  "review_resolved": True}
        atomic_json(journal, {"state": "complete", "source_id_hash": identity, "content_sha256": digest,
                              "review_key": row["key"], "destination": relative, "completed_at": now(), "result": result})
        return result
