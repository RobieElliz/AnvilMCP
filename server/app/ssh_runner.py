from __future__ import annotations

import base64
import posixpath
from typing import Any

import asyncssh

from .db import sha256_text
from .security import is_secret_or_ignored_path


class SSHTargetError(RuntimeError):
    """Raised for invalid, disabled, or unreachable SSH targets."""


def _validate_target_path(target_cfg: dict[str, Any], remote_path: str) -> str:
    norm = posixpath.normpath(remote_path)
    if not norm.startswith("/"):
        raise SSHTargetError(f"Remote path must be absolute: {remote_path}")
    allowed = [posixpath.normpath(p) for p in (target_cfg.get("allowed_paths") or [])]
    if not allowed:
        raise SSHTargetError("Target has no allowed_paths configured.")
    for base in allowed:
        if norm == base or norm.startswith(base.rstrip("/") + "/"):
            return norm
    raise SSHTargetError(f"Remote path '{norm}' is outside allowed_paths: {allowed}")


async def _connect_target(target_cfg: dict[str, Any]) -> asyncssh.SSHClientConnection:
    if not target_cfg.get("enabled", False):
        raise SSHTargetError("Target is disabled in targets.yaml (set enabled: true to allow).")

    hosts = [h for h in [target_cfg.get("host"), target_cfg.get("lan_host")] if h]
    port = int(target_cfg.get("port", 22))
    user = target_cfg.get("user", "root")
    errors: list[str] = []

    for host in hosts:
        try:
            conn = await asyncssh.connect(
                host,
                port=port,
                username=user,
                known_hosts=None,
                connect_timeout=8,
            )
            return conn
        except Exception as exc:
            errors.append(f"{user}@{host}:{port} -> {type(exc).__name__}: {exc}")

    raise SSHTargetError("SSH connection failed: " + " | ".join(errors))


async def collect_remote_files(
    *,
    target_name: str,
    target_cfg: dict[str, Any],
    paths: list[str],
    max_bytes: int = 400_000,
    max_files: int = 80,
) -> list[dict[str, str]]:
    """Collect text files from an allowlisted remote SSH target."""
    validated_paths = [_validate_target_path(target_cfg, p) for p in paths]
    conn = await _connect_target(target_cfg)
    collected: list[dict[str, str]] = []
    total_bytes = 0

    try:
        async with conn:
            quoted = " ".join(f'"{p}"' for p in validated_paths)
            find_cmd = (
                f"find {quoted} -type f -size -200k 2>/dev/null | head -n {max_files * 3}"
            )
            res = await conn.run(find_cmd, check=False)
            candidates = [ln.strip() for ln in (res.stdout or "").splitlines() if ln.strip()]

            for remote_file in candidates:
                if len(collected) >= max_files or total_bytes >= max_bytes:
                    break
                if is_secret_or_ignored_path(remote_file):
                    continue
                read_res = await conn.run(f'cat "{remote_file}"', check=False, encoding="utf-8", errors="replace")
                if read_res.exit_status != 0:
                    continue
                content = read_res.stdout or ""
                if "\x00" in content[:1024]:
                    continue
                size = len(content.encode("utf-8", errors="ignore"))
                if total_bytes + size > max_bytes:
                    continue
                total_bytes += size
                collected.append({"path": f"{target_name}:{remote_file}", "content": content})
    finally:
        conn.close()

    return collected


async def read_remote_file(
    *,
    target_cfg: dict[str, Any],
    remote_path: str,
) -> tuple[str, bool]:
    """Read a single remote file. Returns (content, exists)."""
    norm = _validate_target_path(target_cfg, remote_path)
    if is_secret_or_ignored_path(norm):
        raise SSHTargetError(f"Access to secret/ignored path blocked: {norm}")

    conn = await _connect_target(target_cfg)
    try:
        async with conn:
            res = await conn.run(
                f'if [ -f "{norm}" ]; then cat "{norm}"; else exit 44; fi',
                check=False,
                encoding="utf-8",
                errors="replace",
            )
            if res.exit_status == 44:
                return "", False
            if res.exit_status != 0:
                raise SSHTargetError(f"Failed reading {norm}: {res.stderr}")
            return res.stdout or "", True
    finally:
        conn.close()


async def apply_remote_file(
    *,
    target_cfg: dict[str, Any],
    remote_path: str,
    expected_base_sha256: str,
    new_content: str,
) -> dict[str, Any]:
    """Verify remote file SHA-256 hasn't drifted, create .bak, and write atomically."""
    norm = _validate_target_path(target_cfg, remote_path)
    if is_secret_or_ignored_path(norm):
        raise SSHTargetError(f"Write to secret/ignored path blocked: {norm}")

    conn = await _connect_target(target_cfg)
    try:
        async with conn:
            res = await conn.run(
                f'if [ -f "{norm}" ]; then cat "{norm}"; else exit 44; fi',
                check=False,
                encoding="utf-8",
                errors="replace",
            )
            if res.exit_status == 44:
                current_sha = sha256_text("")
                existed = False
            elif res.exit_status != 0:
                raise SSHTargetError(f"Failed checking {norm}: {res.stderr}")
            else:
                current_sha = sha256_text(res.stdout or "")
                existed = True

            if current_sha != expected_base_sha256:
                raise SSHTargetError(
                    f"Drift detected on {norm}: expected base SHA {expected_base_sha256[:12]}, "
                    f"found {current_sha[:12]}. Re-stage before applying."
                )

            parent_dir = posixpath.dirname(norm)
            b64 = base64.b64encode(new_content.encode("utf-8")).decode("ascii")
            backup_cmd = f'cp "{norm}" "{norm}.bak" && ' if existed else ""
            write_cmd = (
                f'mkdir -p "{parent_dir}" && '
                f"{backup_cmd}"
                f'printf "%s" "{b64}" | base64 -d > "{norm}.tmp" && '
                f'mv "{norm}.tmp" "{norm}"'
            )
            w_res = await conn.run(write_cmd, check=False)
            if w_res.exit_status != 0:
                raise SSHTargetError(f"Write failed on {norm}: {w_res.stderr}")

            return {"applied": True, "path": norm, "backup": f"{norm}.bak" if existed else None}
    finally:
        conn.close()
