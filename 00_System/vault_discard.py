"""Recoverable, revision-scoped removal from managed Vault storage."""
from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from vault_rebuild import content_hash

BLOCKS = Path("00_System/Data/vault-v2/discarded-revisions")
_DROP = object()
_HASH_FIELDS = ("canonical_content_sha256", "content_sha256", "document_content_hash", "content_hash", "sha256", "active_sha256")
_PATH_FIELDS = ("relative_path", "processed_path", "source_path", "path", "source", "target", "new_path", "old_path", "destination", "active_path")


def now():
    return datetime.now(timezone.utc).isoformat()


def valid_hash(value):
    return isinstance(value, str) and len(value) == 64 and all(c in "0123456789abcdef" for c in value)


def block_path(root, digest):
    if not valid_hash(digest):
        raise ValueError("Invalid source revision hash.")
    return root / BLOCKS / (digest + ".json")


def blocks(root):
    folder = root / BLOCKS
    return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in folder.glob("*.json") if valid_hash(p.stem)}


def is_discarded(root, digest):
    return valid_hash(digest) and block_path(root, digest).is_file()


def assert_allowed(root, records):
    for record in records:
        digest = record.get("canonical_content_sha256") or record.get("content_sha256")
        if is_discarded(root, digest):
            raise RuntimeError("Checkpoint or publication contains a discarded revision. Start a new run from current sources.")


def pending_rows(root):
    return [b["pending_row"] for b in blocks(root).values() if b.get("state") == "pending" and b.get("pending_row")]


def _inside(root, path):
    path = path.resolve()
    path.relative_to(root.resolve())
    return path


def _source_copies(root, digest):
    found = []
    for folder in ("Inbox", "Processed", "Failed", "Archive"):
        base = root / folder
        if not base.exists():
            continue
        for path in base.rglob("*.md"):
            if path.is_symlink():
                continue
            _inside(root, path)
            try:
                if content_hash(path.read_text(encoding="utf-8-sig")) == digest:
                    found.append(path)
            except (UnicodeError, OSError) as exc:
                raise RuntimeError("Cannot verify a managed source while checking for copies: " + str(path.relative_to(root))) from exc
    return found


def _artifacts(root):
    # These are generated stores, including historical checkpoints and rollback copies.
    # Never traverse Git, arbitrary source folders, or external backup locations.
    for base in (root / "00_System/Data", root / "Reports/vault-v2", root / "Review", root / "Archive/IntegrationRollback"):
        if base.exists():
            for path in base.rglob("*"):
                if (path.is_file() and not path.is_symlink() and path.suffix.lower() in {".json", ".jsonl"}
                        and root / BLOCKS not in path.parents and path != root / "00_System/Data/embedding-index.json"):
                    yield _inside(root, path)
    library = root / "00_System/library.json"
    if library.is_file():
        yield library
    yield from (p for p in (root / "Reports").glob("Failed-Ingestion-Audit-*.json") if p.is_file() and not p.is_symlink())


def _generated_markdown(root):
    # Only known generated reports, never source Markdown or arbitrary archive files.
    for base in (root / "00_System/Data", root / "Reports/vault-v2", root / "Review"):
        if base.exists():
            yield from (p for p in base.rglob("*.md") if p.is_file() and not p.is_symlink()
                        and root / BLOCKS not in p.parents)
    yield from (p for p in (root / "Reports").glob("Failed-Ingestion-Audit-*.md") if p.is_file() and not p.is_symlink())


def _contains_reference(path, terms):
    """Screen large rollback indexes without loading their vectors into memory."""
    needles = set()
    for term in terms:
        for spelling in (term, term.replace("/", "\\")):
            for ascii_only in (False, True):
                encoded = json.dumps(spelling, ensure_ascii=ascii_only)[1:-1]
                needles.add(encoded.encode("utf-8"))
                needles.add(encoded.replace("/", "\\/").encode("utf-8"))
    needles.discard(b"")
    overlap = max(map(len, needles), default=1) - 1
    tail = b""
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(4 * 1024 * 1024), b""):
            data = tail + chunk
            if any(needle in data for needle in needles):
                return True
            tail = data[-overlap:] if overlap else b""
    return False


def _clean_report_lines(path, terms):
    text = path.read_text(encoding="utf-8-sig")
    return "".join(line for line in text.splitlines(keepends=True) if not any(term in line for term in terms))


def _direct_match(value, digest, paths):
    if not isinstance(value, dict):
        return False
    hashes = [value.get(k) for k in _HASH_FIELDS if valid_hash(value.get(k))]
    if hashes:
        return digest in hashes
    return any(isinstance(value.get(k), str) and value[k].replace("\\", "/") in paths for k in _PATH_FIELDS)


def _scrub(value, digest, paths):
    if isinstance(value, dict):
        if isinstance(value.get("superseded"), list):
            # A lineage group can contain other revisions of the same source.
            result = dict(value)
            active_hash = value.get("active_sha256")
            if active_hash == digest or (not active_hash and value.get("active_path") in paths):
                result["active_path"] = None
                result["active_sha256"] = None
            result["superseded"] = _scrub(value["superseded"], digest, paths)
            return result if result.get("active_path") or result["superseded"] else _DROP
        if _direct_match(value, digest, paths) or _direct_match(value.get("record"), digest, paths):
            return _DROP
        hashes = [value.get(k) for k in _HASH_FIELDS if valid_hash(value.get(k))]
        if hashes and digest not in hashes:
            return value
        removed_ids = set()
        completed = value.get("completed") if isinstance(value.get("completed"), dict) else {}
        for sid, item in completed.items():
            if isinstance(item, dict) and _direct_match(item.get("record"), digest, paths):
                removed_ids.add(sid)
        result = {}
        for key, item in value.items():
            if str(key).replace("\\", "/") in paths or key in removed_ids:
                continue
            if key == "source_ids" and isinstance(item, list):
                item = [sid for sid in item if sid not in removed_ids]
            if key == "integrated_paths" and isinstance(item, dict):
                item = {sid: p for sid, p in item.items() if sid not in removed_ids}
            cleaned = _scrub(item, digest, paths)
            if cleaned is not _DROP:
                result[key] = cleaned
        return result
    if isinstance(value, list):
        if value and isinstance(value[0], (int, float, bool)):
            return value
        return [cleaned for item in value if (cleaned := _scrub(item, digest, paths)) is not _DROP]
    if isinstance(value, str) and value.replace("\\", "/") in paths:
        return _DROP
    return value


def _collect_paths(value, digest, paths):
    if isinstance(value, dict):
        if any(value.get(k) == digest for k in _HASH_FIELDS):
            for field in _PATH_FIELDS:
                path = value.get(field)
                if isinstance(path, str) and not path.startswith(("/", "http")) and ".." not in Path(path).parts:
                    paths.add(path.replace("\\", "/"))
        for item in value.values():
            _collect_paths(item, digest, paths)
    elif isinstance(value, list):
        if value and isinstance(value[0], (int, float, bool)):
            return
        for item in value:
            _collect_paths(item, digest, paths)


def _path_revisions(value, revisions, identities):
    if isinstance(value, dict):
        digest = next((value.get(k) for k in ("canonical_content_sha256", "content_sha256", "document_content_hash", "active_sha256")
                       if valid_hash(value.get(k))), None)
        if digest:
            identity = value.get("document_id") or value.get("stable_source_id")
            if identity:
                identities.setdefault(digest, set()).add(identity)
            for field in ("relative_path", "processed_path", "source_path", "path", "active_path"):
                path = value.get(field)
                if isinstance(path, str):
                    revisions.setdefault(path.replace("\\", "/"), set()).add(digest)
        for item in value.values():
            _path_revisions(item, revisions, identities)
    elif isinstance(value, list):
        if value and isinstance(value[0], (int, float, bool)):
            return
        for item in value:
            _path_revisions(item, revisions, identities)


def _read_artifact(path):
    text = path.read_text(encoding="utf-8-sig")
    if path.suffix.lower() == ".jsonl":
        return [json.loads(line) for line in text.splitlines() if line.strip()]
    return json.loads(text)


def _encode_artifact(path, value):
    if path.suffix.lower() == ".jsonl":
        return "".join(json.dumps(item, ensure_ascii=False) + "\n" for item in value).encode("utf-8")
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _scrub_artifact(path, value, digest, paths, raw_hashes):
    # Full rebuild segments use raw-text hashes instead of canonical hashes.
    if (path.name == "current-segments.json" and isinstance(value, dict)
            and value.get("relative_path") in paths and value.get("content_hash") in raw_hashes):
        return _DROP
    return _scrub(value, digest, paths)


def _file_hash(path):
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _check_git_history(root, source_paths, generated_paths, digest, sid):
    """A working-tree deletion cannot erase committed content from Git history."""
    if not (root / ".git").exists():
        return
    def run(args, allowed=(0,)):
        try:
            result = subprocess.run(["git", "-C", str(root), "--literal-pathspecs", *args], capture_output=True,
                                    text=True, timeout=60)
            if result.returncode not in allowed:
                raise RuntimeError("Git history could not be checked. Nothing was discarded.")
            return result.stdout.strip()
        except (OSError, subprocess.SubprocessError) as exc:
            raise RuntimeError("Git history could not be checked. Nothing was discarded.") from exc
    def batches(paths):
        paths = sorted(paths)
        return (paths[i:i + 60] for i in range(0, len(paths), 60))
    found = False
    for batch in batches(source_paths):
        found |= bool(run(["ls-files", "--", *batch]) or run(["log", "--all", "-1", "--format=%H", "--", *batch]))
    terms = {digest, sid, *source_paths, *(quote(p, safe="/") for p in source_paths)}
    for batch in batches(generated_paths):
        for term in sorted(terms):
            found |= bool(run(["grep", "--cached", "-l", "-F", "-e", term, "--", *batch], (0, 1)))
            found |= bool(run(["log", "--all", "-1", "--format=%H", "-S", term, "--", *batch]))
    if found:
        raise RuntimeError("This document or its generated data exists in Git history or the index. Permanent removal requires a separate history purge. Nothing was discarded.")


def discard(root, row, *, confirmed=False):
    """Remove one revision. A pending block makes interrupted cleanup safe to retry."""
    from rebuild_lock import ingestion_lock
    from run_rebuild import atomic_bytes, atomic_json
    from ariadne_embeddings import index_path, load_index, atomic_write as write_index
    from integrate_rebuild import build_wiki

    if confirmed is not True:
        raise ValueError("Explicit confirmation is required to discard a document.")
    digest = row["canonical_content_sha256"]
    sid = row["stable_source_id"]
    journal = block_path(root, digest)
    with ingestion_lock(root, allow_discard_pending=True):
        previous = json.loads(journal.read_text(encoding="utf-8")) if journal.is_file() else None
        identity_hash = hashlib.sha256(sid.encode()).hexdigest()
        if previous and previous.get("source_id_hash") != identity_hash:
            raise ValueError("This revision is associated with a different source identity.")
        if previous and previous.get("state") == "complete":
            return previous["result"]
        source = _inside(root, root / row["path"])
        if source.relative_to(root.resolve()).parts[0] not in {"Inbox", "Processed", "Failed"}:
            raise ValueError("The selected source is outside managed source folders.")
        if not previous and (not source.is_file() or content_hash(source.read_text(encoding="utf-8-sig")) != digest):
            raise ValueError("The selected source is missing or changed. Nothing was discarded.")
        print("Discard: checking the live catalogue and embedding index.", flush=True)
        library = _read_artifact(root / "00_System/library.json") if (root / "00_System/library.json").is_file() else []
        if any(r.get("content_sha256") == digest and r.get("document_id") != sid for r in library):
            raise ValueError("This revision is shared by another catalogue document. Discard was stopped.")
        index = load_index(root)
        if index_path(root).exists() and index is None:
            raise RuntimeError("The embedding index cannot be verified. Nothing was discarded.")
        if index and any(v.get("document_content_hash") == digest and v.get("document_id") != sid
                         for section in ("entries", "failures") for v in index.get(section, {}).values()):
            raise ValueError("The revision is shared by another indexed document. Discard was stopped.")
        copies = _source_copies(root, digest)
        raw_hashes = set((previous or {}).get("raw_hashes", []))
        raw_hashes.update(hashlib.sha256(p.read_text(encoding="utf-8-sig").encode("utf-8")).hexdigest() for p in copies)
        view_roots = [root, *[p.parent.parent for p in (root / "Archive/IntegrationRollback").glob("*/00_System/library.json")]]
        for view_root in view_roots:
            if any((view_root / rel).exists() for rel in ("Wiki/index.md", "Wiki/index.html", "Wiki/KnowledgeMap.md")) and not (view_root / "00_System/library.json").is_file():
                raise RuntimeError("A generated browse view has no catalogue for safe regeneration. Nothing was discarded.")
        paths = {row["path"].replace("\\", "/"), *(p.relative_to(root).as_posix() for p in copies)}
        if previous:
            paths.update(previous.get("pending_paths", []))
        revisions, identities = {}, {}
        all_artifacts = list(_artifacts(root))
        snapshots = [p for p in all_artifacts if p.name == "embedding-index.json"]
        artifacts = [p for p in all_artifacts if p.name != "embedding-index.json"]
        print("Discard: checking generated records and historical snapshots.", flush=True)
        for path in artifacts:
            try:
                value = _read_artifact(path)
                _collect_paths(value, digest, paths)
                _path_revisions(value, revisions, identities)
            except (ValueError, UnicodeError, OSError) as exc:
                raise RuntimeError("Cannot inspect generated store before discard: " + str(path.relative_to(root))) from exc
            del value
        # Most rollback indexes have no records for this revision. Screen their
        # serialized identities first to avoid decoding millions of vectors.
        terms = {digest, sid, *paths}
        for number, path in enumerate(snapshots, 1):
            if number == 1 or number % 5 == 0 or number == len(snapshots):
                print(f"Discard: checking embedding snapshots {number}/{len(snapshots)}.", flush=True)
            if _contains_reference(path, terms):
                value = _read_artifact(path)
                _collect_paths(value, digest, paths)
                _path_revisions(value, revisions, identities)
                artifacts.append(path)
                del value
        if any(revisions.get(path, set()) - {digest} for path in paths):
            raise ValueError("A source path is shared by different revisions. Discard was stopped to protect the other revision.")
        if identities.get(digest, set()) - {sid}:
            raise ValueError("This revision is associated with another source identity. Discard was stopped.")
        if index:
            for section in ("entries", "failures"):
                for entry in index.get(section, {}).values():
                    revision = entry.get("document_content_hash")
                    if ((entry.get("document_id") == sid and not valid_hash(revision)) or
                            (entry.get("path") in paths and valid_hash(revision) and revision != digest)):
                        raise ValueError("An index entry has ambiguous source provenance. Discard was stopped.")
        report_terms = {digest, *paths, *(quote(p, safe="/") for p in paths)}
        # Segment payloads are unkeyed; their manifest identifies the revision.
        segments = []
        data = root / "00_System/Data/vault-v2"
        for header in data.rglob("segments/*/manifest.json"):
            value = _read_artifact(header)
            if value.get("content_hash") == digest:
                segments.extend(p for p in header.parent.rglob("*") if p.is_file() and not p.is_symlink())
        if not previous:
            affected = set()
            for path in artifacts:
                value = _read_artifact(path)
                if _scrub_artifact(path, value, digest, paths, raw_hashes) != value:
                    affected.add(path.relative_to(root).as_posix())
                del value
            affected.update(p.relative_to(root).as_posix() for p in segments)
            if index and any(v.get("document_id") == sid and v.get("document_content_hash") == digest
                             for v in index.get("entries", {}).values()):
                affected.add(index_path(root).relative_to(root).as_posix())
            for path in _generated_markdown(root):
                if _clean_report_lines(path, report_terms) != path.read_text(encoding="utf-8-sig"):
                    affected.add(path.relative_to(root).as_posix())
            for view_root in view_roots:
                for rel in ("Wiki/index.md", "Wiki/index.html", "Wiki/KnowledgeMap.md", "00_System/KnowledgeMap.md"):
                    path = view_root / rel
                    if path.is_file():
                        affected.add(path.relative_to(root).as_posix())
            _check_git_history(root, paths, affected, digest, sid)
        del index
        # Persist the block before changing any store. Keep only recovery metadata until complete.
        if not previous:
            previous = {"state": "pending", "source_id_hash": identity_hash, "content_sha256": digest, "review_key": row["key"] if "key" in row else hashlib.sha256((sid + "\n" + digest).encode()).hexdigest(),
                        "started_at": now(), "pending_row": {k: row.get(k) for k in
                        ("stable_source_id", "canonical_content_sha256", "path", "reason", "outcome_status", "state_reference")}}
        previous["pending_paths"] = sorted(paths)
        previous["raw_hashes"] = sorted(raw_hashes)
        atomic_json(journal, previous)
        print("Discard: removing associated index entries.", flush=True)
        index = load_index(root)
        removed_entries = 0
        if index:
            for section in ("entries", "failures"):
                entries = index.get(section, {})
                kept = {k: v for k, v in entries.items() if not (v.get("document_id") == sid and v.get("document_content_hash") == digest)}
                removed_entries += len(entries) - len(kept)
                index[section] = kept
            if removed_entries:
                write_index(root, index)
        del index
        print("Discard: removing generated records and checkpoint content.", flush=True)
        updated_files = 0
        removed_paths = set()
        for path in artifacts:
            value = _read_artifact(path)
            cleaned = _scrub_artifact(path, value, digest, paths, raw_hashes)
            if cleaned is _DROP:
                path.unlink(missing_ok=True)
                removed_paths.add(path)
                updated_files += 1
            elif cleaned != value:
                atomic_bytes(path, _encode_artifact(path, cleaned))
                updated_files += 1
        for path in set(segments):
            _inside(root, path).unlink(missing_ok=True)
            removed_paths.add(path)
        for path in _generated_markdown(root):
            original = path.read_text(encoding="utf-8-sig")
            cleaned = _clean_report_lines(path, report_terms)
            if cleaned != original:
                atomic_bytes(path, cleaned.encode("utf-8"))
                updated_files += 1
        print("Discard: removing source copies and verifying retrieval exclusion.", flush=True)
        for path in copies:
            _inside(root, path).unlink(missing_ok=True)
        # Regenerate public browse views from the remaining catalogue, without model work.
        library_path = root / "00_System/library.json"
        active = _read_artifact(library_path) if library_path.is_file() else []
        review_json = root / "Review/vault-v2-human-review.json"
        candidate_count = len(_read_artifact(review_json)) if review_json.is_file() else 0
        for view_root in view_roots:
            if not any((view_root / rel).exists() for rel in ("Wiki/index.md", "Wiki/index.html", "Wiki/KnowledgeMap.md")):
                continue
            view_library = view_root / "00_System/library.json"
            rows = _read_artifact(view_library) if view_library.is_file() else active
            md, html, map_doc = build_wiki(root, rows, candidate_count)
            for rel, text in (("Wiki/index.md", md), ("Wiki/index.html", html), ("Wiki/KnowledgeMap.md", map_doc),
                              ("00_System/KnowledgeMap.md", map_doc)):
                if (view_root / rel).exists():
                    atomic_bytes(view_root / rel, text.encode("utf-8"))
        review_md = review_json.with_suffix(".md")
        if review_json.is_file() and review_md.is_file():
            rows = _read_artifact(review_json)
            lines = ["# V2 human-review queue", "", "Generated from held model candidates. No canonical People, Entities, or Wiki pages were created.", ""]
            lines.extend(f"- `{r['candidate_type']}` `{r['candidate']}` — `{r['stable_source_id']}` ([source](/{r['source_path']}))" for r in rows)
            atomic_bytes(review_md, ("\n".join(lines) + "\n").encode("utf-8"))
        # Keep sanitized rollback manifests usable for the remaining documents.
        for manifest in (root / "Archive/IntegrationRollback").glob("*/rollback-manifest.json"):
            value = _read_artifact(manifest)
            files = []
            for entry in value.get("files", []):
                saved = _inside(root, manifest.parent / entry["path"])
                if saved.is_file():
                    files.append({**entry, "sha256": _file_hash(saved)})
            atomic_bytes(manifest, _encode_artifact(manifest, {**value, "files": files}))
        remaining = _source_copies(root, digest)
        current_index = load_index(root)
        index_remaining = sum(1 for section in ("entries", "failures") for v in (current_index or {}).get(section, {}).values()
                              if v.get("document_id") == sid and v.get("document_content_hash") == digest)
        catalogue_remaining = any(r.get("document_id") == sid and r.get("content_sha256") == digest for r in active)
        if remaining or index_remaining or catalogue_remaining:
            raise RuntimeError("Discard verification failed. Cleanup remains pending and the revision stays blocked.")
        for path in artifacts:
            if path in removed_paths:
                continue
            value = _read_artifact(path)
            if _scrub_artifact(path, value, digest, paths, raw_hashes) != value:
                raise RuntimeError("A generated reference remains in " + str(path.relative_to(root)) + ". Cleanup remains pending.")
        for path in _generated_markdown(root):
            if _clean_report_lines(path, report_terms) != path.read_text(encoding="utf-8-sig"):
                raise RuntimeError("A generated report reference remains. Cleanup remains pending.")
        result = {"source_deleted": True, "removed_source_copies": len(copies), "removed_index_entries": removed_entries,
                  "removed_generated_files": updated_files + len(set(segments)), "retrieval_verified": True,
                  "review_resolved": True}
        atomic_json(journal, {"state": "complete", "source_id_hash": identity_hash, "content_sha256": digest,
                              "review_key": previous["review_key"],
                              "completed_at": now(), "result": result})
        return result
