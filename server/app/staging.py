from __future__ import annotations

import difflib
import json
import re
import uuid
from pathlib import Path
from typing import Any

from .db import sha256_text
from .security import sanitize_project_id

_FENCE_RE = re.compile(r"^```[a-zA-Z0-9_+-]*\n(.*?)\n```\s*$", re.DOTALL)
_LEADING_PROSE_FENCE_RE = re.compile(
    r"^.{0,300}?\n```[a-zA-Z0-9_+-]*\r?\n(.*?)\r?\n```\s*$",
    re.DOTALL,
)
_UNCLOSED_FENCE_RE = re.compile(r"^.{0,300}?```[a-zA-Z0-9_+-]*\r?\n(.*)$", re.DOTALL)


def extract_file_content(raw_output: str) -> str:
    """Strip outer markdown code fences (including brief leading chatter) from LLM file output."""
    text = raw_output.strip("\r\n")
    m = _FENCE_RE.match(text)
    if m:
        return m.group(1) + "\n"
    m2 = _LEADING_PROSE_FENCE_RE.match(text)
    if m2:
        return m2.group(1) + "\n"
    m3 = _UNCLOSED_FENCE_RE.match(text)
    if m3:
        return m3.group(1).rstrip("\r\n") + "\n"
    if not raw_output.endswith("\n") and raw_output:
        return raw_output + "\n"
    return raw_output


def compute_unified_diff(original: str, updated: str, file_path: str) -> tuple[str, dict[str, int]]:
    """Compute unified diff and added/removed line stats."""
    orig_lines = original.splitlines(keepends=True)
    upd_lines = updated.splitlines(keepends=True)
    diff_lines = list(
        difflib.unified_diff(
            orig_lines,
            upd_lines,
            fromfile=f"a/{file_path}",
            tofile=f"b/{file_path}",
            lineterm="",
        )
    )
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))
    diff_text = "\n".join(ln.rstrip("\r\n") for ln in diff_lines)
    return diff_text, {"added": added, "removed": removed}


def new_job_id() -> str:
    return uuid.uuid4().hex[:12]


class StagingStore:
    """Project-isolated filesystem staging store for diffs and metadata."""

    def __init__(self, base_dir: str | Path) -> None:
        self.base_dir = Path(base_dir)
        self.base_dir.mkdir(parents=True, exist_ok=True)

    def write_stage_files(
        self,
        *,
        project_id: str,
        job_id: str,
        file_path: str,
        staged_content: str,
        diff_text: str,
        meta: dict[str, Any],
    ) -> Path:
        pid = sanitize_project_id(project_id)
        job_dir = self.base_dir / pid / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / "staged.txt").write_text(staged_content, encoding="utf-8")
        (job_dir / "patch.diff").write_text(diff_text, encoding="utf-8")
        (job_dir / "meta.json").write_text(
            json.dumps({"file_path": file_path, "staged_sha256": sha256_text(staged_content), **meta}, indent=2),
            encoding="utf-8",
        )
        return job_dir
