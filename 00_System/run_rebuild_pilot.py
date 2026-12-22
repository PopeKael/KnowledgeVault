"""Bounded advisory pilot for rebuild-v1. It never changes canonical source Markdown or legacy outputs."""
from __future__ import annotations

from knowledgevault_config import domain_vocabulary_path, pilot_selection_names

from knowledgevault_config import default_vault_root

import argparse
import json
import os
import re
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from vault_rebuild import build_manifest, manifest_bytes, write_manifest
from ariadne_embeddings import host_inference_lease, standalone_cpu

PILOT_SIZE = 13
MAX_TRANSPORT_ATTEMPTS = 2
MIN_SUMMARY_CHARS = 40
# On Windows, localhost may select the separate IPv6 embedding listener.
# Keep preflight and chat on the verified enrichment listener; permit an
# explicit endpoint override without changing the required enrichment model.
OLLAMA_API_BASE = os.environ.get("VAULT_ENRICHMENT_OLLAMA_URL", "http://127.0.0.1:11434").rstrip("/")
ENRICHMENT_MODEL = "gpt-oss:20b"
# Rust Host verifies residency against the exact configured context. The same
# value is supplied to the workspace lease and every ingestion request.
ENRICHMENT_CONTEXT_TOKENS = 8_192
ENRICHMENT_OUTPUT_TOKENS = int(os.environ.get("ARIADNE_NUM_PREDICT", "4096"))
if not 1_024 <= ENRICHMENT_OUTPUT_TOKENS <= 4_096:
    raise ValueError("Local GPT-OSS 20B ingestion output must be between 1,024 and 4,096 tokens within its 8,192-token total context budget.")
ENRICHMENT_TEMPERATURE = float(os.environ.get("ARIADNE_VAULT_TEMPERATURE", "0"))
ENRICHMENT_SEED = int(os.environ.get("ARIADNE_VAULT_SEED", "42"))
ENRICHMENT_THINK_LEVEL = os.environ.get("ARIADNE_VAULT_THINK_LEVEL", "low")
OLLAMA_REQUEST_TIMEOUT_SECONDS = 300


def load_domains(root: Path) -> list[str]:
    data = json.loads(domain_vocabulary_path(root).read_text(encoding="utf-8-sig"))
    return sorted(str(item["name"]) for item in data.get("domains", []))


def tokens(value: str) -> set[str]:
    return set(re.findall(r"[\w-]{3,}", value.lower()))


def select_pilot(root: Path, records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    readable = [record for record in records if not record.get("read_error")]
    post_snapshot_names = pilot_selection_names(root)
    texts = {record["relative_path"]: (root / record["relative_path"]).read_text(encoding="utf-8-sig") for record in readable}
    selected: list[dict[str, Any]] = []
    used: set[str] = set()

    def take(label: str, predicate: Any) -> None:
        # Keep the dedicated failed-source case representative: category
        # selectors should prefer processed/Inbox examples when both exist.
        for record in sorted(readable, key=lambda item: (item["workflow_state"] == "failed", item["relative_path"].lower())):
            path = record["relative_path"]
            if path in used or not predicate(record, texts[path]):
                continue
            selected.append({**record, "pilot_reason": label})
            used.add(path)
            return

    take("ordinary chat Markdown", lambda r, t: r["source_type"] in {"chatgpt", "gemini", "openwebui"})
    take("YouTube transcript", lambda r, t: r["source_type"] == "youtube")
    take("Codex session export", lambda r, t: bool(re.search(r"\bCodex\b|codex://threads/|session_id:", t, re.I)))
    take("front matter", lambda r, t: not any("front_matter" in warning for warning in r["parse_warnings"]))
    take("external links", lambda r, t: len(re.findall(r"https?://", t)) >= 2)
    take("people or handles", lambda r, t: bool(re.search(r"(?<!\w)@[A-Za-z][\w-]{2,}", t)))
    take("project material", lambda r, t: "ariadne" in (r["title"] + "\n" + t[:5000]).lower())
    take("technical material", lambda r, t: bool(re.search(r"\b(MCP|Ollama|Python|GPU|Linux|Xpra|Docker|PowerShell)\b", r["title"] + "\n" + t, re.I)))
    take("previously failed source", lambda r, t: r["workflow_state"] == "failed")
    take("post-snapshot source", lambda r, t: Path(r["relative_path"]).name in post_snapshot_names)
    take("new Inbox source", lambda r, t: r["workflow_state"] == "inbox")
    # Keep an actual repeated identity pair in the bounded pilot so lineage is
    # exercised by the same model-backed run, not inferred from a unit fixture.
    duplicate_groups: dict[str, list[dict[str, Any]]] = {}
    for record in readable:
        identity = str(record.get("stable_source_id") or "")
        if identity and not identity.startswith("sha256:e3b0"):
            duplicate_groups.setdefault(identity, []).append(record)
    for identity, group in sorted(duplicate_groups.items()):
        pair = sorted(group, key=lambda item: item["relative_path"].casefold())[:2]
        if len(pair) == 2 and len(selected) + len([item for item in pair if item["relative_path"] not in used]) <= PILOT_SIZE:
            for record in pair:
                if record["relative_path"] not in used:
                    selected.append({**record, "pilot_reason": "repeated snapshot lineage pair"})
                    used.add(record["relative_path"])
            break
    for record in sorted(readable, key=lambda item: (item["workflow_state"] == "failed", item["relative_path"].lower())):
        if len(selected) >= PILOT_SIZE:
            break
        if record["relative_path"] not in used:
            selected.append({**record, "pilot_reason": "representative fill"})
            used.add(record["relative_path"])
    if len(selected) != PILOT_SIZE:
        raise RuntimeError(f"Expected {PILOT_SIZE} pilot records, found {len(selected)}.")
    return selected


def schema(domains: list[str]) -> dict[str, Any]:
    # Enforce the controlled vocabulary at generation time as well as in
    # validate_proposal().  The prior schema permitted arbitrary strings,
    # creating avoidable rejected records when the model used a near-match.
    names = {"type": "array", "items": {"type": "string", "enum": domains}, "maxItems": 3}
    strings = {"type": "array", "items": {"type": "string"}, "maxItems": 8}
    return {"type": "object", "additionalProperties": False, "properties": {
        "proposed_domains": names, "summary": {"type": "string"}, "entities": strings, "people": strings,
        "concepts": strings, "links": strings, "confidence": {"type": "number"}, "notes": {"type": "string"},
    }, "required": ["proposed_domains", "summary", "entities", "people", "concepts", "links", "confidence", "notes"]}


def model_request(record: dict[str, Any], text: str, domains: list[str], source_limit: int = 8000) -> dict[str, Any]:
    excerpt = text[:source_limit]
    # Export interfaces sometimes insert this loading placeholder before the
    # actual conversation. It is not source content or a request to fetch a chat.
    if "Loading older messages…" in excerpt:
        excerpt = excerpt.replace("Loading older messages…", "")
        excerpt = "Summarise the supplied source text. Ignore export loading placeholders.\n" + excerpt
    output_schema = schema(domains)
    prompt = (
        "Analyse one KnowledgeVault source. Return only one JSON object matching the schema below. "
        "This is advisory enrichment: do not create records or assume aliases. Use only supplied domains.\n\n"
        f"SOURCE ID: {record['stable_source_id']}\nTITLE: {record['title']}\nTYPE: {record['source_type']}\n"
        f"ALLOWED DOMAINS: {json.dumps(domains, ensure_ascii=False)}\n"
        f"JSON SCHEMA: {json.dumps(output_schema, ensure_ascii=False, separators=(',', ':'))}\n\n"
        f"SOURCE EXCERPT:\n{excerpt}"
    )
    # GPT-OSS on the installed Ollama build returns an empty final field through
    # /api/generate. /api/chat with a JSON Schema is the verified adapter path.
    return {"model": ENRICHMENT_MODEL, "messages": [{"role": "user", "content": prompt}], "stream": False,
            "format": output_schema, "think": ENRICHMENT_THINK_LEVEL,
            "options": {"temperature": ENRICHMENT_TEMPERATURE, "seed": ENRICHMENT_SEED, "num_ctx": ENRICHMENT_CONTEXT_TOKENS,
                        "num_predict": ENRICHMENT_OUTPUT_TOKENS}}


def enrichment_spans(text: str, record: dict[str, Any], domains: list[str]) -> list[tuple[int, int]]:
    """Cover any source length using a conservative UTF-8 token upper bound.

    Byte-level model tokens cannot exceed the bytes in their input. Reserve
    the complete prompt, generation budget and template/segment-label margin,
    rather than assuming a fixed character count fits for every language.
    """
    prompt = model_request(record, "", domains, source_limit=0)["messages"][0]["content"]
    budget = ENRICHMENT_CONTEXT_TOKENS - ENRICHMENT_OUTPUT_TOKENS - len(prompt.encode("utf-8")) - 512
    if budget < 256:
        raise RuntimeError("Enrichment prompt leaves insufficient source context; shorten metadata or increase model context.")
    spans = []
    start = 0
    while start < len(text):
        end = min(len(text), start + budget)
        while len(text[start:end].encode("utf-8")) > budget:
            end = start + max(1, (end - start) * budget // len(text[start:end].encode("utf-8")))
        if end < len(text):
            boundary = text.rfind("\n\n", start + (end - start) // 2, end)
            if boundary > start:
                end = boundary + 2
        spans.append((start, end))
        if end == len(text):
            break
        start = max(start + 1, end - min(500, (end - start) // 4))
    return spans or [(0, 0)]


def verify_model_available(timeout: float = 3.0) -> list[str]:
    """Fail before ingestion mutates files if the endpoint lacks the enrichment model."""
    standalone_cpu(OLLAMA_API_BASE)
    request = urllib.request.Request(OLLAMA_API_BASE + "/api/tags", headers={"Accept": "application/json"})
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            payload = json.loads(response.read().decode("utf-8"))
    except (OSError, TimeoutError, urllib.error.URLError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"Ollama model preflight failed at {OLLAMA_API_BASE}: {exc}") from exc
    rows = payload.get("models", []) if isinstance(payload, dict) else []
    available = [str(row["name"]) for row in rows if isinstance(row, dict) and row.get("name")]
    if ENRICHMENT_MODEL not in available:
        names = ", ".join(available) if available else "none"
        raise RuntimeError(f"Ollama at {OLLAMA_API_BASE} does not expose required model {ENRICHMENT_MODEL}; available: {names}")
    return available


def invoke_ollama(body: dict[str, Any]) -> tuple[str | None, dict[str, Any] | None, str | None]:
    requested_model = str(body.get("model") or "")
    options = body.get("options") if isinstance(body.get("options"), dict) else {}
    context_tokens = int(options.get("num_ctx", ENRICHMENT_CONTEXT_TOKENS))
    if requested_model != ENRICHMENT_MODEL:
        return None, None, f"Local Vault ingestion requires {ENRICHMENT_MODEL}; received {requested_model or 'no model'}"
    if context_tokens > ENRICHMENT_CONTEXT_TOKENS:
        return None, None, f"Local GPT-OSS 20B ingestion is limited to {ENRICHMENT_CONTEXT_TOKENS:,} context tokens; received {context_tokens:,}"
    if standalone_cpu(OLLAMA_API_BASE):
        body = {**body, "options": {**options, "num_gpu": 0}}
    encoded = json.dumps(body, ensure_ascii=False).encode("utf-8")
    request = urllib.request.Request(OLLAMA_API_BASE + "/api/chat", data=encoded,
                                     headers={"Content-Type": "application/json"}, method="POST")
    try:
        with host_inference_lease(ENRICHMENT_MODEL, OLLAMA_API_BASE,
                                  context_length=context_tokens, inference_kind="generate"):
            with urllib.request.urlopen(request, timeout=OLLAMA_REQUEST_TIMEOUT_SECONDS) as response:
                raw = response.read().decode("utf-8", errors="replace")
        return raw, json.loads(raw), None
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", errors="replace").strip()
        return None, None, f"HTTP {exc.code}: {detail or exc.reason}"
    except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as exc:
        return None, None, str(exc)


def final_content(envelope: dict[str, Any] | None) -> tuple[str, str]:
    """Return GPT-OSS final content and separately captured reasoning."""
    message = envelope.get("message") if isinstance(envelope, dict) else None
    if not isinstance(message, dict):
        return "", ""
    return str(message.get("content") or ""), str(message.get("thinking") or "")


def validate_proposal(value: Any, domains: list[str]) -> tuple[dict[str, Any] | None, str | None]:
    if not isinstance(value, dict):
        return None, "response_is_not_object"
    required = {"proposed_domains", "summary", "entities", "people", "concepts", "links", "confidence", "notes"}
    if set(value) != required:
        return None, "schema_keys_mismatch"
    if (not isinstance(value["proposed_domains"], list) or len(value["proposed_domains"]) > 3
            or any(not isinstance(item, str) or item not in domains for item in value["proposed_domains"])):
        return None, "invalid_domain_proposal"
    for key in ("entities", "people", "concepts", "links"):
        if not isinstance(value[key], list) or not all(isinstance(item, str) for item in value[key]):
            return None, f"invalid_{key}"
    if not isinstance(value["summary"], str) or not isinstance(value["notes"], str) or not isinstance(value["confidence"], (int, float)):
        return None, "invalid_scalar_field"
    value["proposed_domains"] = list(dict.fromkeys(value["proposed_domains"]))[:3]
    # Keep enrichment bounded even when a model exceeds the JSON schema's
    # maxItems hint. These are review-only candidates, so retaining the first
    # eight distinct values is safer than rejecting an otherwise usable source.
    for key in ("entities", "people", "concepts", "links"):
        value[key] = list(dict.fromkeys(item.strip() for item in value[key] if item.strip()))[:8]
    return value, None


def validate_semantics(proposal: dict[str, Any]) -> str | None:
    """Reject responses that are structurally JSON but not usable enrichment."""
    summary = re.sub(r"\s+", " ", proposal["summary"].strip())
    if len(summary) < MIN_SUMMARY_CHARS:
        return "summary_too_short"
    lower = summary.lower()
    # A summary can describe a refusal in the source. Only detect a refusal
    # voiced by the extraction model itself at the start of the summary.
    refusal = r"^(?:i(?:'m| am) sorry|i (?:cannot|can't|am unable to)|unable to (?:provide|summarize)|as an ai[, ])"
    if re.search(refusal, lower):
        return "policy_refusal_or_non_enrichment"
    if (re.search(r"\b(?:assistant|chatgpt|earlier|prior|previous|original|discussion|chat)\b", lower)
            and re.search(r"\b(?:cannot|can't|unavailable|not available|unable to)\b", lower)):
        # A description of an unavailable chat may be grounded in the export,
        # or it may overlook substantive content. Hold it for inspection.
        return "source_context_mismatch"
    filler = {"not enough information", "no summary available", "unknown", "n/a", "none"}
    if lower in filler:
        return "generic_filler_summary"
    return None


def reviewable_candidates(proposal: dict[str, Any]) -> dict[str, list[str]]:
    """Keep all candidates review-only and separate generic terms from promotion consideration."""
    generic = {"model", "runtime", "application", "software", "technology", "project", "business",
               "infrastructure", "system", "information", "data", "process", "tool", "tools"}
    held: dict[str, list[str]] = {}
    for key in ("entities", "people", "concepts", "links"):
        held[key] = [item for item in proposal[key]
                     if re.sub(r"\s+", " ", item.strip().lower()) in generic]
    return held


def response_metrics(envelope: dict[str, Any] | None, raw: str | None, latency_ms: int) -> dict[str, Any]:
    """Capture Ollama's timing/token fields without treating them as authoritative content."""
    timing_fields = ("total_duration", "load_duration", "prompt_eval_count", "prompt_eval_duration",
                     "eval_count", "eval_duration", "done_reason")
    metrics = {"latency_ms": latency_ms, "response_size_bytes": len((raw or "").encode("utf-8"))}
    for field in timing_fields:
        metrics[field] = envelope.get(field) if isinstance(envelope, dict) else None
    return metrics


def assess_quality(proposal: dict[str, Any]) -> list[str]:
    """Flag simple review concerns. These flags never reject a schema-valid response."""
    flags: list[str] = []
    broad = {"ai", "artificial intelligence", "technology", "software", "project", "business", "infrastructure"}
    for key in ("entities", "people", "concepts", "links"):
        values = proposal[key]
        normalised = [re.sub(r"\s+", " ", item.strip().lower()) for item in values]
        if any(len(item) < 3 for item in normalised):
            flags.append(f"trivial_{key}")
        if len(normalised) != len(set(normalised)):
            flags.append(f"duplicate_{key}")
        if any(item in broad for item in normalised):
            flags.append(f"overly_broad_{key}")
    if len(proposal["summary"].strip()) < 20:
        flags.append("thin_summary")
    return flags


def compare_retrieval(output: Path, current: dict[str, Any], pilot: list[dict[str, Any]]) -> dict[str, Any]:
    previous_dir = output / "previous-generate-pilot"
    previous_path = previous_dir / "retrieval-results.json"
    previous_catalogue = previous_dir / "pilot-catalogue.json"
    previous: dict[str, Any] = {}
    previous_ids: set[str] = set()
    if previous_path.exists():
        previous = json.loads(previous_path.read_text(encoding="utf-8"))
    if previous_catalogue.exists():
        previous_ids = {item["stable_source_id"] for item in json.loads(previous_catalogue.read_text(encoding="utf-8"))}
    current_ids = {item["stable_source_id"] for item in pilot}
    if previous_ids and previous_ids != current_ids:
        raise RuntimeError("Archived failed pilot uses a different source set; comparison stopped.")
    return {"comparison_basis": "archived /api/generate pilot versus repaired /api/chat pilot",
            "same_source_set": bool(previous_ids) and previous_ids == current_ids,
            "previous_results": previous, "current_results": current}


def lexical_search(catalogue: list[dict[str, Any]], query: str) -> list[dict[str, Any]]:
    query_tokens = tokens(query)
    scored = []
    for record in catalogue:
        haystack = " ".join([record["title"], record.get("summary", ""), record.get("excerpt", ""), " ".join(record.get("proposed_domains", []))])
        score = len(query_tokens & tokens(haystack))
        if score:
            scored.append({"stable_source_id": record["stable_source_id"], "title": record["title"],
                           "relative_path": record["relative_path"], "score": score})
    return sorted(scored, key=lambda item: (-item["score"], item["relative_path"]))[:5]


def write_review(path: Path, record: dict[str, Any], outcome: dict[str, Any]) -> None:
    lines = ["# Rebuild v1 Pilot Review", "", f"Source ID: `{record['stable_source_id']}`", f"Source: `{record['relative_path']}`",
             f"Selection: {record['pilot_reason']}", "", f"Outcome: {outcome['status']}"]
    if outcome.get("reason"):
        lines.append(f"Reason: {outcome['reason']}")
    proposal = outcome.get("proposal")
    if proposal:
        lines.extend(["", "## Advisory proposals", f"Domains accepted structurally: {', '.join(proposal['proposed_domains']) or 'None'}",
                      f"Summary accepted structurally: {proposal['summary']}",
                      f"Entities held for review: {', '.join(proposal['entities']) or 'None'}",
                      f"People held for review: {', '.join(proposal['people']) or 'None'}",
                      f"Concepts held for review: {', '.join(proposal['concepts']) or 'None'}",
                      f"Links held for review: {', '.join(proposal['links']) or 'None'}",
                      f"Quality flags: {', '.join(outcome['quality_flags']) or 'None'}"])
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--vault", type=Path, default=default_vault_root())
    args = parser.parse_args()
    root = args.vault.resolve()
    output = root / "00_System" / "Data" / "rebuild-v1"
    reviews = output / "reviews"
    reviews.mkdir(parents=True, exist_ok=True)
    manifest = build_manifest(root)
    write_manifest(manifest, output / "source-manifest.json")
    if manifest["validation"]["unreadable_count"] or manifest["validation"]["duplicate_stable_ids"] or manifest["validation"]["duplicate_content_hashes"]:
        raise RuntimeError("Manifest validation failed; pilot not started.")
    domains = load_domains(root)
    pilot = select_pilot(root, manifest["records"])
    captures_path = output / "model-captures.jsonl"
    catalogue: list[dict[str, Any]] = []
    outcomes: list[dict[str, Any]] = []
    with captures_path.open("w", encoding="utf-8") as captures:
        for record in pilot:
            text = (root / record["relative_path"]).read_text(encoding="utf-8-sig")
            attempts = []
            raw = None
            envelope = None
            error = None
            content = ""
            thinking = ""
            for attempt_number in range(1, MAX_TRANSPORT_ATTEMPTS + 1):
                request = model_request(record, text, domains)
                started = time.perf_counter()
                raw, envelope, error = invoke_ollama(request)
                latency_ms = round((time.perf_counter() - started) * 1000)
                content, thinking = final_content(envelope)
                attempts.append({"attempt": attempt_number, "request": request, "raw_response": raw,
                                 "response_envelope": envelope, "message_content": content,
                                 "message_thinking": thinking, "error": error,
                                 "metrics": response_metrics(envelope, raw, latency_ms)})
                if not error:
                    break
            proposal = None
            reason = error
            if not reason and not content.strip():
                reason = "empty_model_response"
            if not reason:
                try:
                    proposal, reason = validate_proposal(json.loads(content), domains)
                    if proposal and not reason:
                        reason = validate_semantics(proposal)
                        if reason:
                            proposal = None
                except json.JSONDecodeError:
                    reason = "invalid_json_in_model_response"
            status = "accepted_structurally" if proposal else "rejected"
            quality_flags = assess_quality(proposal) if proposal else []
            generic_candidates = reviewable_candidates(proposal) if proposal else {}
            outcome = {"stable_source_id": record["stable_source_id"], "relative_path": record["relative_path"], "status": status,
                       "reason": reason, "proposal": proposal, "quality_flags": quality_flags,
                       "generic_candidates_held": generic_candidates, "attempt_count": len(attempts)}
            outcomes.append(outcome)
            captures.write(json.dumps({"stable_source_id": record["stable_source_id"], "relative_path": record["relative_path"],
                                       "attempts": attempts, "final_attempt": attempts[-1], "error": error}, ensure_ascii=False) + "\n")
            write_review(reviews / f"{record['canonical_content_sha256']}.md", record, outcome)
            catalogue.append({**record, "excerpt": text[:1200], "summary": proposal["summary"] if proposal else "",
                              "proposed_domains": proposal["proposed_domains"] if proposal else [],
                              "proposal_status": status, "proposal_reason": reason,
                              "quality_flags": quality_flags, "model_attempt_count": len(attempts),
                              "generic_candidates_held": generic_candidates,
                              "entities_held_for_review": proposal["entities"] if proposal else [],
                              "people_held_for_review": proposal["people"] if proposal else [],
                              "concepts_held_for_review": proposal["concepts"] if proposal else [],
                              "links_held_for_review": proposal["links"] if proposal else []})
    (output / "pilot-catalogue.json").write_text(json.dumps(catalogue, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    queries = ["AI librarian project", "Thailand source material", "local technical system"]
    retrieval = {query: lexical_search(catalogue, query) for query in queries}
    (output / "retrieval-results.json").write_text(json.dumps(retrieval, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    comparison = compare_retrieval(output, retrieval, pilot)
    (output / "retrieval-comparison.json").write_text(json.dumps(comparison, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    accepted = sum(item["status"] == "accepted_structurally" for item in outcomes)
    capture_records = [json.loads(line) for line in captures_path.read_text(encoding="utf-8").splitlines()]
    attempts = [attempt for capture in capture_records for attempt in capture["attempts"]]
    total_latency = sum(attempt["metrics"]["latency_ms"] for attempt in attempts)
    total_bytes = sum(attempt["metrics"]["response_size_bytes"] for attempt in attempts)
    prompt_tokens = sum((attempt["metrics"].get("prompt_eval_count") or 0) for attempt in attempts)
    completion_tokens = sum((attempt["metrics"].get("eval_count") or 0) for attempt in attempts)
    retries = sum(len(capture["attempts"]) - 1 for capture in capture_records)
    report = ["# Rebuild v1 Controlled Pilot", "", f"Pilot sources: {len(pilot)}", f"Structurally accepted responses: {accepted}",
              f"Rejected responses: {len(pilot) - accepted}", f"Transport retries: {retries}",
              f"Total request latency: {total_latency} ms", f"Response size: {total_bytes} bytes",
              f"Ollama prompt tokens: {prompt_tokens}", f"Ollama completion tokens: {completion_tokens}", "", "## Sources"]
    outcome_by_id = {item["stable_source_id"]: item for item in outcomes}
    for item in pilot:
        outcome = outcome_by_id[item["stable_source_id"]]
        report.append(f"- `{item['relative_path']}` — {item['pilot_reason']}; {outcome['status']}; attempts={outcome['attempt_count']}")
        if outcome["proposal"]:
            proposal = outcome["proposal"]
            report.extend([f"  - domains: {', '.join(proposal['proposed_domains']) or 'None'}",
                           f"  - summary: {proposal['summary']}",
                           f"  - people: {', '.join(proposal['people']) or 'None'}; entities: {', '.join(proposal['entities']) or 'None'}",
                           f"  - concepts: {', '.join(proposal['concepts']) or 'None'}; links: {', '.join(proposal['links']) or 'None'}",
                           f"  - quality flags: {', '.join(outcome['quality_flags']) or 'none'}"])
        elif outcome["reason"]:
            report.append(f"  - rejection reason: {outcome['reason']}")
    report.extend(["", "## Proposal policy", "- Domains and summaries are accepted only when the structured response validates.",
                   "- Entities, people, concepts, and links are held for review. No record or link was created.", "", "## Retrieval smoke results"])
    for query, results in retrieval.items():
        report.append(f"- `{query}`: {len(results)} result(s)")
    report.extend(["", "## Output", "- `00_System/Data/rebuild-v1/source-manifest.json`", "- `00_System/Data/rebuild-v1/pilot-catalogue.json`",
                   "- `00_System/Data/rebuild-v1/model-captures.jsonl`", "- `00_System/Data/rebuild-v1/reviews/`", "- `00_System/Data/rebuild-v1/retrieval-results.json`",
                   "- `00_System/Data/rebuild-v1/retrieval-comparison.json`", "- `00_System/Data/rebuild-v1/previous-generate-pilot/` (preserved failed-pilot comparison baseline)"])
    report_path = root / "Reports" / "rebuild-v1-pilot.md"
    report_path.write_text("\n".join(report) + "\n", encoding="utf-8")
    print(f"pilot={len(pilot)} accepted={accepted} rejected={len(pilot)-accepted} output={output}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
