"""Reliable source dates, kept separate from capture and filesystem timestamps."""
from __future__ import annotations

import re
from datetime import date
from typing import Any


def parse_source_date(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    value = value.strip()
    match = re.match(r"^(\d{4})-(\d{2})-(\d{2})(?=$|[T ,])", value)
    if match:
        parts = tuple(map(int, match.groups()))
    else:
        # Native conversation exports use Australian day/month/year dates.
        match = re.match(r"^(\d{1,2})/(\d{1,2})/(\d{4})(?=$|[ ,])", value)
        if not match:
            return None
        day, month, year = map(int, match.groups())
        parts = (year, month, day)
    try:
        return date(*parts)
    except ValueError:
        return None


def reliable_source_date(record: dict[str, Any]) -> dict[str, str] | None:
    chronology = record.get("chronology") or {}
    for role, fields in (
        ("published_or_occurred", {"published_at", "published", "Published", "Video published"}),
        ("created_or_captured", {"created_at", "created", "Created"}),
    ):
        entry = chronology.get(role)
        if not isinstance(entry, dict):
            continue
        provenance = entry.get("provenance", "")
        kind, _, field = provenance.partition(":")
        if kind not in {"front_matter", "markdown_header"} or field not in fields:
            continue
        # Obsidian web clippings use `created` for the local clipping date.
        if kind == "front_matter" and field == "created" and record.get("source_type") in {"web", "youtube", "facebook"}:
            continue
        parsed = parse_source_date(entry.get("value"))
        if parsed:
            return {"value": parsed.isoformat(), "provenance": provenance}
    return None


def normalized_chronology(record: dict[str, Any]) -> dict[str, Any]:
    source = reliable_source_date(record)
    return {**(record.get("chronology") or {}), "status": "dated" if source else "undated", "source_date": source}


def date_bounds(arguments: dict[str, Any]) -> tuple[date | None, date | None]:
    bounds = []
    for name in ("date_from", "date_to"):
        value = arguments.get(name)
        if value is None:
            bounds.append(None)
            continue
        if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}", value) or not parse_source_date(value):
            raise ValueError(f"'{name}' must be a valid YYYY-MM-DD date.")
        bounds.append(parse_source_date(value))
    lower, upper = bounds
    if lower and upper and lower > upper:
        raise ValueError("'date_from' must not be after 'date_to'.")
    return lower, upper


def matches_dates(record: dict[str, Any], bounds: tuple[date | None, date | None]) -> bool:
    lower, upper = bounds
    if lower is None and upper is None:
        return True
    source = reliable_source_date(record)
    if source is None:
        return False
    value = date.fromisoformat(source["value"])
    return (lower is None or value >= lower) and (upper is None or value <= upper)
