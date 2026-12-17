"""Profile-driven configuration and ignore rules for the multi-project Development RAG."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from sdlc_rag_mcp.config import ProjectProfile

DEFAULT_CHROMA_DIR = Path(".cache/dev_rag_chroma")
DEFAULT_COLLECTION_NAME = "job_hunter_dev"
DEFAULT_INCLUDE_DIRS: tuple[str, ...] = ("src", "tests")
DEFAULT_INCLUDE_FILES: tuple[str, ...] = ("docs/SYSTEM_REFERENCE.md", "AGENTS.md")
DEFAULT_LOGS_DIR = "logs"

_COLLECTION_SANITIZE_RE = re.compile(r"[^a-zA-Z0-9_]+")

DEFAULT_IGNORED_DIRS: frozenset[str] = frozenset(
    {
        "pw_chrome_profile",
        ".venv",
        "venv",
        "__pycache__",
        ".git",
        ".cache",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
    }
)
DEFAULT_IGNORED_FILES: frozenset[str] = frozenset(
    {
        ".env",
        "candidate.json",
        "cv.txt",
        "vault.key",
        "credentials.enc",
    }
)
DEFAULT_IGNORED_SUFFIXES: frozenset[str] = frozenset(
    {
        ".pdf",
        ".db",
        ".sqlite",
        ".sqlite3",
        ".key",
        ".enc",
        ".pyc",
        ".pyo",
        ".png",
        ".jpg",
        ".jpeg",
        ".zip",
        ".whl",
    }
)


def derive_collection_name(project_name: str) -> str:
    """Derive a valid, isolated ChromaDB collection name from a project profile name."""
    slug = _COLLECTION_SANITIZE_RE.sub("_", project_name.strip().lower()).strip("_")
    if not slug:
        return DEFAULT_COLLECTION_NAME
    return f"{slug}_dev"


@dataclass(frozen=True)
class DevRagConfig:
    """Immutable configuration controlling which project files are indexed into ChromaDB."""

    project_root: Path = Path(".")
    chroma_dir: Path = DEFAULT_CHROMA_DIR
    collection_name: str = DEFAULT_COLLECTION_NAME
    include_dirs: tuple[str, ...] = DEFAULT_INCLUDE_DIRS
    include_files: tuple[str, ...] = DEFAULT_INCLUDE_FILES
    logs_dir: str = DEFAULT_LOGS_DIR
    ignored_dirs: frozenset[str] = DEFAULT_IGNORED_DIRS
    ignored_files: frozenset[str] = DEFAULT_IGNORED_FILES
    ignored_suffixes: frozenset[str] = DEFAULT_IGNORED_SUFFIXES

    @classmethod
    def from_profile(
        cls,
        profile: ProjectProfile,
        *,
        chroma_dir: Path | None = None,
    ) -> DevRagConfig:
        """Build an isolated ``DevRagConfig`` from a validated ``ProjectProfile``."""
        default_server_chroma = Path(__file__).resolve().parents[3] / DEFAULT_CHROMA_DIR
        resolved_chroma = Path(chroma_dir) if chroma_dir is not None else default_server_chroma

        include_files = list(profile.rag_include_files)
        if profile.docs_path is not None:
            try:
                rel_doc = profile.docs_path.resolve().relative_to(
                    profile.project_root.resolve()
                ).as_posix()
            except ValueError:
                rel_doc = str(profile.docs_path)
            if rel_doc not in include_files:
                include_files.append(rel_doc)

        collection = profile.rag_collection_name or derive_collection_name(profile.name)
        return cls(
            project_root=profile.project_root,
            chroma_dir=resolved_chroma,
            collection_name=collection,
            include_dirs=profile.rag_include_dirs,
            include_files=tuple(include_files),
            logs_dir=str(profile.logs_dir),
        )

    def resolved_chroma_dir(self) -> Path:
        """Return absolute path to the persistent ChromaDB directory."""
        if self.chroma_dir.is_absolute():
            return self.chroma_dir.resolve()
        return (self.project_root / self.chroma_dir).resolve()

    def resolved_logs_dir(self) -> Path:
        """Return absolute path to the runtime logs directory."""
        logs_path = Path(self.logs_dir)
        if logs_path.is_absolute():
            return logs_path.resolve()
        return (self.project_root / logs_path).resolve()

    def is_ignored_path(self, path: Path) -> bool:
        """Return True when ``path`` must never be indexed (secrets, profiles, PDFs, DBs)."""
        try:
            rel = path.resolve().relative_to(self.project_root.resolve())
            parts = rel.parts
        except ValueError:
            parts = path.parts

        for part in parts[:-1]:
            if part in self.ignored_dirs:
                return True

        name = path.name
        if name in self.ignored_dirs or name in self.ignored_files:
            return True
        if name.startswith(".env.") and name != ".env.example":
            return True
        if path.suffix.lower() in self.ignored_suffixes:
            return True
        return False
