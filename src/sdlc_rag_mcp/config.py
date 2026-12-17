"""Project profile configuration and YAML loader."""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

DEFAULT_MAX_LOG_FILES = 5


class ProfileConfigError(ValueError):
    """Raised when a project profile YAML is invalid or malformed."""


@dataclass(frozen=True)
class ProjectProfile:
    """Validated project profile describing logs, state DB, docs, and SQL presets."""

    name: str
    project_root: Path
    logs_dir: Path
    state_db_path: Path | None = None
    docs_path: Path | None = None
    max_log_files: int = DEFAULT_MAX_LOG_FILES
    allowed_sql_presets: dict[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        if not isinstance(self.name, str) or not self.name.strip():
            raise ProfileConfigError("ProjectProfile.name must be a non-empty string.")
        object.__setattr__(self, "name", self.name.strip())

        if isinstance(self.max_log_files, bool) or not isinstance(self.max_log_files, int) or self.max_log_files < 1:
            raise ProfileConfigError(
                f"ProjectProfile.max_log_files must be an integer >= 1, got {self.max_log_files!r}."
            )

        object.__setattr__(self, "project_root", Path(self.project_root))
        object.__setattr__(self, "logs_dir", Path(self.logs_dir))
        if self.state_db_path is not None:
            object.__setattr__(self, "state_db_path", Path(self.state_db_path))
        if self.docs_path is not None:
            object.__setattr__(self, "docs_path", Path(self.docs_path))

        if not isinstance(self.allowed_sql_presets, dict):
            raise ProfileConfigError("ProjectProfile.allowed_sql_presets must be a mapping.")

        normalized_presets: dict[str, str] = {}
        for key, sql in self.allowed_sql_presets.items():
            if not isinstance(key, str) or not key.strip():
                raise ProfileConfigError("SQL preset name must be a non-empty string.")
            if not isinstance(sql, str) or not sql.strip():
                raise ProfileConfigError(f"SQL preset '{key}' must be a non-empty SQL string.")
            normalized_presets[key.strip()] = sql.strip()
        object.__setattr__(self, "allowed_sql_presets", normalized_presets)


def _validate_project_name(project_name: str) -> str:
    cleaned = project_name.strip()
    if not cleaned or "/" in cleaned or "\\" in cleaned or ".." in cleaned:
        raise ProfileConfigError(f"Invalid project profile name: {project_name!r}")
    return cleaned


def _resolve_profile_file(profiles_dir: Path, project_name: str) -> Path:
    base = profiles_dir.resolve()
    for ext in (".yaml", ".yml"):
        candidate = base / f"{project_name}{ext}"
        if candidate.is_file():
            return candidate
    raise FileNotFoundError(
        f"Project profile '{project_name}' not found in {base} (.yaml or .yml)."
    )


def _resolve_path(raw_value: Any, *, base_dir: Path, field_name: str) -> Path:
    if not isinstance(raw_value, str) or not raw_value.strip():
        raise ProfileConfigError(f"Profile field '{field_name}' must be a non-empty path string.")
    candidate = Path(raw_value.strip())
    if candidate.is_absolute():
        return candidate.resolve()
    return (base_dir / candidate).resolve()


def _resolve_optional_path(raw_value: Any, *, base_dir: Path, field_name: str) -> Path | None:
    if raw_value is None:
        return None
    if isinstance(raw_value, str) and not raw_value.strip():
        return None
    return _resolve_path(raw_value, base_dir=base_dir, field_name=field_name)


def load_project_profile(profiles_dir: Path, project_name: str) -> ProjectProfile:
    """Load and validate a ``ProjectProfile`` from ``<profiles_dir>/<project_name>.yaml``."""
    safe_name = _validate_project_name(project_name)
    profile_path = _resolve_profile_file(Path(profiles_dir), safe_name)

    try:
        raw_text = profile_path.read_text(encoding="utf-8")
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise ProfileConfigError(f"Failed to parse YAML profile {profile_path}: {exc}") from exc

    if not isinstance(data, dict):
        raise ProfileConfigError(f"Profile {profile_path} must contain a YAML mapping at root.")

    raw_name = data.get("name", safe_name)
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ProfileConfigError(f"Profile {profile_path} field 'name' must be a non-empty string.")

    repo_base = profile_path.parent.parent.resolve()
    project_root = _resolve_path(
        data.get("project_root"),
        base_dir=repo_base,
        field_name="project_root",
    )
    logs_dir = _resolve_path(
        data.get("logs_dir", "logs"),
        base_dir=project_root,
        field_name="logs_dir",
    )
    state_db_path = _resolve_optional_path(
        data.get("state_db_path"),
        base_dir=project_root,
        field_name="state_db_path",
    )
    docs_path = _resolve_optional_path(
        data.get("docs_path"),
        base_dir=project_root,
        field_name="docs_path",
    )

    max_log_files = data.get("max_log_files", DEFAULT_MAX_LOG_FILES)
    raw_presets = data.get("allowed_sql_presets")
    if raw_presets is None:
        raw_presets = {}
    if not isinstance(raw_presets, dict):
        raise ProfileConfigError(
            f"Profile {profile_path} field 'allowed_sql_presets' must be a mapping."
        )

    return ProjectProfile(
        name=raw_name.strip(),
        project_root=project_root,
        logs_dir=logs_dir,
        state_db_path=state_db_path,
        docs_path=docs_path,
        max_log_files=max_log_files,
        allowed_sql_presets=raw_presets,
    )
