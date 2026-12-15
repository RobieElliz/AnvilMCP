from __future__ import annotations

import asyncio
import os
import re
import shutil
from pathlib import Path
from typing import Any, Literal

import yaml
from fastapi import Depends, FastAPI, HTTPException, Query, status
from fastapi.responses import HTMLResponse
from pydantic import BaseModel, Field, field_validator

from .db import WorkerDB, sha256_text
from .providers import (
    ProviderCallError,
    ProviderNotConfiguredError,
    chat_completion,
    check_providers_health,
    fetch_openrouter_account_spend,
    is_openrouter_configured,
    resolve_providers,
)
from .security import is_secret_or_ignored_path, sanitize_project_id, verify_bearer_token
from .ssh_runner import SSHTargetError, apply_remote_file, collect_remote_files, read_remote_file
from .staging import StagingStore, compute_unified_diff, extract_file_content, new_job_id

_SERVER_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = Path(os.getenv("WORKER_CONFIG_DIR") or (_SERVER_ROOT / "config"))
DATA_DIR = Path(os.getenv("WORKER_DATA_DIR") or (_SERVER_ROOT / "data"))
MAX_INPUT_BYTES = int(os.getenv("MAX_INPUT_BYTES", "400000"))
DEFAULT_MAX_RETURN_CHARS = int(os.getenv("DEFAULT_MAX_RETURN_CHARS", "3000"))


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {}
    data = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    return data if isinstance(data, dict) else {}


class RuntimeConfig:
    def __init__(self, config_dir: Path) -> None:
        self.config_dir = config_dir
        self.providers: dict[str, dict[str, Any]] = {}
        self.models: dict[str, Any] = {}
        self.targets: dict[str, Any] = {}
        self.projects: dict[str, Any] = {}
        self.reload()

    def reload(self) -> None:
        models_path = self.config_dir / "models.yaml"
        example_path = self.config_dir / "models.example.yaml"
        if not models_path.exists() and example_path.exists():
            models_path.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(example_path, models_path)
        models_doc = _load_yaml(models_path)
        self.providers = resolve_providers(models_doc.get("providers"))
        self.models = models_doc.get("tiers", {})
        self.targets = _load_yaml(self.config_dir / "targets.yaml").get("targets", {})
        self.projects = _load_yaml(self.config_dir / "projects.yaml").get("projects", {})

    def get_tier(self, tier: str) -> dict[str, Any]:
        if tier in self.models:
            return self.models[tier]
        if "scout" in self.models:
            return self.models["scout"]
        return {
            "primary": "qwen/qwen4-35b-a3b",
            "fallback": ["qwen/qwen3.8-flash"],
            "temperature": 0.1,
            "max_tokens": 4096,
        }


cfg = RuntimeConfig(CONFIG_DIR)
db = WorkerDB(DATA_DIR / "worker.db")
staging = StagingStore(DATA_DIR / "staging")

app = FastAPI(title="anvil-mcp", version="0.7.1")


# ---------------------------------------------------------------------------
# Request / Response Models
# ---------------------------------------------------------------------------

class FilePayload(BaseModel):
    path: str
    content: str
    project_id: str | None = None


class ScopeSpec(BaseModel):
    project_id: str
    target: str = "local"  # "local" or a target alias in targets.yaml
    paths: list[str] = Field(default_factory=list)
    files: list[FilePayload] = Field(default_factory=list)


class ScanRequest(BaseModel):
    project_id: str = "default"
    mode: Literal["isolated", "multi", "interproject"] = "isolated"
    questions: str
    tier: str = "scout"
    target: str = "local"
    remote_paths: list[str] = Field(default_factory=list)
    files: list[FilePayload] = Field(default_factory=list)
    scopes: list[ScopeSpec] = Field(default_factory=list)
    max_return_chars: int = DEFAULT_MAX_RETURN_CHARS
    bypass_cache: bool = False


class DraftRequest(BaseModel):
    project_id: str = "default"
    target: str = "local"
    file_path: str
    spec: str
    tier: str = "coder"
    original_content: str | None = None
    context_files: list[FilePayload] = Field(default_factory=list)
    max_diff_chars: int = 4000


class BatchDraftItem(BaseModel):
    project_id: str | None = None
    target: str = "local"
    file_path: str
    spec: str
    tier: str = "coder"
    original_content: str | None = None
    context_files: list[FilePayload] = Field(default_factory=list)


class BatchDraftRequest(BaseModel):
    default_project_id: str = "default"
    items: list[BatchDraftItem]


class ReviseRequest(BaseModel):
    job_id: str
    feedback: str
    tier: str | None = None
    max_diff_chars: int = 4000


class ApplyRequest(BaseModel):
    job_id: str
    local_applied: bool = False


class AskRequest(BaseModel):
    project_id: str = "default"
    prompt: str
    tier: str = "scout"
    system_prompt: str | None = None
    context_files: list[FilePayload] = Field(default_factory=list)
    max_return_chars: int = DEFAULT_MAX_RETURN_CHARS


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _truncate(text: str, max_chars: int) -> tuple[str, bool]:
    if max_chars <= 0 or len(text) <= max_chars:
        return text, False
    marker = f"\n\n... [truncated {len(text) - max_chars} chars; narrow scope or increase max_return_chars]"
    return text[:max_chars] + marker, True


def _filter_and_pack_files(
    files: list[FilePayload],
    default_project_id: str,
    max_input_bytes: int = MAX_INPUT_BYTES,
) -> tuple[list[dict[str, str]], list[str]]:
    packed: list[dict[str, str]] = []
    skipped: list[str] = []
    total_bytes = 0

    for f in files:
        if is_secret_or_ignored_path(f.path):
            skipped.append(f.path)
            continue
        size = len(f.content.encode("utf-8", errors="ignore"))
        if total_bytes + size > max_input_bytes:
            skipped.append(f"{f.path} (exceeded tier max_input_bytes={max_input_bytes})")
            continue
        total_bytes += size
        pid = sanitize_project_id(f.project_id or default_project_id)
        packed.append({"project_id": pid, "path": f.path, "content": f.content})

    return packed, skipped


def _handle_openrouter_exception(exc: Exception) -> HTTPException:
    if isinstance(exc, ProviderNotConfiguredError):
        return HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail=str(exc))
    if isinstance(exc, ProviderCallError):
        return HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc))
    return HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc))


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------

STATIC_DIR = Path(__file__).resolve().parent / "static"


@app.get("/", response_class=HTMLResponse)
async def web_dashboard() -> HTMLResponse:
    index_path = STATIC_DIR / "index.html"
    if not index_path.exists():
        return HTMLResponse("<h1>AnvilMCP</h1><p>Dashboard not found.</p>", status_code=200)
    return HTMLResponse(index_path.read_text(encoding="utf-8"))


@app.get("/health")
async def health() -> dict[str, Any]:
    return {
        "status": "ok",
        "service": "anvil-mcp",
        "openrouter_configured": is_openrouter_configured(),
    }


@app.get("/api/v1/status", dependencies=[Depends(verify_bearer_token)])
async def get_status() -> dict[str, Any]:
    spend_30d, provider_health = await asyncio.gather(
        asyncio.to_thread(db.get_spend_summary, 30),
        check_providers_health(cfg.providers),
    )
    return {
        "status": "ok",
        "openrouter_configured": is_openrouter_configured(),
        "providers": provider_health,
        "models": cfg.models,
        "targets": {
            k: {
                "enabled": bool(v.get("enabled", False)),
                "host": v.get("host"),
                "lan_host": v.get("lan_host"),
                "allowed_paths": v.get("allowed_paths", []),
            }
            for k, v in cfg.targets.items()
        },
        "registered_projects": list(cfg.projects.keys()),
        "today_cost_usd": spend_30d["today_cost_usd"],
        "cache_store": spend_30d["cache_store"],
    }


@app.get("/api/v1/jobs", dependencies=[Depends(verify_bearer_token)])
async def get_jobs(
    limit: int = Query(default=25, ge=1, le=100),
    project_id: str | None = Query(default=None),
) -> dict[str, Any]:
    pid = sanitize_project_id(project_id) if project_id else None
    jobs = await asyncio.to_thread(db.list_staged_jobs, limit, pid)
    return {"count": len(jobs), "jobs": jobs}


@app.get("/api/v1/spend", dependencies=[Depends(verify_bearer_token)])
async def get_spend(
    days: int = Query(default=30, ge=1, le=365),
    project_id: str | None = Query(default=None),
) -> dict[str, Any]:
    pid = sanitize_project_id(project_id) if project_id else None
    local_summary, openrouter_info = await asyncio.gather(
        asyncio.to_thread(db.get_spend_summary, days, pid),
        fetch_openrouter_account_spend(),
    )
    return {
        "openrouter_account": openrouter_info,
        "worker_ledger": local_summary,
    }


_CONFIG_NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9._-]{0,47}$")
_VALID_EFFORTS = {"none", "minimal", "low", "medium", "high"}


class TierConfigUpdate(BaseModel):
    primary: str = Field(min_length=1, max_length=160)
    fallback: list[str] = Field(default_factory=list)
    temperature: float = Field(default=0.15, ge=0.0, le=2.0)
    max_tokens: int = Field(default=16384, ge=256, le=200000)
    reasoning: dict[str, Any] | None = None
    local_only: bool = False
    max_input_bytes: int | None = Field(default=None, ge=4096, le=2000000)
    description: str = Field(default="", max_length=300)

    @field_validator("primary")
    @classmethod
    def _clean_primary(cls, v: str) -> str:
        s = v.strip()
        if not s:
            raise ValueError("primary model cannot be empty.")
        return s

    @field_validator("reasoning")
    @classmethod
    def _validate_reasoning(cls, v: dict[str, Any] | None) -> dict[str, Any] | None:
        if v is None:
            return None
        effort = v.get("effort")
        if effort is not None and effort not in _VALID_EFFORTS:
            raise ValueError(f"Invalid reasoning.effort '{effort}'; expected one of {sorted(_VALID_EFFORTS)}")
        return v


class ProviderConfigUpdate(BaseModel):
    type: Literal["openrouter", "ollama", "openai_compatible"] = "openai_compatible"
    base_url: str = Field(min_length=8, max_length=300)
    enabled: bool = True
    num_ctx: int | None = Field(default=None, ge=2048, le=1048576)

    @field_validator("base_url")
    @classmethod
    def _validate_url(cls, v: str) -> str:
        s = v.strip()
        if not (s.startswith("http://") or s.startswith("https://")):
            raise ValueError("base_url must start with http:// or https://")
        return s


CONFIG_PRESETS: dict[str, dict[str, Any]] = {
    "budget_openrouter": {
        "label": "Budget OpenRouter (<1¢)",
        "description": "Cloud-only OpenRouter routing using Qwen4 35B A3B (scout) + DeepSeek V4.1 Flash 1017 (coder/writer).",
        "tiers": {
            "scout": {
                "primary": "qwen/qwen4-35b-a3b",
                "fallback": ["deepseek/deepseek-v4.1-flash", "qwen/qwen3.8-flash"],
                "temperature": 0.1,
                "max_tokens": 12288,
                "reasoning": {"effort": "low", "exclude": True},
                "description": "Fast, ultra-low-cost scanning, extraction, and inter-project comparison.",
            },
            "coder": {
                "primary": "deepseek/deepseek-v4.1-flash-1214",
                "fallback": ["deepseek/deepseek-v4.1-flash"],
                "temperature": 0.15,
                "max_tokens": 32768,
                "reasoning": {"effort": "medium", "exclude": True},
                "description": "Code generation, boilerplate, unit tests, and mechanical refactors.",
            },
            "writer": {
                "primary": "deepseek/deepseek-v4.1-flash-1214",
                "fallback": ["deepseek/deepseek-v4.1-flash"],
                "temperature": 0.25,
                "max_tokens": 24576,
                "reasoning": {"effort": "low", "exclude": True},
                "description": "Documentation, markdown guides, changelogs, and structured summaries.",
            },
            "forge": {
                "primary": "deepseek/deepseek-v4.1-flash-1214",
                "fallback": ["qwen/qwen4-35b-a3b", "deepseek/deepseek-v4.1-flash"],
                "temperature": 0.15,
                "max_tokens": 32768,
                "reasoning": {"effort": "high", "exclude": True},
                "description": "Long-horizon autonomous Forge subagent mode (1M-context capable, unlocked steps, watchdog-monitored).",
            },
        },
    },
    "local_ollama": {
        "label": "100% Local Ollama ($0)",
        "description": "Enables Ollama and routes scout/coder/writer locally with local_only: true privacy lock.",
        "enable_provider": "ollama",
        "tiers": {
            "scout": {
                "primary": "ollama/qwen3:8b",
                "fallback": [],
                "local_only": True,
                "max_input_bytes": 80000,
                "temperature": 0.1,
                "max_tokens": 8192,
                "description": "100% local Ollama repo scanner ($0.00).",
            },
            "coder": {
                "primary": "ollama/qwen2.5-coder:14b",
                "fallback": [],
                "local_only": True,
                "max_input_bytes": 80000,
                "temperature": 0.15,
                "max_tokens": 12288,
                "description": "100% local Ollama coder ($0.00).",
            },
            "writer": {
                "primary": "ollama/qwen3:8b",
                "fallback": [],
                "local_only": True,
                "max_input_bytes": 80000,
                "temperature": 0.25,
                "max_tokens": 8192,
                "description": "100% local Ollama docs writer ($0.00).",
            },
        },
    },
    "hybrid": {
        "label": "Hybrid (Local + Cloud Fallback)",
        "description": "Tries local Ollama first ($0.00) for local-scout, with automatic OpenRouter fallback if offline.",
        "enable_provider": "ollama",
        "tiers": {
            "scout": {
                "primary": "qwen/qwen4-35b-a3b",
                "fallback": ["deepseek/deepseek-v4.1-flash"],
                "temperature": 0.1,
                "max_tokens": 12288,
                "reasoning": {"effort": "low", "exclude": True},
                "description": "Cloud scout with reasoning effort capped low.",
            },
            "coder": {
                "primary": "deepseek/deepseek-v4.1-flash-1214",
                "fallback": ["deepseek/deepseek-v4.1-flash"],
                "temperature": 0.15,
                "max_tokens": 32768,
                "reasoning": {"effort": "medium", "exclude": True},
                "description": "Cloud coder with medium reasoning and 32k completion headroom.",
            },
            "local-scout": {
                "primary": "ollama/qwen3:8b",
                "fallback": ["openrouter/qwen/qwen4-35b-a3b"],
                "local_only": False,
                "max_input_bytes": 80000,
                "temperature": 0.1,
                "max_tokens": 8192,
                "description": "Local GPU first ($0.00) -> OpenRouter fallback if asleep.",
            },
            "private": {
                "primary": "ollama/qwen2.5-coder:14b",
                "fallback": [],
                "local_only": True,
                "max_input_bytes": 80000,
                "temperature": 0.1,
                "max_tokens": 8192,
                "description": "Strict offline privacy lock (local_only: true).",
            },
            "forge": {
                "primary": "deepseek/deepseek-v4.1-flash-1214",
                "fallback": ["qwen/qwen4-35b-a3b", "deepseek/deepseek-v4.1-flash"],
                "temperature": 0.15,
                "max_tokens": 32768,
                "reasoning": {"effort": "high", "exclude": True},
                "description": "Long-horizon autonomous Forge subagent mode (1M-context capable, unlocked steps, watchdog-monitored).",
            },
        },
    },
}


def _validate_config_slug(name: str, kind: str) -> str:
    cleaned = name.strip()
    if not _CONFIG_NAME_RE.match(cleaned):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=f"Invalid {kind} name '{name}'. Use alphanumeric, '.', '_', '-' (1-48 chars).",
        )
    return cleaned


def _save_models_yaml(doc: dict[str, Any]) -> None:
    models_path = cfg.config_dir / "models.yaml"
    models_path.parent.mkdir(parents=True, exist_ok=True)
    if models_path.exists():
        shutil.copy2(models_path, cfg.config_dir / "models.yaml.bak")
    tmp_path = cfg.config_dir / "models.yaml.tmp"
    tmp_path.write_text(
        yaml.safe_dump(doc, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    tmp_path.replace(models_path)
    cfg.reload()


@app.post("/api/v1/reload", dependencies=[Depends(verify_bearer_token)])
async def reload_config() -> dict[str, Any]:
    cfg.reload()
    return {
        "reloaded": True,
        "tiers": list(cfg.models.keys()),
        "targets": list(cfg.targets.keys()),
        "projects": list(cfg.projects.keys()),
    }


@app.get("/api/v1/config", dependencies=[Depends(verify_bearer_token)])
async def get_config() -> dict[str, Any]:
    raw_doc = _load_yaml(cfg.config_dir / "models.yaml")
    safe_providers = {
        name: {k: v for k, v in pcfg.items() if "key" not in k.lower() and "secret" not in k.lower()}
        for name, pcfg in cfg.providers.items()
    }
    return {
        "providers": safe_providers,
        "tiers": raw_doc.get("tiers", cfg.models),
        "presets": {
            k: {"label": v["label"], "description": v["description"]}
            for k, v in CONFIG_PRESETS.items()
        },
    }


@app.put("/api/v1/config/tier/{tier_name}", dependencies=[Depends(verify_bearer_token)])
async def upsert_tier_config(tier_name: str, body: TierConfigUpdate) -> dict[str, Any]:
    tname = _validate_config_slug(tier_name, "tier")
    doc = _load_yaml(cfg.config_dir / "models.yaml")
    doc.setdefault("providers", cfg.providers)
    tiers = doc.setdefault("tiers", {})
    tier_dict: dict[str, Any] = {
        "primary": body.primary,
        "fallback": [f.strip() for f in body.fallback if f.strip()],
        "temperature": body.temperature,
        "max_tokens": body.max_tokens,
        "local_only": body.local_only,
    }
    if body.reasoning is not None:
        tier_dict["reasoning"] = body.reasoning
    if body.max_input_bytes is not None:
        tier_dict["max_input_bytes"] = body.max_input_bytes
    if body.description:
        tier_dict["description"] = body.description
    tiers[tname] = tier_dict
    _save_models_yaml(doc)
    return {"saved": True, "tier": tname, "config": cfg.models.get(tname)}


@app.delete("/api/v1/config/tier/{tier_name}", dependencies=[Depends(verify_bearer_token)])
async def delete_tier_config(tier_name: str) -> dict[str, Any]:
    tname = _validate_config_slug(tier_name, "tier")
    doc = _load_yaml(cfg.config_dir / "models.yaml")
    tiers = doc.get("tiers") or {}
    if tname not in tiers:
        raise HTTPException(status_code=404, detail=f"Tier '{tname}' not found.")
    if len(tiers) <= 1:
        raise HTTPException(status_code=400, detail="Cannot delete the last remaining tier.")
    del tiers[tname]
    _save_models_yaml(doc)
    return {"deleted": True, "tier": tname, "remaining_tiers": list(cfg.models.keys())}


@app.put("/api/v1/config/provider/{provider_name}", dependencies=[Depends(verify_bearer_token)])
async def upsert_provider_config(provider_name: str, body: ProviderConfigUpdate) -> dict[str, Any]:
    pname = _validate_config_slug(provider_name, "provider")
    doc = _load_yaml(cfg.config_dir / "models.yaml")
    providers = doc.setdefault("providers", {})
    p_dict: dict[str, Any] = {
        "type": body.type,
        "base_url": body.base_url,
        "enabled": body.enabled,
    }
    if body.num_ctx is not None:
        p_dict["num_ctx"] = body.num_ctx
    providers[pname] = p_dict
    _save_models_yaml(doc)
    return {"saved": True, "provider": pname, "config": cfg.providers.get(pname)}


@app.post("/api/v1/config/preset/{preset_name}", dependencies=[Depends(verify_bearer_token)])
async def apply_config_preset(preset_name: str) -> dict[str, Any]:
    preset = CONFIG_PRESETS.get(preset_name)
    if not preset:
        raise HTTPException(
            status_code=404,
            detail=f"Unknown preset '{preset_name}'. Available: {list(CONFIG_PRESETS.keys())}",
        )
    doc = _load_yaml(cfg.config_dir / "models.yaml")
    providers = doc.setdefault("providers", {})
    if not providers:
        providers.update({
            k: {pk: pv for pk, pv in v.items() if "key" not in pk.lower()}
            for k, v in cfg.providers.items()
        })
    enable_prov = preset.get("enable_provider")
    if enable_prov and enable_prov in providers:
        providers[enable_prov]["enabled"] = True
    doc["tiers"] = dict(preset["tiers"])
    _save_models_yaml(doc)
    return {"applied_preset": preset_name, "tiers": list(cfg.models.keys())}


@app.post("/api/v1/cache/clear", dependencies=[Depends(verify_bearer_token)])
async def clear_cache(project_id: str | None = Query(default=None)) -> dict[str, Any]:
    pid = sanitize_project_id(project_id) if project_id else None
    deleted = db.clear_scan_cache(pid)
    return {"cleared": True, "project_id": pid, "deleted_entries": deleted}


@app.post("/api/v1/scan", dependencies=[Depends(verify_bearer_token)])
async def scan_files(req: ScanRequest) -> dict[str, Any]:
    pid = sanitize_project_id(req.project_id)
    tier_cfg = cfg.get_tier(req.tier)
    primary_model = tier_cfg["primary"]
    tier_max_bytes = min(int(tier_cfg.get("max_input_bytes") or MAX_INPUT_BYTES), MAX_INPUT_BYTES)

    gathered: list[dict[str, str]] = []
    skipped: list[str] = []

    if req.files:
        packed, sk = _filter_and_pack_files(req.files, pid, max_input_bytes=tier_max_bytes)
        gathered.extend(packed)
        skipped.extend(sk)

    if req.target != "local" and req.remote_paths:
        target_cfg = cfg.targets.get(req.target)
        if not target_cfg:
            raise HTTPException(status_code=404, detail=f"Unknown SSH target: {req.target}")
        try:
            remote_files = await collect_remote_files(
                target_name=req.target,
                target_cfg=target_cfg,
                paths=req.remote_paths,
                max_bytes=MAX_INPUT_BYTES,
            )
            for rf in remote_files:
                gathered.append({"project_id": pid, "path": rf["path"], "content": rf["content"]})
        except SSHTargetError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    for scope in req.scopes:
        spid = sanitize_project_id(scope.project_id)
        if scope.files:
            packed, sk = _filter_and_pack_files(scope.files, spid)
            gathered.extend(packed)
            skipped.extend(sk)
        if scope.target != "local" and scope.paths:
            target_cfg = cfg.targets.get(scope.target)
            if not target_cfg:
                raise HTTPException(status_code=404, detail=f"Unknown SSH target: {scope.target}")
            try:
                remote_files = await collect_remote_files(
                    target_name=scope.target,
                    target_cfg=target_cfg,
                    paths=scope.paths,
                    max_bytes=MAX_INPUT_BYTES // max(len(req.scopes), 1),
                )
                for rf in remote_files:
                    gathered.append({"project_id": spid, "path": rf["path"], "content": rf["content"]})
            except SSHTargetError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not gathered:
        raise HTTPException(status_code=400, detail="No readable, non-secret files provided or matched.")

    # Deterministic content hash across project_id + path + content
    sorted_items = sorted(gathered, key=lambda x: (x["project_id"], x["path"]))
    hash_input = "\n".join(
        f"{item['project_id']}:{item['path']}:{sha256_text(item['content'])}"
        for item in sorted_items
    )
    content_hash = sha256_text(hash_input)
    prompt_hash = sha256_text(req.questions.strip())
    cache_key = db.build_scan_cache_key(pid, req.mode, content_hash, prompt_hash, primary_model)

    if not req.bypass_cache:
        cached = db.get_scan_cache(cache_key)
        if cached:
            saved = float(cached.get("last_cost_usd") or 0.0)
            db.record_spend(
                project_id=pid,
                endpoint="/api/v1/scan",
                tier=req.tier,
                model=cached["model"],
                cost_usd=0.0,
                cache_hit=True,
                saved_usd=saved,
            )
            answer, truncated = _truncate(cached["response_text"], req.max_return_chars)
            return {
                "project_id": pid,
                "mode": req.mode,
                "cache_hit": True,
                "model": cached["model"],
                "cost_usd": 0.0,
                "saved_usd": saved,
                "files_scanned": len(sorted_items),
                "skipped_files": skipped[:20],
                "truncated": truncated,
                "answer": answer,
            }

    if req.mode == "interproject":
        mode_instruction = (
            "You are performing an INTER-PROJECT comparison across multiple isolated projects. "
            "Always cite [project_id] path:line_number. Compare patterns, shared interfaces, "
            "divergences, and compatibility risks concisely."
        )
    elif req.mode == "multi":
        mode_instruction = (
            "You are scanning MULTIPLE projects in parallel. Group findings clearly by [project_id] "
            "with exact path:line_number citations. Keep each section tight and factual."
        )
    else:
        mode_instruction = (
            "You are scanning an ISOLATED project. Return a concise, factual brief with exact "
            "path:line_number citations. Do not invent code or paths not shown."
        )
    mode_instruction += (
        f"\nTarget output length: under {req.max_return_chars} characters. "
        "Be dense, structured, and cite exact path:line_number."
    )

    corpus_blocks = []
    for item in sorted_items:
        lines = item["content"].splitlines()
        numbered = "\n".join(f"{i+1}: {ln}" for i, ln in enumerate(lines))
        corpus_blocks.append(f"=== [{item['project_id']}] {item['path']} ===\n{numbered}")
    corpus = "\n\n".join(corpus_blocks)

    messages = [
        {"role": "system", "content": mode_instruction},
        {
            "role": "user",
            "content": f"Questions / Extraction Spec:\n{req.questions}\n\nFiles:\n{corpus}",
        },
    ]

    try:
        result = await chat_completion(
            messages=messages,
            primary_model=primary_model,
            fallback_models=tier_cfg.get("fallback", []),
            providers_cfg=cfg.providers,
            local_only=bool(tier_cfg.get("local_only", False)),
            temperature=float(tier_cfg.get("temperature", 0.1)),
            max_tokens=int(tier_cfg.get("max_tokens", 8192)),
            reasoning=tier_cfg.get("reasoning"),
        )
    except Exception as exc:
        raise _handle_openrouter_exception(exc) from exc

    # Never cache empty or severely truncated responses
    should_cache = bool(result.content.strip()) and not (
        result.finish_reason == "length" and len(result.content.strip()) < 200
    )
    if should_cache:
        db.put_scan_cache(
            cache_key=cache_key,
            project_id=pid,
            scope_mode=req.mode,
            content_hash=content_hash,
            prompt_hash=prompt_hash,
            model=result.model,
            response_text=result.content,
            last_cost_usd=result.cost_usd,
        )
    db.record_spend(
        project_id=pid,
        endpoint="/api/v1/scan",
        tier=req.tier,
        provider=result.provider,
        model=result.model,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        reasoning_tokens=result.reasoning_tokens,
        total_tokens=result.total_tokens,
        cost_usd=result.cost_usd,
        cache_hit=False,
        finish_reason=result.finish_reason,
    )

    answer, truncated = _truncate(result.content, req.max_return_chars)
    files_manifest = [
        {"path": item["path"], "bytes": len(item["content"].encode("utf-8", errors="ignore"))}
        for item in sorted_items
    ]
    resp_payload: dict[str, Any] = {
        "project_id": pid,
        "mode": req.mode,
        "cache_hit": False,
        "cached_for_reuse": should_cache,
        "provider": result.provider,
        "model": result.model,
        "finish_reason": result.finish_reason,
        "tokens": result.total_tokens,
        "completion_tokens": result.completion_tokens,
        "reasoning_tokens": result.reasoning_tokens,
        "cost_usd": result.cost_usd,
        "files_scanned": len(sorted_items),
        "files_manifest": files_manifest,
        "skipped_files": skipped[:20],
        "truncated": truncated,
        "answer": answer,
    }
    if result.finish_reason == "length":
        resp_payload["warning"] = (
            "Model hit max_tokens ceiling; output may be incomplete. Narrow globs or raise tier max_tokens."
        )
    return resp_payload


async def _run_single_draft(req: DraftRequest) -> dict[str, Any]:
    pid = sanitize_project_id(req.project_id)
    if is_secret_or_ignored_path(req.file_path):
        raise HTTPException(status_code=400, detail=f"Refusing secret/ignored path: {req.file_path}")

    original_content = req.original_content
    if original_content is None and req.target != "local":
        target_cfg = cfg.targets.get(req.target)
        if not target_cfg:
            raise HTTPException(status_code=404, detail=f"Unknown SSH target: {req.target}")
        try:
            original_content, _ = await read_remote_file(
                target_cfg=target_cfg, remote_path=req.file_path
            )
        except SSHTargetError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
    if original_content is None:
        original_content = ""

    ctx_packed, _ = _filter_and_pack_files(req.context_files, pid)
    ctx_str = "\n\n".join(f"=== {c['path']} ===\n{c['content']}" for c in ctx_packed)

    tier_cfg = cfg.get_tier(req.tier)
    system_prompt = (
        "You are a precise code/document generator. Output ONLY the complete, final content "
        "of the target file—no prose, no explanations, no surrounding commentary. "
        "Follow every signature, constraint, and style requirement in the specification."
    )
    user_parts = [
        f"Project: {pid}",
        f"Target file: {req.file_path}",
        f"Specification:\n{req.spec}",
    ]
    if original_content:
        user_parts.append(f"Current file content:\n{original_content}")
    if ctx_str:
        user_parts.append(f"Reference context files:\n{ctx_str}")

    try:
        result = await chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": "\n\n".join(user_parts)},
            ],
            primary_model=tier_cfg["primary"],
            fallback_models=tier_cfg.get("fallback", []),
            providers_cfg=cfg.providers,
            local_only=bool(tier_cfg.get("local_only", False)),
            temperature=float(tier_cfg.get("temperature", 0.15)),
            max_tokens=int(tier_cfg.get("max_tokens", 16384)),
            reasoning=tier_cfg.get("reasoning"),
        )
    except Exception as exc:
        raise _handle_openrouter_exception(exc) from exc

    staged_content = extract_file_content(result.content)
    diff_text, diff_stats = compute_unified_diff(original_content, staged_content, req.file_path)
    base_sha = sha256_text(original_content)
    job_id = new_job_id()

    db.save_staged_job(
        job_id=job_id,
        project_id=pid,
        target=req.target,
        file_path=req.file_path,
        base_sha256=base_sha,
        staged_content=staged_content,
        diff_text=diff_text,
        status="staged",
        tier=req.tier,
        model=result.model,
        cost_usd=result.cost_usd,
    )
    staging.write_stage_files(
        project_id=pid,
        job_id=job_id,
        file_path=req.file_path,
        staged_content=staged_content,
        diff_text=diff_text,
        meta={
            "target": req.target,
            "base_sha256": base_sha,
            "tier": req.tier,
            "model": result.model,
            "cost_usd": result.cost_usd,
        },
    )
    db.record_spend(
        project_id=pid,
        endpoint="/api/v1/draft",
        tier=req.tier,
        provider=result.provider,
        model=result.model,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        reasoning_tokens=result.reasoning_tokens,
        total_tokens=result.total_tokens,
        cost_usd=result.cost_usd,
        finish_reason=result.finish_reason,
        job_id=job_id,
    )

    capped_diff, diff_truncated = _truncate(diff_text, req.max_diff_chars)
    draft_resp: dict[str, Any] = {
        "job_id": job_id,
        "project_id": pid,
        "target": req.target,
        "file_path": req.file_path,
        "base_sha256": base_sha,
        "status": "staged",
        "provider": result.provider,
        "model": result.model,
        "finish_reason": result.finish_reason,
        "tokens": result.total_tokens,
        "completion_tokens": result.completion_tokens,
        "reasoning_tokens": result.reasoning_tokens,
        "cost_usd": result.cost_usd,
        "diff_stats": diff_stats,
        "diff_truncated": diff_truncated,
        "diff": capped_diff,
        "staged_content": staged_content,
    }
    if result.finish_reason == "length":
        draft_resp["warning"] = (
            "Model hit max_tokens ceiling; staged file may be truncated. Check diff or raise tier max_tokens."
        )
    return draft_resp


@app.post("/api/v1/draft", dependencies=[Depends(verify_bearer_token)])
async def draft_file(req: DraftRequest) -> dict[str, Any]:
    return await _run_single_draft(req)


@app.post("/api/v1/batch_draft", dependencies=[Depends(verify_bearer_token)])
async def batch_draft(req: BatchDraftRequest) -> dict[str, Any]:
    if not req.items:
        raise HTTPException(status_code=400, detail="items cannot be empty.")
    tasks = [
        _run_single_draft(
            DraftRequest(
                project_id=item.project_id or req.default_project_id,
                target=item.target,
                file_path=item.file_path,
                spec=item.spec,
                tier=item.tier,
                original_content=item.original_content,
                context_files=item.context_files,
                max_diff_chars=2500,
            )
        )
        for item in req.items
    ]
    results = await asyncio.gather(*tasks, return_exceptions=True)
    jobs: list[dict[str, Any]] = []
    total_cost = 0.0
    for idx, r in enumerate(results):
        if isinstance(r, Exception):
            jobs.append({"file_path": req.items[idx].file_path, "status": "error", "error": str(r)})
        else:
            total_cost += float(r.get("cost_usd") or 0.0)
            jobs.append(r)
    return {"count": len(jobs), "total_cost_usd": round(total_cost, 6), "jobs": jobs}


@app.post("/api/v1/revise", dependencies=[Depends(verify_bearer_token)])
async def revise_staged(req: ReviseRequest) -> dict[str, Any]:
    job = db.get_staged_job(req.job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {req.job_id}")

    tier = req.tier or job["tier"]
    tier_cfg = cfg.get_tier(tier)

    system_prompt = (
        "You are revising a previously drafted file based on reviewer feedback. "
        "Output ONLY the complete revised file content—no prose, no explanations."
    )
    user_prompt = (
        f"File: {job['file_path']}\n"
        f"Reviewer Feedback:\n{req.feedback}\n\n"
        f"Previous Draft:\n{job['staged_content']}"
    )

    try:
        result = await chat_completion(
            messages=[
                {"role": "system", "content": system_prompt},
                {"role": "user", "content": user_prompt},
            ],
            primary_model=tier_cfg["primary"],
            fallback_models=tier_cfg.get("fallback", []),
            providers_cfg=cfg.providers,
            local_only=bool(tier_cfg.get("local_only", False)),
            temperature=float(tier_cfg.get("temperature", 0.15)),
            max_tokens=int(tier_cfg.get("max_tokens", 16384)),
            reasoning=tier_cfg.get("reasoning"),
        )
    except Exception as exc:
        raise _handle_openrouter_exception(exc) from exc

    new_staged = extract_file_content(result.content)
    # Recompute diff against original draft's base if available, else against previous staged
    diff_text, diff_stats = compute_unified_diff(job["staged_content"], new_staged, job["file_path"])

    db.save_staged_job(
        job_id=job["job_id"],
        project_id=job["project_id"],
        target=job["target"],
        file_path=job["file_path"],
        base_sha256=job["base_sha256"],
        staged_content=new_staged,
        diff_text=diff_text,
        status="revised",
        tier=tier,
        model=result.model,
        cost_usd=result.cost_usd,
    )
    staging.write_stage_files(
        project_id=job["project_id"],
        job_id=job["job_id"],
        file_path=job["file_path"],
        staged_content=new_staged,
        diff_text=diff_text,
        meta={"target": job["target"], "status": "revised", "model": result.model},
    )
    db.record_spend(
        project_id=job["project_id"],
        endpoint="/api/v1/revise",
        tier=tier,
        provider=result.provider,
        model=result.model,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        reasoning_tokens=result.reasoning_tokens,
        total_tokens=result.total_tokens,
        cost_usd=result.cost_usd,
        finish_reason=result.finish_reason,
        job_id=job["job_id"],
    )

    capped_diff, diff_truncated = _truncate(diff_text, req.max_diff_chars)
    rev_resp: dict[str, Any] = {
        "job_id": job["job_id"],
        "project_id": job["project_id"],
        "file_path": job["file_path"],
        "base_sha256": job["base_sha256"],
        "status": "revised",
        "provider": result.provider,
        "model": result.model,
        "finish_reason": result.finish_reason,
        "completion_tokens": result.completion_tokens,
        "reasoning_tokens": result.reasoning_tokens,
        "cost_usd": result.cost_usd,
        "diff_stats": diff_stats,
        "diff_truncated": diff_truncated,
        "diff_from_prev_draft": capped_diff,
        "staged_content": new_staged,
    }
    if result.finish_reason == "length":
        rev_resp["warning"] = (
            "Model hit max_tokens ceiling; revised file may be truncated."
        )
    return rev_resp


@app.post("/api/v1/apply", dependencies=[Depends(verify_bearer_token)])
async def apply_staged(req: ApplyRequest) -> dict[str, Any]:
    job = db.get_staged_job(req.job_id)
    if not job:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {req.job_id}")

    if job["target"] == "local":
        if req.local_applied:
            db.update_staged_job_status(job["job_id"], "applied")
            return {"job_id": job["job_id"], "status": "applied", "target": "local"}
        return {
            "job_id": job["job_id"],
            "project_id": job["project_id"],
            "target": "local",
            "file_path": job["file_path"],
            "base_sha256": job["base_sha256"],
            "staged_content": job["staged_content"],
        }

    target_cfg = cfg.targets.get(job["target"])
    if not target_cfg:
        raise HTTPException(status_code=404, detail=f"Unknown SSH target: {job['target']}")
    try:
        res = await apply_remote_file(
            target_cfg=target_cfg,
            remote_path=job["file_path"],
            expected_base_sha256=job["base_sha256"],
            new_content=job["staged_content"],
        )
    except SSHTargetError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    db.update_staged_job_status(job["job_id"], "applied")
    return {"job_id": job["job_id"], "project_id": job["project_id"], "target": job["target"], **res}


@app.post("/api/v1/ask", dependencies=[Depends(verify_bearer_token)])
async def ask_worker(req: AskRequest) -> dict[str, Any]:
    pid = sanitize_project_id(req.project_id)
    tier_cfg = cfg.get_tier(req.tier)
    ctx_packed, skipped = _filter_and_pack_files(req.context_files, pid)
    ctx_str = "\n\n".join(f"=== {c['path']} ===\n{c['content']}" for c in ctx_packed)

    sys_prompt = req.system_prompt or "Be concise, accurate, and direct."
    user_msg = req.prompt if not ctx_str else f"{req.prompt}\n\nContext:\n{ctx_str}"

    try:
        result = await chat_completion(
            messages=[
                {"role": "system", "content": sys_prompt},
                {"role": "user", "content": user_msg},
            ],
            primary_model=tier_cfg["primary"],
            fallback_models=tier_cfg.get("fallback", []),
            providers_cfg=cfg.providers,
            local_only=bool(tier_cfg.get("local_only", False)),
            temperature=float(tier_cfg.get("temperature", 0.15)),
            max_tokens=int(tier_cfg.get("max_tokens", 8192)),
            reasoning=tier_cfg.get("reasoning"),
        )
    except Exception as exc:
        raise _handle_openrouter_exception(exc) from exc

    db.record_spend(
        project_id=pid,
        endpoint="/api/v1/ask",
        tier=req.tier,
        provider=result.provider,
        model=result.model,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        reasoning_tokens=result.reasoning_tokens,
        total_tokens=result.total_tokens,
        cost_usd=result.cost_usd,
        finish_reason=result.finish_reason,
    )

    answer, truncated = _truncate(result.content, req.max_return_chars)
    ask_resp: dict[str, Any] = {
        "project_id": pid,
        "model": result.model,
        "finish_reason": result.finish_reason,
        "tokens": result.total_tokens,
        "completion_tokens": result.completion_tokens,
        "reasoning_tokens": result.reasoning_tokens,
        "cost_usd": result.cost_usd,
        "skipped_files": skipped[:20],
        "truncated": truncated,
        "answer": answer,
    }
    if result.finish_reason == "length":
        ask_resp["warning"] = "Model hit max_tokens ceiling; output may be incomplete."
    return ask_resp


class AgentStepRequest(BaseModel):
    project_id: str = "default"
    tier: str = "scout"
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]] = Field(default_factory=list)
    tool_choice: Any = "auto"
    max_tokens: int | None = None


@app.post("/api/v1/agent_step", dependencies=[Depends(verify_bearer_token)])
async def agent_step(req: AgentStepRequest) -> dict[str, Any]:
    pid = sanitize_project_id(req.project_id)
    tier_cfg = cfg.get_tier(req.tier)
    max_toks = int(req.max_tokens or tier_cfg.get("max_tokens", 12288))

    try:
        result = await chat_completion(
            messages=req.messages,
            primary_model=tier_cfg["primary"],
            fallback_models=tier_cfg.get("fallback", []),
            providers_cfg=cfg.providers,
            local_only=bool(tier_cfg.get("local_only", False)),
            temperature=float(tier_cfg.get("temperature", 0.15)),
            max_tokens=max_toks,
            reasoning=tier_cfg.get("reasoning"),
            tools=req.tools or None,
            tool_choice=req.tool_choice if req.tools else None,
        )
    except Exception as exc:
        raise _handle_openrouter_exception(exc) from exc

    db.record_spend(
        project_id=pid,
        endpoint="/api/v1/agent_step",
        tier=req.tier,
        provider=result.provider,
        model=result.model,
        prompt_tokens=result.prompt_tokens,
        completion_tokens=result.completion_tokens,
        reasoning_tokens=result.reasoning_tokens,
        total_tokens=result.total_tokens,
        cost_usd=result.cost_usd,
        finish_reason=result.finish_reason,
    )

    return {
        "done": not bool(result.tool_calls),
        "content": result.content,
        "tool_calls": result.tool_calls,
        "finish_reason": result.finish_reason,
        "provider": result.provider,
        "model": result.model,
        "tokens": result.total_tokens,
        "completion_tokens": result.completion_tokens,
        "reasoning_tokens": result.reasoning_tokens,
        "cost_usd": result.cost_usd,
    }


class ForgeRunHeartbeat(BaseModel):
    project_id: str = "default"
    tier: str = "forge"
    status: str = "running"
    step_count: int = 0
    cost_usd: float = 0.0
    tokens: int = 0
    soft_budget_usd: float = 0.25
    current_phase: str = ""
    last_action: str = ""
    block_reason: str = ""
    summary: str = ""


@app.post("/api/v1/runs/{run_id}", dependencies=[Depends(verify_bearer_token)])
async def upsert_forge_run_heartbeat(run_id: str, req: ForgeRunHeartbeat) -> dict[str, Any]:
    rid = _validate_config_slug(run_id, "run_id")
    pid = sanitize_project_id(req.project_id)
    db.upsert_forge_run(
        run_id=rid,
        project_id=pid,
        tier=req.tier,
        status=req.status,
        step_count=req.step_count,
        cost_usd=req.cost_usd,
        tokens=req.tokens,
        soft_budget_usd=req.soft_budget_usd,
        current_phase=req.current_phase,
        last_action=req.last_action,
        block_reason=req.block_reason,
        summary=req.summary,
    )
    return {"status": "ok", "run_id": rid, "project_id": pid}


@app.get("/api/v1/runs", dependencies=[Depends(verify_bearer_token)])
async def list_forge_runs_endpoint(
    limit: int = Query(default=20, ge=1, le=100),
    project_id: str | None = Query(default=None),
) -> dict[str, Any]:
    pid = sanitize_project_id(project_id) if project_id else None
    runs = db.list_forge_runs(limit=limit, project_id=pid)
    return {"status": "ok", "runs": runs}
