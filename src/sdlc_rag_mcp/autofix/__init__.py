"""Autofix loop: direct google-genai calls, guarded patching, git isolation."""

from sdlc_rag_mcp.autofix.config import PROTECTED_PATH_PATTERNS, AutoFixConfig
from sdlc_rag_mcp.autofix.plugins import (
    CodeContextPlugin,
    CodePatchPlugin,
    DiagnosticsPlugin,
    VerificationPlugin,
)
from sdlc_rag_mcp.autofix.runner import AutoFixRunner

__all__ = [
    "AutoFixConfig",
    "AutoFixRunner",
    "CodeContextPlugin",
    "CodePatchPlugin",
    "DiagnosticsPlugin",
    "PROTECTED_PATH_PATTERNS",
    "VerificationPlugin",
]
