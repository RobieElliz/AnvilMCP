from __future__ import annotations

import fnmatch
import hmac
import os
import re
from pathlib import Path

from fastapi import Header, HTTPException, status

IGNORED_DIRS = {
    ".git",
    "node_modules",
    "__pycache__",
    ".venv",
    "venv",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".worker_staging",
    "dist",
    "build",
    ".next",
    ".turbo",
}

SECRET_FILE_PATTERNS = [
    ".env",
    ".env.*",
    "*.pem",
    "*.key",
    "*.pfx",
    "*.p12",
    "*.jks",
    "id_rsa*",
    "id_ed25519*",
    "id_ecdsa*",
    "credentials*.json",
    "*secret*",
    "*.tfstate*",
    ".npmrc",
    ".pypirc",
    "package-lock.json",
    "pnpm-lock.yaml",
    "yarn.lock",
    "uv.lock",
    "cargo.lock",
    "poetry.lock",
    "*.min.js",
    "*.min.css",
    "*.map",
]

BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".a", ".lib",
    ".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".class", ".jar",
    ".woff", ".woff2", ".ttf", ".otf", ".eot",
    ".mp4", ".mov", ".avi", ".mkv", ".mp3", ".wav", ".flac", ".ogg",
    ".stl", ".step", ".stp", ".3mf", ".f3d",
}

_PROJECT_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,63}$")


def sanitize_project_id(project_id: str | None) -> str:
    """Normalize and validate a project_id slug to prevent path traversal."""
    if not project_id:
        return "default"
    cleaned = project_id.strip().replace(" ", "-")
    if not _PROJECT_ID_RE.match(cleaned) or ".." in cleaned:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid project_id '{project_id}'. Use alphanumeric, '.', '_', '-' only.",
        )
    return cleaned


def is_secret_or_ignored_path(rel_path: str) -> bool:
    """Return True if the relative path is a secret, ignored directory, or binary file."""
    norm = rel_path.replace("\\", "/").lstrip("/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return True
    parts = [p for p in norm.split("/") if p]
    for part in parts[:-1]:
        if part in IGNORED_DIRS:
            return True
    filename = parts[-1]
    if filename in IGNORED_DIRS:
        return True
    lower_name = filename.lower()
    for pattern in SECRET_FILE_PATTERNS:
        if fnmatch.fnmatch(lower_name, pattern):
            return True
    ext = Path(lower_name).suffix
    if ext in BINARY_EXTENSIONS:
        return True
    return False


def safe_join(base: Path, rel: str) -> Path:
    """Safely join a relative path to base, rejecting traversal outside base."""
    resolved_base = base.resolve()
    candidate = (resolved_base / rel).resolve()
    if candidate != resolved_base and resolved_base not in candidate.parents:
        raise ValueError(f"Path traversal blocked: {rel}")
    return candidate


def verify_bearer_token(authorization: str | None = Header(default=None)) -> str:
    """FastAPI dependency enforcing Authorization: Bearer <ANVIL_API_TOKEN>."""
    expected = (os.getenv("ANVIL_API_TOKEN") or os.getenv("WORKER_API_TOKEN") or "").strip()
    if not expected:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail="ANVIL_API_TOKEN is not configured on the server.",
        )
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing or invalid Authorization Bearer header.",
        )
    provided = authorization[len("Bearer "):].strip()
    if not hmac.compare_digest(provided, expected):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid bearer token.",
        )
    return provided
