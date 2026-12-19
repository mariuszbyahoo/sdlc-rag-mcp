"""Optional tool plugins loaded from the ``SDLC_RAG_PLUGINS`` environment variable."""

from __future__ import annotations

import importlib
import logging
import os
from typing import Any

from sdlc_rag_mcp.redactor import redact_sensitive_text

PLUGINS_ENV_VAR = "SDLC_RAG_PLUGINS"

logger = logging.getLogger(__name__)


def load_plugins(mcp: Any) -> list[str]:
    """Import each listed module and call its ``register(mcp)``; log and skip any that fail."""
    loaded: list[str] = []
    for name in (part.strip() for part in os.environ.get(PLUGINS_ENV_VAR, "").split(",")):
        if not name:
            continue
        try:
            importlib.import_module(name).register(mcp)
        # SystemExit: a module that runs a script on import must not stop the server.
        except (Exception, SystemExit) as exc:
            logger.warning(
                "Plugin %s failed to load, skipping it: %s: %s",
                name,
                type(exc).__name__,
                redact_sensitive_text(str(exc)),
            )
        else:
            loaded.append(name)
    return loaded
