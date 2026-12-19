"""Redacted per-domain notes stored in a local JSON playbook."""

from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from sdlc_rag_mcp.redactor import redact_sensitive_text

DEFAULT_PLAYBOOK_PATH = Path(".cache/domain_playbooks.json")


def normalize_domain(url_or_domain: str) -> str:
    """Normalize a URL or hostname to lowercase root host without scheme, ``www.``, or port."""
    raw = (url_or_domain or "").strip()
    if not raw:
        return ""
    candidate = raw if "://" in raw else f"https://{raw}"
    parsed = urlparse(candidate)
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if host.startswith("www."):
        host = host[4:]
    return host


def _load_playbooks(playbook_path: Path) -> dict[str, dict[str, Any]]:
    if not playbook_path.is_file():
        return {}
    try:
        payload = json.loads(playbook_path.read_text(encoding="utf-8"))
        return payload if isinstance(payload, dict) else {}
    except Exception:
        return {}


def _save_playbooks(playbook_path: Path, data: dict[str, dict[str, Any]]) -> None:
    playbook_path.parent.mkdir(parents=True, exist_ok=True)
    playbook_path.write_text(
        json.dumps(data, indent=2, ensure_ascii=False, sort_keys=True),
        encoding="utf-8",
    )


def record_domain_hint(
    domain: str,
    *,
    requires_login: bool | None = None,
    note: str = "",
    playbook_path: Path = DEFAULT_PLAYBOOK_PATH,
) -> dict[str, Any]:
    """Persist a redacted domain playbook entry in ``.cache/domain_playbooks.json``."""
    norm_domain = normalize_domain(domain)
    if not norm_domain:
        raise ValueError("Domain cannot be empty.")

    store = _load_playbooks(playbook_path)
    existing = store.get(norm_domain)
    entry: dict[str, Any] = (
        dict(existing)
        if isinstance(existing, dict)
        else {"requires_login": False, "notes": [], "updated_at": ""}
    )
    if not isinstance(entry.get("notes"), list):
        entry["notes"] = []

    if requires_login is not None:
        entry["requires_login"] = bool(requires_login)

    clean_note = redact_sensitive_text((note or "").strip())
    if clean_note and clean_note not in entry["notes"]:
        entry["notes"].append(clean_note)

    entry["updated_at"] = datetime.now(timezone.utc).isoformat()
    store[norm_domain] = entry
    _save_playbooks(playbook_path, store)
    return {"domain": norm_domain, **entry}
