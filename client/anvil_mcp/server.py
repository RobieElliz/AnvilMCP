from __future__ import annotations

import asyncio
import fnmatch
import hashlib
import json
import os
import py_compile
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import httpx
import yaml
from mcp.types import ToolAnnotations
try:
    from mcp.server.mcpserver import MCPServer as FastMCP
except ImportError:
    from mcp.server.fastmcp import FastMCP

try:
    from . import agent_tools, downstream, forge_runner
except ImportError:
    import agent_tools  # type: ignore[no-redef]
    import downstream  # type: ignore[no-redef]
    import forge_runner  # type: ignore[no-redef]

mcp = FastMCP("anvil-mcp")

DEFAULT_URLS = [
    "http://127.0.0.1:8787",
]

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


def _worker_urls() -> list[str]:
    raw = (os.getenv("ANVIL_WORKER_URLS") or os.getenv("PVE_WORKER_URLS") or "").strip()
    if not raw:
        return DEFAULT_URLS
    return [u.strip().rstrip("/") for u in raw.split(",") if u.strip()]


def _auth_headers() -> dict[str, str]:
    token = (os.getenv("ANVIL_API_TOKEN") or os.getenv("WORKER_API_TOKEN") or "").strip()
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _sanitize_project_id(project_id: str | None, fallback_root: str | None = None) -> str:
    if project_id and project_id.strip():
        cleaned = project_id.strip().replace(" ", "-")
        if _PROJECT_ID_RE.match(cleaned) and ".." not in cleaned:
            return cleaned
    if fallback_root:
        name = Path(fallback_root).resolve().name
        cleaned = re.sub(r"[^a-zA-Z0-9._-]", "-", name).strip("-")
        if cleaned:
            return cleaned[:64]
    return "default"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _is_secret_or_ignored(rel_path: str) -> bool:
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
    lower = filename.lower()
    for pat in SECRET_FILE_PATTERNS:
        if fnmatch.fnmatch(lower, pat):
            return True
    if Path(lower).suffix in BINARY_EXTENSIONS:
        return True
    return False


def _truncate_file_content(text: str, max_file_bytes: int) -> tuple[str, bool]:
    """Keep head (70%) + tail (25%) of oversized files so one large file doesn't blow up the prompt."""
    encoded = text.encode("utf-8", errors="replace")
    if max_file_bytes <= 0 or len(encoded) <= max_file_bytes:
        return text, False
    lines = text.splitlines()
    if len(lines) <= 20:
        head_bytes = int(max_file_bytes * 0.7)
        tail_bytes = int(max_file_bytes * 0.25)
        head = encoded[:head_bytes].decode("utf-8", errors="replace")
        tail = encoded[-tail_bytes:].decode("utf-8", errors="replace")
        return f"{head}\n... [truncated oversized single-line/short file] ...\n{tail}", True

    avg_line = max(len(encoded) / len(lines), 1)
    keep_head = max(int((max_file_bytes * 0.7) / avg_line), 10)
    keep_tail = max(int((max_file_bytes * 0.25) / avg_line), 5)
    if keep_head + keep_tail >= len(lines):
        return text, False
    omitted = len(lines) - keep_head - keep_tail
    combined = (
        "\n".join(lines[:keep_head])
        + f"\n\n... [truncated {omitted} lines to fit per-file budget] ...\n\n"
        + "\n".join(lines[-keep_tail:])
    )
    return combined, True


def _matches_any_glob(rel_path: str, patterns: list[str] | None) -> bool:
    if not patterns:
        return False
    norm = rel_path.replace("\\", "/")
    name = Path(norm).name
    for pat in patterns:
        p = pat.replace("\\", "/")
        if fnmatch.fnmatch(norm, p) or fnmatch.fnmatch(name, p):
            return True
    return False


def _collect_local_files(
    root_dir: str,
    globs: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    max_bytes: int = 380_000,
    max_files: int = 80,
    max_file_bytes: int = 65_536,
) -> tuple[list[dict[str, str]], list[str]]:
    base = Path(root_dir).expanduser().resolve()
    if not base.exists():
        raise FileNotFoundError(f"Path does not exist: {root_dir}")

    patterns = globs if globs else ["**/*"]
    seen: set[Path] = set()
    candidates: list[Path] = []

    if base.is_file():
        candidates = [base]
        base = base.parent
    else:
        for pat in patterns:
            for p in sorted(base.glob(pat)):
                if p.is_file() and p not in seen:
                    seen.add(p)
                    candidates.append(p)

    collected: list[dict[str, str]] = []
    skipped: list[str] = []
    total_bytes = 0

    for path in candidates:
        if len(collected) >= max_files or total_bytes >= max_bytes:
            break
        try:
            rel = path.relative_to(base).as_posix()
        except ValueError:
            rel = path.name
        if _is_secret_or_ignored(rel) or _matches_any_glob(rel, exclude_globs):
            skipped.append(rel)
            continue
        try:
            raw = path.read_bytes()
        except OSError:
            skipped.append(rel)
            continue
        if b"\x00" in raw[:1024]:
            skipped.append(rel)
            continue
        text = raw.decode("utf-8", errors="replace")
        text, was_trimmed = _truncate_file_content(text, max_file_bytes)
        text_bytes = len(text.encode("utf-8", errors="replace"))
        if total_bytes + text_bytes > max_bytes:
            skipped.append(f"{rel} (size budget)")
            continue
        total_bytes += text_bytes
        collected.append({"path": rel, "content": text})
        if was_trimmed:
            skipped.append(f"{rel} (trimmed to {max_file_bytes}B)")

    return collected, skipped


def _run_syntax_check(staged_file: Path, target_rel: str) -> str:
    ext = Path(target_rel).suffix.lower()
    try:
        if ext == ".py":
            py_compile.compile(str(staged_file), doraise=True)
            return "py_compile: ok"
        if ext == ".json":
            json.loads(staged_file.read_text(encoding="utf-8"))
            return "json: ok"
        if ext in {".yml", ".yaml"}:
            yaml.safe_load(staged_file.read_text(encoding="utf-8"))
            return "yaml: ok"
        if ext in {".js", ".mjs"} and shutil.which("node"):
            res = subprocess.run(
                ["node", "--check", str(staged_file)],
                capture_output=True,
                text=True,
                timeout=10,
            )
            return "node --check: ok" if res.returncode == 0 else f"node --check: FAIL ({res.stderr.strip()[:200]})"
        return "syntax_check: skipped (no checker for extension)"
    except Exception as exc:
        return f"syntax_check: FAIL ({type(exc).__name__}: {exc})"


def _stage_locally(
    *,
    project_root: str,
    project_id: str,
    job_id: str,
    rel_file_path: str,
    base_sha256: str,
    staged_content: str,
    diff_text: str,
) -> tuple[Path, str]:
    root = Path(project_root).expanduser().resolve()
    target_abs = (root / rel_file_path).resolve()
    if root != target_abs and root not in target_abs.parents:
        raise ValueError(f"Target path escapes project_root: {rel_file_path}")

    stage_dir = root / ".worker_staging" / project_id / job_id
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged_file = stage_dir / f"staged{Path(rel_file_path).suffix or '.txt'}"
    staged_file.write_text(staged_content, encoding="utf-8")
    (stage_dir / "patch.diff").write_text(diff_text, encoding="utf-8")
    (stage_dir / "meta.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "project_id": project_id,
                "project_root": str(root),
                "rel_file_path": rel_file_path,
                "abs_target_path": str(target_abs),
                "base_sha256": base_sha256,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    lint_status = _run_syntax_check(staged_file, rel_file_path)
    return stage_dir, lint_status


async def _request(
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    timeout: float = 120.0,
) -> tuple[str, dict[str, Any]]:
    urls = _worker_urls()
    errors: list[str] = []
    headers = _auth_headers()

    for idx, base_url in enumerate(urls):
        # Fast connect timeout on first (LAN) URL so Tailscale failover is snappy when remote
        conn_timeout = 2.5 if idx == 0 and len(urls) > 1 else 6.0
        client_timeout = httpx.Timeout(timeout, connect=conn_timeout)
        try:
            async with httpx.AsyncClient(timeout=client_timeout) as client:
                resp = await client.request(
                    method,
                    f"{base_url}{path}",
                    headers=headers,
                    json=json_body,
                    params=params,
                )
            if resp.status_code >= 400:
                raise RuntimeError(f"HTTP {resp.status_code} from {base_url}{path}: {resp.text[:400]}")
            return base_url, resp.json()
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ReadTimeout) as exc:
            errors.append(f"{base_url} -> {type(exc).__name__}: {exc}")
            continue

    raise RuntimeError("All pve-worker endpoints unreachable: " + " | ".join(errors))


def _find_stage_dir(job_id: str, project_root: str | None = None) -> Path:
    search_roots = []
    if project_root:
        search_roots.append(Path(project_root).expanduser().resolve())
    search_roots.append(Path.cwd())
    for root in search_roots:
        staging_root = root / ".worker_staging"
        if not staging_root.exists():
            continue
        for meta_file in staging_root.glob(f"*/{job_id}/meta.json"):
            return meta_file.parent
    raise FileNotFoundError(
        f"Local staging metadata not found for job_id '{job_id}'. Pass project_root if outside CWD."
    )


# ---------------------------------------------------------------------------
# MCP Tools
# ---------------------------------------------------------------------------

@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def worker_status() -> str:
    """Check PVE OpenRouter worker health, active route (LAN/Tailscale), models, targets, and today's spend."""
    route, data = await _request("GET", "/api/v1/status", timeout=15.0)
    data["active_route"] = route
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def worker_spend(days: int = 30, project_id: str = "") -> str:
    """Get OpenRouter prepaid credits/key usage AND local per-project, per-tier, per-model spend + cache savings."""
    params: dict[str, Any] = {"days": days}
    if project_id.strip():
        params["project_id"] = project_id.strip()
    route, data = await _request("GET", "/api/v1/spend", params=params, timeout=20.0)
    data["active_route"] = route
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_scan(
    questions: str,
    project_root: str = "",
    project_id: str = "",
    globs: list[str] | None = None,
    exclude_globs: list[str] | None = None,
    target: str = "local",
    remote_paths: list[str] | None = None,
    tier: str = "scout",
    max_return_chars: int = 3000,
    max_file_bytes: int = 65536,
    bypass_cache: bool = False,
) -> str:
    """Scan local workspace files OR an allowlisted Tailscale SSH target using the cheap scout model with SHA-256 caching."""
    pid = _sanitize_project_id(project_id, project_root or None)
    files_payload: list[dict[str, str]] = []
    skipped_local: list[str] = []

    if target == "local":
        if not project_root:
            raise ValueError("project_root is required when target='local'.")
        files_payload, skipped_local = _collect_local_files(
            project_root,
            globs=globs,
            exclude_globs=exclude_globs,
            max_file_bytes=max_file_bytes,
        )

    route, data = await _request(
        "POST",
        "/api/v1/scan",
        json_body={
            "project_id": pid,
            "mode": "isolated",
            "questions": questions,
            "tier": tier,
            "target": target,
            "remote_paths": remote_paths or [],
            "files": files_payload,
            "max_return_chars": max_return_chars,
            "bypass_cache": bypass_cache,
        },
    )
    data["active_route"] = route
    if skipped_local:
        data["local_skipped_sample"] = skipped_local[:15]
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_compare_projects(
    questions: str,
    projects: list[dict[str, Any]],
    mode: str = "interproject",
    tier: str = "scout",
    max_return_chars: int = 4000,
) -> str:
    """Scan multiple isolated projects or compare them inter-project (each item: {project_id, target?, project_root?, globs?, remote_paths?})."""
    scopes: list[dict[str, Any]] = []
    for item in projects:
        target = item.get("target", "local")
        pid = _sanitize_project_id(item.get("project_id"), item.get("project_root"))
        if target == "local":
            root = item.get("project_root")
            if not root:
                raise ValueError(f"Project '{pid}' with target='local' requires project_root.")
            files_payload, _ = _collect_local_files(
                root,
                globs=item.get("globs"),
                exclude_globs=item.get("exclude_globs"),
                max_bytes=380_000 // max(len(projects), 1),
            )
            scopes.append({"project_id": pid, "target": "local", "files": files_payload})
        else:
            scopes.append(
                {
                    "project_id": pid,
                    "target": target,
                    "paths": item.get("remote_paths") or [],
                }
            )

    scope_id = "+".join(s["project_id"] for s in scopes)[:60] or "multi"
    route, data = await _request(
        "POST",
        "/api/v1/scan",
        json_body={
            "project_id": scope_id,
            "mode": mode if mode in {"multi", "interproject"} else "interproject",
            "questions": questions,
            "tier": tier,
            "scopes": scopes,
            "max_return_chars": max_return_chars,
        },
    )
    data["active_route"] = route
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_draft(
    file_path: str,
    spec: str,
    project_root: str = "",
    project_id: str = "",
    target: str = "local",
    context_paths: list[str] | None = None,
    tier: str = "coder",
    max_diff_chars: int = 4000,
) -> str:
    """Draft a new file or edit an existing file into staging (diff-first, never overwrites live files)."""
    pid = _sanitize_project_id(project_id, project_root or None)
    original_content: str | None = None
    ctx_files: list[dict[str, str]] = []

    if target == "local":
        if not project_root:
            raise ValueError("project_root is required when target='local'.")
        root = Path(project_root).expanduser().resolve()
        target_abs = (root / file_path).resolve()
        if root != target_abs and root not in target_abs.parents:
            raise ValueError(f"file_path escapes project_root: {file_path}")
        if target_abs.exists():
            original_content = target_abs.read_text(encoding="utf-8", errors="replace")
        else:
            original_content = ""
        for cp in context_paths or []:
            cpath = (root / cp).resolve()
            if cpath.is_file() and not _is_secret_or_ignored(cp):
                ctx_files.append({"path": cp, "content": cpath.read_text(encoding="utf-8", errors="replace")})

    route, data = await _request(
        "POST",
        "/api/v1/draft",
        json_body={
            "project_id": pid,
            "target": target,
            "file_path": file_path,
            "spec": spec,
            "tier": tier,
            "original_content": original_content,
            "context_files": ctx_files,
            "max_diff_chars": max_diff_chars,
        },
    )

    staged_content = data.pop("staged_content", "")
    if target == "local":
        stage_dir, lint_status = _stage_locally(
            project_root=project_root,
            project_id=pid,
            job_id=data["job_id"],
            rel_file_path=file_path,
            base_sha256=data["base_sha256"],
            staged_content=staged_content,
            diff_text=data.get("diff", ""),
        )
        data["local_stage_dir"] = str(stage_dir)
        data["lint_status"] = lint_status

    data["active_route"] = route
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_batch_draft(
    items: list[dict[str, Any]],
    default_project_root: str = "",
    default_project_id: str = "",
) -> str:
    """Draft multiple files in parallel across one or more isolated projects into staging."""
    payload_items: list[dict[str, Any]] = []
    roots_by_index: list[str] = []

    for item in items:
        target = item.get("target", "local")
        root_str = item.get("project_root", default_project_root)
        pid = _sanitize_project_id(item.get("project_id") or default_project_id, root_str or None)
        fpath = item["file_path"]
        orig: str | None = None
        ctx_files: list[dict[str, str]] = []

        if target == "local":
            if not root_str:
                raise ValueError(f"Item '{fpath}' requires project_root or default_project_root.")
            root = Path(root_str).expanduser().resolve()
            t_abs = (root / fpath).resolve()
            if root != t_abs and root not in t_abs.parents:
                raise ValueError(f"file_path escapes project_root: {fpath}")
            orig = t_abs.read_text(encoding="utf-8", errors="replace") if t_abs.exists() else ""
            for cp in item.get("context_paths") or []:
                cpath = (root / cp).resolve()
                if cpath.is_file() and not _is_secret_or_ignored(cp):
                    ctx_files.append({"path": cp, "content": cpath.read_text(encoding="utf-8", errors="replace")})

        roots_by_index.append(root_str)
        payload_items.append(
            {
                "project_id": pid,
                "target": target,
                "file_path": fpath,
                "spec": item["spec"],
                "tier": item.get("tier", "coder"),
                "original_content": orig,
                "context_files": ctx_files,
            }
        )

    route, data = await _request(
        "POST",
        "/api/v1/batch_draft",
        json_body={
            "default_project_id": _sanitize_project_id(default_project_id, default_project_root or None),
            "items": payload_items,
        },
        timeout=180.0,
    )

    for idx, job in enumerate(data.get("jobs", [])):
        if job.get("status") == "error":
            continue
        staged_content = job.pop("staged_content", "")
        if job.get("target") == "local" and roots_by_index[idx]:
            stage_dir, lint_status = _stage_locally(
                project_root=roots_by_index[idx],
                project_id=job["project_id"],
                job_id=job["job_id"],
                rel_file_path=job["file_path"],
                base_sha256=job["base_sha256"],
                staged_content=staged_content,
                diff_text=job.get("diff", ""),
            )
            job["local_stage_dir"] = str(stage_dir)
            job["lint_status"] = lint_status

    data["active_route"] = route
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_revise(
    job_id: str,
    feedback: str,
    project_root: str = "",
    tier: str = "",
    max_diff_chars: int = 4000,
) -> str:
    """Revise a staged job_id using concise reviewer feedback from AGY."""
    body: dict[str, Any] = {
        "job_id": job_id,
        "feedback": feedback,
        "max_diff_chars": max_diff_chars,
    }
    if tier.strip():
        body["tier"] = tier.strip()

    route, data = await _request("POST", "/api/v1/revise", json_body=body)
    staged_content = data.pop("staged_content", "")

    try:
        stage_dir = _find_stage_dir(job_id, project_root or None)
        meta = json.loads((stage_dir / "meta.json").read_text(encoding="utf-8"))
        staged_file = stage_dir / f"staged{Path(meta['rel_file_path']).suffix or '.txt'}"
        staged_file.write_text(staged_content, encoding="utf-8")
        (stage_dir / "patch.diff").write_text(data.get("diff_from_prev_draft", ""), encoding="utf-8")
        data["lint_status"] = _run_syntax_check(staged_file, meta["rel_file_path"])
        data["local_stage_dir"] = str(stage_dir)
    except FileNotFoundError:
        pass

    data["active_route"] = route
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_apply_staged(
    job_id: str,
    project_root: str = "",
    target: str = "local",
) -> str:
    """Apply a verified staged job_id after checking base SHA-256 drift and saving a backup."""
    if target != "local":
        route, data = await _request(
            "POST",
            "/api/v1/apply",
            json_body={"job_id": job_id, "local_applied": False},
        )
        data["active_route"] = route
        return json.dumps(data, indent=2)

    stage_dir = _find_stage_dir(job_id, project_root or None)
    meta = json.loads((stage_dir / "meta.json").read_text(encoding="utf-8"))
    target_path = Path(meta["abs_target_path"])
    staged_file = stage_dir / f"staged{Path(meta['rel_file_path']).suffix or '.txt'}"
    new_content = staged_file.read_text(encoding="utf-8")

    current_content = target_path.read_text(encoding="utf-8", errors="replace") if target_path.exists() else ""
    current_sha = _sha256_text(current_content)
    if current_sha != meta["base_sha256"]:
        raise RuntimeError(
            f"Drift detected on {target_path}: expected base SHA {meta['base_sha256'][:12]}, "
            f"found {current_sha[:12]}. Re-draft before applying."
        )

    backup_path = None
    if target_path.exists():
        backup_path = stage_dir / "backup.orig"
        shutil.copy2(target_path, backup_path)

    target_path.parent.mkdir(parents=True, exist_ok=True)
    target_path.write_text(new_content, encoding="utf-8")

    try:
        route, data = await _request(
            "POST",
            "/api/v1/apply",
            json_body={"job_id": job_id, "local_applied": True},
        )
    except RuntimeError as exc:
        if "HTTP 404" not in str(exc):
            raise
        route = "local"
        data = {
            "status": "applied_local",
            "job_id": job_id,
            "note": "Applied local Forge/agent staged job.",
        }
    data["active_route"] = route
    data["applied_path"] = str(target_path)
    data["backup_path"] = str(backup_path) if backup_path else None
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_ask(
    prompt: str,
    project_id: str = "default",
    project_root: str = "",
    context_paths: list[str] | None = None,
    tier: str = "scout",
    max_return_chars: int = 3000,
) -> str:
    """Cheap stateless prompt/triage/summarization on OpenRouter, optionally with local context files."""
    pid = _sanitize_project_id(project_id, project_root or None)
    ctx_files: list[dict[str, str]] = []
    if project_root and context_paths:
        root = Path(project_root).expanduser().resolve()
        for cp in context_paths:
            cpath = (root / cp).resolve()
            if cpath.is_file() and not _is_secret_or_ignored(cp):
                ctx_files.append({"path": cp, "content": cpath.read_text(encoding="utf-8", errors="replace")})

    route, data = await _request(
        "POST",
        "/api/v1/ask",
        json_body={
            "project_id": pid,
            "prompt": prompt,
            "tier": tier,
            "context_files": ctx_files,
            "max_return_chars": max_return_chars,
        },
    )
    data["active_route"] = route
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_configure(
    action: str = "get",
    name: str = "",
    config: dict[str, Any] | None = None,
) -> str:
    """Inspect or safely update AnvilMCP tiers, providers, or presets (action: get | set_tier | delete_tier | set_provider | apply_preset)."""
    act = action.strip().lower()
    if act == "get":
        route, data = await _request("GET", "/api/v1/config", timeout=15.0)
    elif act == "set_tier":
        if not name.strip() or not config:
            raise ValueError("set_tier requires both 'name' and 'config'.")
        route, data = await _request("PUT", f"/api/v1/config/tier/{name.strip()}", json_body=config, timeout=15.0)
    elif act == "delete_tier":
        if not name.strip():
            raise ValueError("delete_tier requires 'name'.")
        route, data = await _request("DELETE", f"/api/v1/config/tier/{name.strip()}", timeout=15.0)
    elif act == "set_provider":
        if not name.strip() or not config:
            raise ValueError("set_provider requires both 'name' and 'config'.")
        route, data = await _request("PUT", f"/api/v1/config/provider/{name.strip()}", json_body=config, timeout=15.0)
    elif act == "apply_preset":
        if not name.strip():
            raise ValueError("apply_preset requires 'name' (budget_openrouter | local_ollama | hybrid).")
        route, data = await _request("POST", f"/api/v1/config/preset/{name.strip()}", timeout=15.0)
    else:
        raise ValueError(f"Unsupported action '{action}'. Use get | set_tier | delete_tier | set_provider | apply_preset.")

    data["active_route"] = route
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=False,
    )
)
async def worker_list_capabilities(project_root: str = "") -> str:
    """List installed local skills and configured downstream MCP servers available to worker_run_agent."""
    return json.dumps(
        {
            "skills": agent_tools.list_installed_skills(project_root),
            "mcp_servers": downstream.list_downstream_servers(),
            "builtin_powers": {
                "enable_fs": "Sandboxed fs_list, fs_search, fs_read (default True when project_root set)",
                "enable_staging": "Diff-first fs_stage_write into .worker_staging/ (opt-in)",
                "enable_shell": "Allowlisted shell_run with shell=False (opt-in)",
                "enable_web": "SSRF-safe DuckDuckGo web_search + web_fetch (opt-in)",
            },
        },
        indent=2,
    )


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_run_agent(
    task: str,
    project_id: str = "default",
    project_root: str = "",
    tier: str = "scout",
    skills: list[str] | None = None,
    mcp_servers: list[str] | None = None,
    allowed_tools: list[str] | None = None,
    enable_fs: bool = True,
    enable_staging: bool = False,
    enable_shell: bool = False,
    allowed_commands: list[str] | None = None,
    enable_web: bool = False,
    max_steps: int = 8,
    max_return_chars: int = 3500,
) -> str:
    """Run an autonomous, gated tool-using OpenRouter/LocalAI subagent with optional FS, staging, shell, web research, skills, and downstream MCPs."""
    pid = _sanitize_project_id(project_id, project_root or None)
    steps_cap = max(1, min(int(max_steps), 20))
    use_fs = bool(enable_fs and project_root)
    use_staging = bool(enable_staging and project_root)
    use_shell = bool(enable_shell and project_root and allowed_commands)

    builtin_tools = agent_tools.get_builtin_tool_schemas(
        enable_fs=use_fs,
        enable_staging=use_staging,
        enable_shell=use_shell,
        enable_web=enable_web,
    )

    skill_text = agent_tools.load_skills(skills or [], project_root=project_root)
    sys_parts = [
        "You are an autonomous AnvilMCP worker agent. Use the provided tools to gather exact facts, "
        "verify everything you cite, and return a concise, structured final answer under "
        f"{max_return_chars} characters. Never invent file paths, line numbers, or tool outputs.",
    ]
    if project_root:
        sys_parts.append(f"Workspace project_id='{pid}', project_root='{project_root}'.")
    if skill_text:
        sys_parts.append("Follow these loaded skill instructions:\n" + skill_text)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": "\n\n".join(sys_parts)},
        {"role": "user", "content": task},
    ]

    trace: list[dict[str, Any]] = []
    staged_jobs: list[dict[str, Any]] = []
    total_cost = 0.0
    total_tokens = 0
    last_model = ""
    active_route = ""
    final_content = ""

    async with downstream.DownstreamMCPHub(
        mcp_servers or [],
        allowed_tools=allowed_tools,
    ) as hub:
        all_tools = builtin_tools + hub.tool_schemas

        for step_idx in range(1, steps_cap + 1):
            route, resp = await _request(
                "POST",
                "/api/v1/agent_step",
                json_body={
                    "project_id": pid,
                    "tier": tier,
                    "messages": messages,
                    "tools": all_tools,
                    "tool_choice": "auto" if all_tools else None,
                },
                timeout=120.0,
            )
            active_route = route
            last_model = resp.get("model") or last_model
            total_cost += float(resp.get("cost_usd") or 0.0)
            total_tokens += int(resp.get("tokens") or 0)
            tool_calls = resp.get("tool_calls") or []
            content = resp.get("content") or ""

            if not tool_calls:
                final_content = content
                break

            messages.append(
                {
                    "role": "assistant",
                    "content": content or None,
                    "tool_calls": tool_calls,
                }
            )

            async def _exec_one(tc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
                tc_id = tc.get("id") or ""
                fn = tc.get("function") or {}
                t_name = fn.get("name") or ""
                raw_args = fn.get("arguments") or "{}"
                try:
                    parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                except Exception:
                    parsed_args = {}

                ok = True
                try:
                    if hub.has_tool(t_name):
                        out = await hub.call_tool(t_name, parsed_args, max_chars=4000)
                    else:
                        out = await agent_tools.execute_builtin_tool(
                            t_name,
                            parsed_args,
                            project_root=project_root,
                            project_id=pid,
                            allowed_commands=allowed_commands or [],
                            staged_jobs=staged_jobs,
                        )
                except Exception as exc:
                    ok = False
                    out = json.dumps({"error": f"{type(exc).__name__}: {exc}"})

                trace_item = {
                    "step": step_idx,
                    "tool": t_name,
                    "args_summary": str(parsed_args)[:140],
                    "ok": ok and ('"error":' not in out[:120]),
                    "chars": len(out),
                }
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": tc_id,
                    "name": t_name,
                    "content": out[:4000],
                }
                return tool_msg, trace_item

            results = await asyncio.gather(*(_exec_one(tc) for tc in tool_calls))
            for tool_msg, trace_item in results:
                messages.append(tool_msg)
                trace.append(trace_item)

            if step_idx == steps_cap:
                # One final synthesis turn without tools so the model summarizes findings
                _, final_resp = await _request(
                    "POST",
                    "/api/v1/agent_step",
                    json_body={
                        "project_id": pid,
                        "tier": tier,
                        "messages": messages + [
                            {"role": "user", "content": "Max steps reached. Provide your concise final summary now."}
                        ],
                        "tools": [],
                    },
                    timeout=120.0,
                )
                total_cost += float(final_resp.get("cost_usd") or 0.0)
                total_tokens += int(final_resp.get("tokens") or 0)
                final_content = final_resp.get("content") or ""

        conn_errors = list(hub.connection_errors)

    truncated = len(final_content) > max_return_chars
    answer = final_content[:max_return_chars] + ("... [truncated]" if truncated else "")

    out_payload: dict[str, Any] = {
        "project_id": pid,
        "tier": tier,
        "model": last_model,
        "active_route": active_route,
        "steps": len({t["step"] for t in trace}) + 1 if trace else 1,
        "total_tokens": total_tokens,
        "total_cost_usd": round(total_cost, 6),
        "staged_jobs": staged_jobs,
        "trace": trace,
        "truncated": truncated,
        "answer": answer,
    }
    if conn_errors:
        out_payload["downstream_errors"] = conn_errors
    return json.dumps(out_payload, indent=2)


forge_mgr = forge_runner.ForgeManager(_request)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_forge_start(
    task: str,
    project_root: str,
    project_id: str = "default",
    plan_context: str = "",
    tier: str = "forge",
    soft_budget_usd: float = 0.25,
    trust_level: str = "safe",
    enable_fs: bool = True,
    enable_staging: bool = True,
    enable_shell: bool = False,
    enable_web: bool = False,
    allowed_commands: list[str] | None = None,
    mcp_servers: list[str] | None = None,
    allowed_mcp_tools: list[str] | None = None,
    skills: list[str] | None = None,
    max_context_chars: int = 500_000,
) -> str:
    """Launch Anvil Forge: an unlocked-step, 1M-context autonomous background subagent with stall detection and soft budget checkpoints. Set trust_level='dev' for direct project_root writes + dev shell self-testing."""
    pid = _sanitize_project_id(project_id, project_root or None)
    data = await forge_mgr.start_run(
        project_id=pid,
        project_root=project_root,
        task=task,
        plan_context=plan_context,
        tier=tier,
        soft_budget_usd=soft_budget_usd,
        trust_level=trust_level,
        enable_fs=enable_fs,
        enable_staging=enable_staging,
        enable_shell=enable_shell,
        enable_web=enable_web,
        allowed_commands=allowed_commands,
        mcp_servers=mcp_servers,
        allowed_mcp_tools=allowed_mcp_tools,
        skills=skills,
        max_context_chars=max_context_chars,
    )
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def worker_forge_wait(
    run_id: str,
    timeout_seconds: int = 180,
) -> str:
    """Wait up to timeout_seconds for an Anvil Forge run to finish or pause in 'needs_guidance' (avoids tight polling loops)."""
    data = await forge_mgr.wait_for_run(run_id=run_id, timeout_seconds=timeout_seconds)
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=True,
        destructiveHint=False,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def worker_forge_status(
    run_id: str = "",
    project_id: str = "",
) -> str:
    """Inspect live or persisted status, step count, cost, recent trace, and block_reason of Anvil Forge runs."""
    pid = _sanitize_project_id(project_id) if project_id.strip() else ""
    data = await forge_mgr.get_status(run_id=run_id, project_id=pid)
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=False,
        idempotentHint=False,
        openWorldHint=True,
    )
)
async def worker_forge_steer(
    run_id: str,
    instruction: str,
    increase_budget_usd: float | None = None,
) -> str:
    """Unblock or redirect an Anvil Forge run (especially when status is 'needs_guidance'), optionally raising soft_budget_usd."""
    data = await forge_mgr.steer_run(
        run_id=run_id,
        instruction=instruction,
        increase_budget_usd=increase_budget_usd,
    )
    return json.dumps(data, indent=2)


@mcp.tool(
    annotations=ToolAnnotations(
        readOnlyHint=False,
        destructiveHint=True,
        idempotentHint=True,
        openWorldHint=True,
    )
)
async def worker_forge_stop(run_id: str) -> str:
    """Gracefully stop an active Anvil Forge background run and record its final status."""
    data = await forge_mgr.stop_run(run_id=run_id)
    return json.dumps(data, indent=2)


def main() -> None:
    mcp.run(transport="stdio")


if __name__ == "__main__":
    main()
