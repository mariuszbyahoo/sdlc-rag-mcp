"""Configuration and protected-path guardrails for the Semantic Kernel autofix loop."""

from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatch
from pathlib import Path

PROTECTED_PATH_PATTERNS: tuple[str, ...] = (
    ".env",
    ".env.*",
    "candidate.json",
    "pw_chrome_profile/*",
    "*/pw_chrome_profile/*",
    "*.db",
    "*.pdf",
    "src/browser/safety.py",
)


@dataclass(frozen=True)
class AutoFixConfig:
    """Validated runtime settings for ``AutoFixRunner``."""

    max_attempts: int = 2
    dry_run: bool = True
    max_test_output_lines: int = 80
    max_file_slice_lines: int = 120

    def __post_init__(self) -> None:
        if isinstance(self.max_attempts, bool) or self.max_attempts < 1:
            raise ValueError(f"max_attempts must be >= 1, got {self.max_attempts!r}.")
        if isinstance(self.max_test_output_lines, bool) or self.max_test_output_lines < 10:
            raise ValueError(
                f"max_test_output_lines must be >= 10, got {self.max_test_output_lines!r}."
            )
        if isinstance(self.max_file_slice_lines, bool) or self.max_file_slice_lines < 1:
            raise ValueError(
                f"max_file_slice_lines must be >= 1, got {self.max_file_slice_lines!r}."
            )


def is_protected_path(rel_posix_path: str) -> bool:
    """Return True when ``rel_posix_path`` matches any protected guardrail pattern."""
    cleaned = rel_posix_path.strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return True
    name = Path(cleaned).name
    for pattern in PROTECTED_PATH_PATTERNS:
        if fnmatch(cleaned, pattern) or fnmatch(name, pattern):
            return True
    return False
