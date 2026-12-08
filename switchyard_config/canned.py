"""Canned-response sidecar I/O (``canned_responses.json``).

The canned messages cannot live in ``routes.toml`` — the switchyard server
rejects unknown ``[llm_clients.*]`` fields — so they ride in a sidecar
alongside the provider-metadata one, persisted in the same ConfigMap key
space. The sidecar is the source of truth for the *messages*; the synthetic
``switchyard_canned`` provider and its model list in routes.toml are
derived from it (see :func:`switchyard_config.routes.sync_canned_provider`).
"""

from __future__ import annotations

import json
from pathlib import Path

from .models import CANNED_FINISH_REASONS, CannedResponse, canned_model_id


def canned_to_dict(c: CannedResponse) -> dict:
    return {
        "name": c.name,
        "model_id": c.model_id or canned_model_id(c.name),
        "message": c.message,
        "finish_reason": c.finish_reason,
    }


def canned_responses_json(responses: list[CannedResponse]) -> str:
    """Serialize canned responses to the sidecar JSON format.

    Returns ``""`` when there is nothing to persist (the caller then
    removes the file / ConfigMap key rather than storing an empty list).
    """
    if not responses:
        return ""
    payload = {"responses": [canned_to_dict(c) for c in responses]}
    return json.dumps(payload, indent=2, ensure_ascii=False) + "\n"


def canned_responses_from_text(text: str | None) -> list[CannedResponse]:
    """Parse sidecar JSON; unknown shapes and entries are dropped."""
    if not text:
        return []
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    entries = data.get("responses") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return []
    out: list[CannedResponse] = []
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name", "")).strip()
        if not name or name in seen:
            continue
        seen.add(name)
        finish = str(entry.get("finish_reason", "stop"))
        out.append(CannedResponse(
            name=name,
            model_id=str(entry.get("model_id", "")).strip() or canned_model_id(name),
            message=str(entry.get("message", "")),
            finish_reason=finish if finish in CANNED_FINISH_REASONS else "stop",
        ))
    return out


def load_canned_responses(path: Path) -> list[CannedResponse]:
    """Load the sidecar file (empty list when missing or unreadable)."""
    if not path.exists():
        return []
    try:
        return canned_responses_from_text(path.read_text(encoding="utf-8"))
    except OSError:
        return []


def save_canned_responses(responses: list[CannedResponse], path: Path) -> None:
    """Write the sidecar file; removes it when there is nothing to store."""
    text = canned_responses_json(responses)
    if not text:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
