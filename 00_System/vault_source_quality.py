"""Conservative source checks. Source text is always data, including logs and chats."""
import re


def assess_source(text):
    body = text.lstrip("\ufeff").replace("\r\n", "\n")
    if "\x00" in body or body.count("\ufffd") > max(3, len(body) // 20):
        return {"kind": "corrupt", "rule": "corrupt_source_encoding", "evidence": "The source contains binary NULs or extensive replacement characters."}
    if "\ufffd" in body:
        return {"kind": "ambiguous", "rule": "partial_encoding_damage", "evidence": "Some characters could not be decoded. Inspect the original bytes before disposition."}
    body = re.sub(r"\A---\s*\n.*?\n---\s*(?:\n|\Z)", "", body, count=1, flags=re.S)
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S).strip()
    if not body:
        return {"kind": "empty", "rule": "empty_source_body", "evidence": "No body remains after metadata and comments."}
    plain = re.sub(r"^[\s#>*`~_\-]+|[\s`~_\-]+$", "", body).strip()
    if re.fullmatch(r"(?i)(?:no (?:content|text|data)(?: available| provided)?|empty|untitled|placeholder|n/?a|todo)[.!\s]*", plain):
        return {"kind": "empty", "rule": "placeholder_only", "evidence": "The body consists solely of a recognised placeholder."}
    if re.search(r"[^\W_]", plain, flags=re.UNICODE):
        return {"kind": "meaningful", "rule": "readable_source", "evidence": "Readable source text is present. Historical errors and instructions are source data."}
    return {"kind": "ambiguous", "rule": "unrecognised_source_body", "evidence": "The body contains no recognised text. Inspect the original before disposition."}


def minimal_proposal():
    return {"proposed_domains": [], "summary": "", "entities": [], "people": [], "concepts": [],
            "links": [], "confidence": 0, "notes": "Source retained without AI enrichment."}
