"""Plan daily source reconciliation without changing files or active state."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from vault_rebuild import canonical_content, content_hash


def read_body(path: Path) -> str:
    text = canonical_content(path.read_text(encoding="utf-8-sig"))
    if text.startswith("---\n") and "\n---" in text[4:]:
        text = text.split("\n---", 1)[1].lstrip("\n")
    # Preserve preambles as evidence too. Formatting differences are branches
    # unless an exact, normalized prefix establishes an extension.
    return text


def relation(old: str, new: str) -> str:
    if old == new:
        return "identical"
    if old and new.startswith(old + "\n"):
        return "extension"
    if new and old.startswith(new + "\n"):
        return "older"
    return "divergent"


def conversation_key(root: Path, record: dict[str, Any]) -> str | None:
    # Reuse the established explicit-identity parser. Never infer from titles.
    from full_vault_rebuild import revision_identity
    explicit = revision_identity(root, record)
    stable = str(record.get("stable_source_id") or "")
    return explicit or (f"source:{stable}" if stable.startswith(("url:", "youtube:")) else None)


def plan_sources(root: Path, records: list[dict[str, Any]], library: list[dict[str, Any]]) -> dict[str, Any]:
    """Classify a snapshot against published sources and other incoming versions."""
    keys = {r["relative_path"]: conversation_key(root, r) for r in records if not r.get("read_error")}
    wanted = set(keys.values()) - {None}
    by_stable = {r.get("stable_source_id"): keys.get(r["relative_path"]) for r in records
                 if keys.get(r["relative_path"])}
    needs_header_scan = any(k.startswith(("codex:", "conversation:")) and not k.startswith("conversation:chatgpt:")
                            for k in wanted)
    active: dict[str, list[tuple[str, str, str]]] = {}
    hashes: dict[str, str] = {}
    for row in library if wanted else []:
        if row.get("workflow_status") != "accepted" or row.get("retrieval_status") != "active":
            continue
        digest, path = row.get("content_sha256"), row.get("processed_path")
        if not digest or not path:
            continue
        hashes[digest] = path
        if not (root / path).is_file():
            continue
        key = row.get("conversation_identity") or by_stable.get(row.get("stable_source_id"))
        if not key and needs_header_scan:
            key = conversation_key(root, {"relative_path": path, "canonical_url": row.get("source_url"),
                                          "stable_source_id": row.get("stable_source_id")})
        if key in wanted and content_hash((root / path).read_text(encoding="utf-8-sig")) == digest:
            active.setdefault(key, []).append((digest, path, row["document_id"]))

    decisions, selected = [], []
    groups: dict[str, list[dict[str, Any]]] = {}
    for record in records:
        if record.get("read_error"):
            selected.append(record)
            continue
        digest = record["canonical_content_sha256"]
        if digest in hashes:
            decisions.append({"path": record["relative_path"], "hash": digest, "action": "accepted_duplicate",
                              "represented_path": hashes[digest]})
            continue
        key = keys[record["relative_path"]]
        if key:
            groups.setdefault(key, []).append(record)
        else:
            selected.append(record)

    for key, members in sorted(groups.items()):
        versions = [(digest, path, sid, read_body(root / path), None)
                    for digest, path, sid in active.get(key, [])]
        # Shorter prefixes first makes branch assignment independent of filenames and mtimes.
        members.sort(key=lambda r: (len(read_body(root / r["relative_path"])), r["canonical_content_sha256"]))
        incoming = []
        for record in members:
            body = read_body(root / record["relative_path"])
            digest = record["canonical_content_sha256"]
            matches = [(v, relation(v[3], body)) for v in versions]
            compatible = [(v, rel) for v, rel in matches if rel != "divergent"]
            if compatible:
                v, rel = max(compatible, key=lambda pair: len(pair[0][3]))
                if rel in {"identical", "older"}:
                    decisions.append({"path": record["relative_path"], "hash": digest,
                                      "action": "older_revision" if rel == "older" else "equivalent_revision",
                                      "represented_path": v[1], "conversation_identity": key})
                    continue
                sid = v[2]
                if v[4] is not None:
                    prior = v[4]
                    incoming.remove(prior)
                    decisions.append({"path": prior["relative_path"], "hash": v[0], "action": "superseded_in_batch",
                                      "represented_path": record["relative_path"], "conversation_identity": key})
                versions.remove(v)
                record = dict(record, stable_source_id=sid, conversation_identity=key, revision_parent_sha256=v[0])
            else:
                # A divergent branch gets its own stable catalogue ID and explicit provenance.
                sid = record["stable_source_id"] if not versions else "branch:" + hashlib.sha256(
                    (key + ":" + digest).encode()).hexdigest()
                record = dict(record, stable_source_id=sid, conversation_identity=key)
                if versions:
                    record["branch_of"] = versions[0][2]
                    record["branch_parent_sha256"] = versions[0][0]
            incoming.append(record)
            versions.append((digest, record["relative_path"], record["stable_source_id"], body, record))
        selected.extend(incoming)
    # Equal hashes within a batch are reconciled even when filenames differ.
    unique = {}
    for record in sorted(selected, key=lambda r: r["relative_path"].casefold()):
        digest = record.get("canonical_content_sha256")
        if digest and digest in unique:
            decisions.append({"path": record["relative_path"], "hash": digest, "action": "batch_duplicate",
                              "represented_path": unique[digest]["relative_path"]})
        else:
            unique[digest or record["relative_path"]] = record
    return {"records": list(unique.values()), "decisions": decisions}


def reconcile_archives(root: Path, manifest: dict[str, Any]) -> list[dict[str, Any]]:
    """Archive only snapshot-verified redundant inputs, retaining a durable receipt."""
    from run_rebuild import atomic_json

    receipts = root / "00_System/Data/vault-v2/reconciliation"
    for receipt in receipts.glob("*.json"):
        previous = json.loads(receipt.read_text(encoding="utf-8"))
        if previous.get("status") == "planned":
            archived = root / previous["archived_path"]
            if archived.is_file() and hashlib.sha256(archived.read_bytes()).hexdigest() == previous["raw_sha256"]:
                atomic_json(receipt, dict(previous, status="archived"))
    decisions = list(manifest.get("deduplication", {}).get("decisions", []))
    decisions.extend(dict(row, path=row["relative_path"], hash=row["canonical_content_sha256"],
                          action="accepted_duplicate" if row["reason"] == "accepted" else "accounted_revision")
                     for row in manifest.get("v2_selection", {}).get("skipped", [])
                     if row["reason"] in {"accepted", "accounted_for"})
    actions = []
    for decision in decisions:
        relative = decision["path"]
        source = root / relative
        if source.parent.resolve() != (root / "Inbox").resolve():
            raise ValueError(f"Invalid Inbox source: {relative}")
        if not source.is_file():
            continue
        if decision["action"] in {"accepted_duplicate", "accounted_revision"}:
            represented = root / str(decision.get("represented_path") or "")
            if (not represented.is_file() or represented.resolve() == source.resolve()
                    or content_hash(represented.read_text(encoding="utf-8-sig")) != decision["hash"]):
                raise RuntimeError(f"Cannot verify preserved revision for {relative}; source retained.")
        if content_hash(source.read_text(encoding="utf-8-sig")) != decision["hash"]:
            raise RuntimeError(f"Inbox source changed during reconciliation: {relative}")
        raw_hash = hashlib.sha256(source.read_bytes()).hexdigest()
        name = f"{source.stem[:100]}--{raw_hash}{source.suffix}"
        destination = root / "Archive/Duplicates" / name
        receipt = root / "00_System/Data/vault-v2/reconciliation" / (
            hashlib.sha256((relative + raw_hash).encode()).hexdigest() + ".json")
        row = dict(decision, archived_path=destination.relative_to(root).as_posix(), raw_sha256=raw_hash)
        # Record intent before the move. A retry can safely reuse identical archived bytes.
        atomic_json(receipt, dict(row, status="planned"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.exists():
            if hashlib.sha256(destination.read_bytes()).hexdigest() != raw_hash:
                raise RuntimeError(f"Archive collision: {destination}")
            source.unlink()
        else:
            source.rename(destination)
        atomic_json(receipt, dict(row, status="archived"))
        actions.append(dict(row, status="archived"))
    return actions
