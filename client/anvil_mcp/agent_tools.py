from __future__ import annotations

import ast
import difflib
import fnmatch
import hashlib
import html
import ipaddress
import json
import os
import py_compile
import re
import shlex
import shutil
import socket
import subprocess
import urllib.parse
import uuid
from pathlib import Path
from typing import Any

import httpx
import yaml

_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")  # Tailscale / CGNAT
_SHELL_META_RE = re.compile(r"[;&|`><]|\$\(")
_SHELL_DEV_BLOCKED_META_RE = re.compile(r"[;|`><]|\$\(")
DEV_SHELL_PREFIXES = [
    "python", "python3", "py", "pytest", "pip", "uv",
    "node", "npm", "npx", "pnpm", "yarn",
    "git status", "git diff", "git log", "git show",
    "ruff", "mypy", "flake8", "black", "tsc", "eslint",
    "go test", "go build", "cargo test", "cargo check",
    "rg", "findstr",
]
DESTRUCTIVE_SHELL_RE = re.compile(
    r"(?i)(\brm\s+-[rf]*r[rf]*\b|\brmdir\s+/s\b|\bdel\s+/s\b|\bsudo\b|"
    r"\bgit\s+push\b|\bgit\s+reset\s+--hard\b|\bgit\s+clean\s+-[fdx]*f|"
    r"curl\b.*\|\s*(?:ba)?sh|\bpowershell\b.*-enc\b|\bformat\s+[a-z]:|\bshutdown\b)"
)

IGNORED_DIRS = {
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    ".mypy_cache", ".pytest_cache", ".ruff_cache", ".worker_staging",
    "dist", "build", ".next", ".turbo",
}
SECRET_FILE_PATTERNS = [
    ".env", ".env.*", "*.pem", "*.key", "*.pfx", "*.p12", "*.jks",
    "id_rsa*", "id_ed25519*", "id_ecdsa*", "credentials*.json", "*secret*",
    "*.tfstate*", ".npmrc", ".pypirc", "package-lock.json", "pnpm-lock.yaml",
    "yarn.lock", "uv.lock", "cargo.lock", "poetry.lock", "*.min.js", "*.min.css", "*.map",
]
BINARY_EXTENSIONS = {
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".ico", ".bmp", ".tiff",
    ".pdf", ".zip", ".tar", ".gz", ".bz2", ".xz", ".7z", ".rar",
    ".exe", ".dll", ".so", ".dylib", ".bin", ".o", ".a", ".lib",
    ".db", ".sqlite", ".sqlite3", ".pyc", ".pyo", ".class", ".jar",
    ".woff", ".woff2", ".ttf", ".otf", ".eot", ".mp4", ".mov", ".avi",
    ".mkv", ".mp3", ".wav", ".flac", ".ogg", ".stl", ".step", ".stp", ".3mf", ".f3d",
}


def _is_secret_or_ignored(rel_path: str) -> bool:
    norm = rel_path.replace("\\", "/").lstrip("/")
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return True
    parts = [p for p in norm.split("/") if p]
    if any(part in IGNORED_DIRS for part in parts[:-1]):
        return True
    filename = parts[-1]
    if filename in IGNORED_DIRS:
        return True
    lower = filename.lower()
    for pat in SECRET_FILE_PATTERNS:
        if fnmatch.fnmatch(lower, pat):
            return True
    return Path(lower).suffix in BINARY_EXTENSIONS


def _safe_resolve(project_root: str, rel_path: str = "") -> tuple[Path, Path]:
    if not project_root:
        raise ValueError("project_root is required for workspace filesystem tools.")
    root = Path(project_root).expanduser().resolve()
    if not root.exists():
        raise FileNotFoundError(f"project_root does not exist: {project_root}")
    target = (root / rel_path).resolve() if rel_path else root
    if target != root and root not in target.parents:
        raise ValueError(f"Path escapes project_root: {rel_path}")
    return root, target


# ---------------------------------------------------------------------------
# SSRF Guard & Web Research
# ---------------------------------------------------------------------------

def _is_blocked_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    return False


def is_safe_public_url(url: str) -> tuple[bool, str]:
    """Validate that url is http(s) and does not resolve to private/loopback/Tailscale/metadata IPs."""
    try:
        parsed = urllib.parse.urlparse(url.strip())
    except Exception as exc:
        return False, f"Invalid URL: {exc}"

    if parsed.scheme.lower() not in {"http", "https"}:
        return False, f"Blocked scheme '{parsed.scheme}'; only http/https allowed."
    host = (parsed.hostname or "").strip().lower()
    if not host:
        return False, "Missing hostname."
    if host in {"localhost", "localhost.localdomain"} or host.endswith((".local", ".internal")):
        return False, f"Blocked internal hostname: {host}"

    # Direct IP literal check
    try:
        ip_lit = ipaddress.ip_address(host)
        if _is_blocked_ip(ip_lit):
            return False, f"Blocked private/internal IP: {host}"
        return True, "ok"
    except ValueError:
        pass

    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        return False, f"DNS resolution failed for {host}: {exc}"

    if not infos:
        return False, f"No DNS records for {host}"

    for info in infos:
        addr_str = info[4][0].split("%")[0]
        try:
            ip_obj = ipaddress.ip_address(addr_str)
            if _is_blocked_ip(ip_obj):
                return False, f"Hostname '{host}' resolves to blocked IP {addr_str}"
        except ValueError:
            continue
    return True, "ok"


async def web_search(query: str, max_results: int = 5) -> str:
    """Search the public web via DuckDuckGo HTML without an API key."""
    max_results = max(1, min(int(max_results), 10))
    headers = {"User-Agent": "Mozilla/5.0 (compatible; AnvilMCP/0.6; +https://github.com/RobieElliz/AnvilMCP)"}
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.post(
            "https://html.duckduckgo.com/html/",
            data={"q": query},
            headers=headers,
        )
    if resp.status_code >= 400:
        return json.dumps({"error": f"Search HTTP {resp.status_code}"})

    body = resp.text
    link_re = re.compile(
        r'<a[^>]+class="[^"]*result__a[^"]*"[^>]+href="([^"]+)"[^>]*>(.*?)</a>',
        re.DOTALL | re.IGNORECASE,
    )
    snip_re = re.compile(
        r'<a[^>]+class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</a>|<div[^>]+class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</div>',
        re.DOTALL | re.IGNORECASE,
    )
    links = link_re.findall(body)
    snips = snip_re.findall(body)

    results: list[dict[str, str]] = []
    for idx, (href, raw_title) in enumerate(links[:max_results]):
        url = html.unescape(href)
        if "uddg=" in url:
            qs = urllib.parse.parse_qs(urllib.parse.urlparse(url).query)
            if "uddg" in qs and qs["uddg"]:
                url = qs["uddg"][0]
        title = re.sub(r"<[^>]+>", "", html.unescape(raw_title)).strip()
        raw_snip = ""
        if idx < len(snips):
            raw_snip = snips[idx][0] or snips[idx][1] or ""
        snippet = re.sub(r"<[^>]+>", "", html.unescape(raw_snip)).strip()
        results.append({"title": title, "url": url, "snippet": snippet})

    return json.dumps({"query": query, "results": results}, indent=2)


async def web_fetch(url: str, max_chars: int = 8000) -> str:
    """Fetch a public web page safely (SSRF-checked) and return clean readable text."""
    ok, reason = is_safe_public_url(url)
    if not ok:
        return json.dumps({"error": f"SSRF guard blocked URL: {reason}"})

    max_chars = max(500, min(int(max_chars), 20000))
    headers = {"User-Agent": "Mozilla/5.0 (compatible; AnvilMCP/0.6; +https://github.com/RobieElliz/AnvilMCP)"}
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        resp = await client.get(url, headers=headers)
    final_ok, final_reason = is_safe_public_url(str(resp.url))
    if not final_ok:
        return json.dumps({"error": f"SSRF guard blocked redirect target: {final_reason}"})
    if resp.status_code >= 400:
        return json.dumps({"error": f"Fetch HTTP {resp.status_code}", "url": str(resp.url)})

    raw = resp.text
    ctype = (resp.headers.get("content-type") or "").lower()
    if "html" in ctype or "<html" in raw[:500].lower():
        cleaned = re.sub(r"<(script|style|noscript)[^>]*>.*?</\1>", " ", raw, flags=re.DOTALL | re.IGNORECASE)
        cleaned = re.sub(r"<[^>]+>", " ", cleaned)
        cleaned = html.unescape(cleaned)
        cleaned = re.sub(r"[ \t]+", " ", cleaned)
        cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    else:
        cleaned = raw.strip()

    truncated = len(cleaned) > max_chars
    return json.dumps(
        {
            "url": str(resp.url),
            "truncated": truncated,
            "content": cleaned[:max_chars],
        },
        indent=2,
    )


# ---------------------------------------------------------------------------
# Sandboxed Workspace FS & Diff-First Staging
# ---------------------------------------------------------------------------

def fs_list(project_root: str, subpath: str = "", max_entries: int = 120) -> str:
    root, target = _safe_resolve(project_root, subpath)
    if not target.exists():
        return json.dumps({"error": f"Path not found: {subpath}"})
    entries: list[str] = []
    for p in sorted(target.rglob("*")):
        if len(entries) >= max_entries:
            break
        rel = p.relative_to(root).as_posix()
        if _is_secret_or_ignored(rel):
            continue
        entries.append(rel + ("/" if p.is_dir() else ""))
    return json.dumps({"root": str(root), "count": len(entries), "entries": entries}, indent=2)


def fs_search(project_root: str, pattern: str, subpath: str = "", max_matches: int = 40) -> str:
    root, target = _safe_resolve(project_root, subpath)
    if not target.exists():
        return json.dumps({"error": f"Path not found: {subpath}"})
    try:
        rx = re.compile(pattern, re.IGNORECASE)
    except re.error:
        rx = re.compile(re.escape(pattern), re.IGNORECASE)

    matches: list[str] = []
    files = [target] if target.is_file() else sorted(target.rglob("*"))
    for p in files:
        if len(matches) >= max_matches:
            break
        if not p.is_file():
            continue
        rel = p.relative_to(root).as_posix()
        if _is_secret_or_ignored(rel):
            continue
        try:
            raw = p.read_bytes()
        except OSError:
            continue
        if len(raw) > 250_000 or b"\x00" in raw[:1024]:
            continue
        for idx, line in enumerate(raw.decode("utf-8", errors="replace").splitlines(), start=1):
            if rx.search(line):
                matches.append(f"{rel}:{idx}: {line.strip()[:160]}")
                if len(matches) >= max_matches:
                    break
    return json.dumps({"pattern": pattern, "count": len(matches), "matches": matches}, indent=2)


def fs_read(project_root: str, rel_path: str, start_line: int = 1, end_line: int = 200) -> str:
    root, target = _safe_resolve(project_root, rel_path)
    if _is_secret_or_ignored(rel_path):
        return json.dumps({"error": f"Access blocked for secret/ignored file: {rel_path}"})
    if not target.is_file():
        return json.dumps({"error": f"File not found: {rel_path}"})
    raw = target.read_bytes()
    if b"\x00" in raw[:1024]:
        return json.dumps({"error": f"Binary file blocked: {rel_path}"})
    lines = raw.decode("utf-8", errors="replace").splitlines()
    s = max(1, int(start_line))
    e = min(len(lines), max(s, int(end_line)))
    numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
    return json.dumps(
        {"path": target.relative_to(root).as_posix(), "total_lines": len(lines), "start": s, "end": e, "content": numbered},
        indent=2,
    )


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
            res = subprocess.run(["node", "--check", str(staged_file)], capture_output=True, text=True, timeout=10)
            return "node --check: ok" if res.returncode == 0 else f"node --check: FAIL ({res.stderr.strip()[:200]})"
        return "syntax_check: skipped"
    except Exception as exc:
        return f"syntax_check: FAIL ({type(exc).__name__}: {exc})"


def _extract_exports(rel_path: str, content: str, limit: int = 40) -> list[str]:
    ext = Path(rel_path).suffix.lower()
    exports: list[str] = []
    if ext == ".py":
        try:
            tree = ast.parse(content)
            for node in tree.body:
                if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    exports.append(node.name)
                elif isinstance(node, ast.Assign):
                    for target in node.targets:
                        if isinstance(target, ast.Name) and target.id.isupper():
                            exports.append(target.id)
                if len(exports) >= limit:
                    break
        except SyntaxError:
            pass
    elif ext in {".js", ".mjs", ".ts", ".tsx", ".jsx"}:
        for m in re.finditer(
            r"^(?:export\s+(?:default\s+)?)?(?:async\s+)?(?:function|const|let|class)\s+([A-Za-z_$][A-Za-z0-9_$]*)",
            content,
            re.MULTILINE,
        ):
            name = m.group(1)
            if name not in exports:
                exports.append(name)
            if len(exports) >= limit:
                break
    return exports[:limit]


def fs_stage_write(project_root: str, project_id: str, rel_path: str, content: str) -> dict[str, Any]:
    root, target = _safe_resolve(project_root, rel_path)
    if _is_secret_or_ignored(rel_path):
        raise ValueError(f"Staging blocked for secret/ignored path: {rel_path}")
    original = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""
    base_sha = hashlib.sha256(original.encode("utf-8")).hexdigest()
    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            lineterm="",
        )
    )
    diff_text = "\n".join(ln.rstrip("\r\n") for ln in diff_lines)
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))

    job_id = uuid.uuid4().hex[:12]
    pid = re.sub(r"[^a-zA-Z0-9._-]", "-", project_id or "default")[:64] or "default"
    stage_dir = root / ".worker_staging" / pid / job_id
    stage_dir.mkdir(parents=True, exist_ok=True)
    staged_file = stage_dir / f"staged{Path(rel_path).suffix or '.txt'}"
    staged_file.write_text(content, encoding="utf-8")
    (stage_dir / "patch.diff").write_text(diff_text, encoding="utf-8")
    (stage_dir / "meta.json").write_text(
        json.dumps(
            {
                "job_id": job_id,
                "project_id": pid,
                "project_root": str(root),
                "rel_file_path": rel_path,
                "abs_target_path": str(target),
                "base_sha256": base_sha,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    lint_status = _run_syntax_check(staged_file, rel_path)
    exports = _extract_exports(rel_path, content)
    return {
        "job_id": job_id,
        "rel_path": rel_path,
        "diff_stats": {"added": added, "removed": removed},
        "lint_status": lint_status,
        "exports": exports,
        "local_stage_dir": str(stage_dir),
        "diff_preview": diff_text[:2500],
    }


def fs_read_staged(
    project_root: str,
    project_id: str,
    rel_path_or_job_id: str,
    staged_jobs: list[dict[str, Any]],
    start_line: int = 1,
    end_line: int = 200,
) -> str:
    """Read the latest staged content for a rel_path or explicit job_id without bypassing workspace security."""
    key = (rel_path_or_job_id or "").strip()
    if not key:
        return json.dumps({"error": "rel_path_or_job_id is required."})

    matched_job: dict[str, Any] | None = None
    for item in reversed(staged_jobs):
        if item.get("job_id") == key or item.get("rel_path") == key:
            matched_job = item
            break
    if matched_job is None:
        return json.dumps({"error": f"No staged job found for '{key}' in this run."})

    root = Path(project_root).expanduser().resolve()
    pid = re.sub(r"[^a-zA-Z0-9._-]", "-", project_id or "default")[:64] or "default"
    job_id = str(matched_job["job_id"])
    rel_path = str(matched_job["rel_path"])
    stage_dir = root / ".worker_staging" / pid / job_id
    staged_file = stage_dir / f"staged{Path(rel_path).suffix or '.txt'}"
    if not staged_file.is_file():
        return json.dumps({"error": f"Staged artifact missing on disk for job_id '{job_id}'."})

    lines = staged_file.read_text(encoding="utf-8", errors="replace").splitlines()
    s = max(1, int(start_line))
    e = min(len(lines), max(s, int(end_line)))
    numbered = "\n".join(f"{i}: {lines[i - 1]}" for i in range(s, e + 1))
    return json.dumps(
        {
            "job_id": job_id,
            "rel_path": rel_path,
            "total_lines": len(lines),
            "start": s,
            "end": e,
            "content": numbered,
        },
        indent=2,
    )


def fs_direct_write(project_root: str, rel_path: str, content: str) -> dict[str, Any]:
    """Write directly to a workspace file inside project_root (respecting secret/ignored denylist)."""
    root, target = _safe_resolve(project_root, rel_path)
    if _is_secret_or_ignored(rel_path):
        raise ValueError(f"Direct write blocked for secret/ignored path: {rel_path}")
    original = target.read_text(encoding="utf-8", errors="replace") if target.exists() else ""
    diff_lines = list(
        difflib.unified_diff(
            original.splitlines(keepends=True),
            content.splitlines(keepends=True),
            fromfile=f"a/{rel_path}",
            tofile=f"b/{rel_path}",
            lineterm="",
        )
    )
    diff_text = "\n".join(ln.rstrip("\r\n") for ln in diff_lines)
    added = sum(1 for ln in diff_lines if ln.startswith("+") and not ln.startswith("+++"))
    removed = sum(1 for ln in diff_lines if ln.startswith("-") and not ln.startswith("---"))

    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    lint_status = _run_syntax_check(target, rel_path)
    exports = _extract_exports(rel_path, content)
    return {
        "mode": "direct",
        "rel_path": rel_path,
        "abs_path": str(target),
        "diff_stats": {"added": added, "removed": removed},
        "lint_status": lint_status,
        "exports": exports,
        "diff_preview": diff_text[:2500],
    }


# ---------------------------------------------------------------------------
# Gated Shell Runner
# ---------------------------------------------------------------------------

def shell_run(
    project_root: str,
    command: str,
    allowed_commands: list[str],
    timeout: int = 30,
    max_chars: int = 4000,
    shell_profile: str = "strict",
) -> str:
    """Execute an allowlisted command with shell=False inside project_root."""
    profile = (shell_profile or "strict").strip().lower()
    prefixes = list(allowed_commands)
    if profile == "dev":
        for p in DEV_SHELL_PREFIXES:
            if p not in prefixes:
                prefixes.append(p)
        effective_timeout = max(1, min(int(timeout if timeout != 30 else 120), 120))
    else:
        effective_timeout = max(1, min(int(timeout), 30))

    if not prefixes:
        return json.dumps({"error": "shell_run blocked: allowed_commands is empty."})
    cmd_str = (command or "").strip()
    if not cmd_str:
        return json.dumps({"error": "Empty command."})
    if DESTRUCTIVE_SHELL_RE.search(cmd_str):
        return json.dumps({"error": "Destructive command blocked by safety guard."})

    if profile == "dev":
        if _SHELL_DEV_BLOCKED_META_RE.search(cmd_str):
            return json.dumps({"error": "Shell metacharacters (;|><`$) are blocked."})
        sub_commands = [part.strip() for part in cmd_str.split("&&") if part.strip()]
    else:
        if _SHELL_META_RE.search(cmd_str):
            return json.dumps({"error": "Shell metacharacters (;&|><`$) are blocked."})
        sub_commands = [cmd_str]

    if not sub_commands:
        return json.dumps({"error": "Empty command."})

    for sub in sub_commands:
        matched = False
        for prefix in prefixes:
            p = prefix.strip()
            if not p:
                continue
            if sub == p or sub.startswith(p + " "):
                matched = True
                break
        if not matched:
            return json.dumps({"error": f"Command '{sub}' not in allowed_commands: {prefixes}"})

    root, _ = _safe_resolve(project_root, "")
    stdout_parts: list[str] = []
    stderr_parts: list[str] = []
    last_rc = 0
    try:
        for sub in sub_commands:
            argv = shlex.split(sub, posix=(os.name != "nt"))
            res = subprocess.run(
                argv,
                cwd=str(root),
                shell=False,
                capture_output=True,
                text=True,
                timeout=effective_timeout,
            )
            if res.stdout:
                stdout_parts.append(res.stdout)
            if res.stderr:
                stderr_parts.append(res.stderr)
            last_rc = res.returncode
            if last_rc != 0:
                break
        return json.dumps(
            {
                "returncode": last_rc,
                "stdout": "\n".join(stdout_parts)[:max_chars],
                "stderr": "\n".join(stderr_parts)[:max_chars],
            },
            indent=2,
        )
    except Exception as exc:
        return json.dumps({"error": f"{type(exc).__name__}: {exc}"})


# ---------------------------------------------------------------------------
# Skill Discovery & Loader
# ---------------------------------------------------------------------------

def _skill_search_dirs(project_root: str = "") -> list[Path]:
    home = Path.home()
    dirs = [
        home / ".gemini" / "config" / "skills",
        home / ".claude" / "skills",
    ]
    if project_root:
        try:
            root = Path(project_root).expanduser().resolve()
            dirs.append(root / ".agents" / "skills")
            dirs.append(root / "skills")
        except OSError:
            pass
    return [d for d in dirs if d.exists() and d.is_dir()]


def _parse_frontmatter(text: str) -> tuple[dict[str, str], str]:
    if not text.startswith("---"):
        return {}, text
    parts = text.split("---", 2)
    if len(parts) < 3:
        return {}, text
    try:
        meta = yaml.safe_load(parts[1]) or {}
        if not isinstance(meta, dict):
            meta = {}
    except Exception:
        meta = {}
    return {str(k): str(v) for k, v in meta.items()}, parts[2].strip()


def list_installed_skills(project_root: str = "") -> list[dict[str, str]]:
    seen: set[str] = set()
    skills: list[dict[str, str]] = []
    for base in _skill_search_dirs(project_root):
        for skill_md in sorted(base.glob("*/SKILL.md")):
            meta, _ = _parse_frontmatter(skill_md.read_text(encoding="utf-8", errors="replace"))
            name = meta.get("name") or skill_md.parent.name
            if name in seen:
                continue
            seen.add(name)
            skills.append(
                {
                    "name": name,
                    "description": meta.get("description", "")[:240],
                    "path": str(skill_md),
                }
            )
    return skills


def load_skills(skill_names: list[str], project_root: str = "", max_chars_each: int = 6000) -> str:
    if not skill_names:
        return ""
    available = {s["name"]: Path(s["path"]) for s in list_installed_skills(project_root)}
    blocks: list[str] = []
    for name in skill_names:
        p = available.get(name)
        if not p or not p.exists():
            blocks.append(f"[Skill '{name}' not found]")
            continue
        blocks.append(f"=== Skill: {name} ===\n{p.read_text(encoding='utf-8', errors='replace')[:max_chars_each]}")
    return "\n\n".join(blocks)


# ---------------------------------------------------------------------------
# OpenAI Tool Schemas & Dispatcher
# ---------------------------------------------------------------------------

def get_builtin_tool_schemas(
    *,
    enable_fs: bool,
    enable_staging: bool,
    enable_shell: bool,
    enable_web: bool,
    enable_direct_write: bool = False,
) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = []
    if enable_fs:
        tools.extend([
            {
                "type": "function",
                "function": {
                    "name": "fs_list",
                    "description": "List files and directories inside the workspace (secrets/binaries hidden).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "subpath": {"type": "string", "default": ""},
                            "max_entries": {"type": "integer", "default": 120},
                        },
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "fs_search",
                    "description": "Search workspace files with a regex or text pattern; returns path:line_num matches.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "pattern": {"type": "string"},
                            "subpath": {"type": "string", "default": ""},
                            "max_matches": {"type": "integer", "default": 40},
                        },
                        "required": ["pattern"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "fs_read",
                    "description": "Read a specific line range from a workspace file.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "rel_path": {"type": "string"},
                            "start_line": {"type": "integer", "default": 1},
                            "end_line": {"type": "integer", "default": 200},
                        },
                        "required": ["rel_path"],
                    },
                },
            },
        ])
    if enable_staging:
        tools.extend([
            {
                "type": "function",
                "function": {
                    "name": "fs_stage_write",
                    "description": "Stage a new file or edit into .worker_staging/ with unified diff, syntax check, and exported symbols (never overwrites live files).",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "rel_path": {"type": "string"},
                            "content": {"type": "string"},
                        },
                        "required": ["rel_path", "content"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "fs_read_staged",
                    "description": "Read back a file you previously staged in this run by rel_path or job_id.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "rel_path_or_job_id": {"type": "string"},
                            "start_line": {"type": "integer", "default": 1},
                            "end_line": {"type": "integer", "default": 200},
                        },
                        "required": ["rel_path_or_job_id"],
                    },
                },
            },
        ])
    if enable_direct_write:
        tools.append({
            "type": "function",
            "function": {
                "name": "fs_direct_write",
                "description": "Write directly to a workspace file inside project_root (secret files still blocked). Returns unified diff, syntax check, and exported symbols.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "rel_path": {"type": "string"},
                        "content": {"type": "string"},
                    },
                    "required": ["rel_path", "content"],
                },
            },
        })
    if enable_shell:
        tools.append({
            "type": "function",
            "function": {
                "name": "shell_run",
                "description": "Run an allowlisted read/test command inside project_root.",
                "parameters": {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                    },
                    "required": ["command"],
                },
            },
        })
    if enable_web:
        tools.extend([
            {
                "type": "function",
                "function": {
                    "name": "web_search",
                    "description": "Search the public web for docs, issues, or facts.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "query": {"type": "string"},
                            "max_results": {"type": "integer", "default": 5},
                        },
                        "required": ["query"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "web_fetch",
                    "description": "Fetch and extract clean text from a public http(s) URL.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "url": {"type": "string"},
                            "max_chars": {"type": "integer", "default": 8000},
                        },
                        "required": ["url"],
                    },
                },
            },
        ])
    return tools


async def execute_builtin_tool(
    name: str,
    args: dict[str, Any],
    *,
    project_root: str,
    project_id: str,
    allowed_commands: list[str],
    staged_jobs: list[dict[str, Any]],
    shell_profile: str = "strict",
    shell_timeout: int = 30,
    written_files: list[dict[str, Any]] | None = None,
) -> str:
    if name == "fs_list":
        return fs_list(project_root, subpath=str(args.get("subpath") or ""), max_entries=int(args.get("max_entries") or 120))
    if name == "fs_search":
        return fs_search(project_root, pattern=str(args["pattern"]), subpath=str(args.get("subpath") or ""), max_matches=int(args.get("max_matches") or 40))
    if name == "fs_read":
        return fs_read(project_root, rel_path=str(args["rel_path"]), start_line=int(args.get("start_line") or 1), end_line=int(args.get("end_line") or 200))
    if name == "fs_stage_write":
        res = fs_stage_write(project_root, project_id, rel_path=str(args["rel_path"]), content=str(args["content"]))
        staged_jobs.append({
            "job_id": res["job_id"],
            "rel_path": res["rel_path"],
            "lint_status": res["lint_status"],
            "diff_stats": res["diff_stats"],
            "exports": res.get("exports", []),
        })
        return json.dumps(res, indent=2)
    if name == "fs_read_staged":
        return fs_read_staged(
            project_root,
            project_id,
            rel_path_or_job_id=str(args["rel_path_or_job_id"]),
            staged_jobs=staged_jobs,
            start_line=int(args.get("start_line") or 1),
            end_line=int(args.get("end_line") or 200),
        )
    if name == "fs_direct_write":
        res = fs_direct_write(project_root, rel_path=str(args["rel_path"]), content=str(args["content"]))
        if written_files is not None:
            written_files.append({
                "rel_path": res["rel_path"],
                "lint_status": res["lint_status"],
                "diff_stats": res["diff_stats"],
                "exports": res.get("exports", []),
            })
        return json.dumps(res, indent=2)
    if name == "shell_run":
        return shell_run(
            project_root,
            command=str(args["command"]),
            allowed_commands=allowed_commands,
            timeout=shell_timeout,
            shell_profile=shell_profile,
        )
    if name == "web_search":
        return await web_search(query=str(args["query"]), max_results=int(args.get("max_results") or 5))
    if name == "web_fetch":
        return await web_fetch(url=str(args["url"]), max_chars=int(args.get("max_chars") or 8000))
    return json.dumps({"error": f"Unknown builtin tool: {name}"})
