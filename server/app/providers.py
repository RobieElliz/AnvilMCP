from __future__ import annotations

import asyncio
import os
import re
from dataclasses import dataclass, field
from typing import Any

import httpx

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"
_THINK_BLOCK_RE = re.compile(r"<think>.*?</think>", re.DOTALL | re.IGNORECASE)
_ENV_SUB_RE = re.compile(r"\$\{([A-Za-z0-9_]+)(?::-(.*?))?\}")


class ProviderNotConfiguredError(RuntimeError):
    """Raised when a required provider (e.g. OpenRouter API key) is missing."""


class ProviderCallError(RuntimeError):
    """Raised when all primary + fallback provider/model calls fail."""


@dataclass
class CompletionResult:
    content: str
    model: str
    provider: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    finish_reason: str = "stop"
    reasoning_tokens: int = 0
    tool_calls: list[dict[str, Any]] = field(default_factory=list)


def expand_env_vars(value: Any) -> Any:
    """Recursively expand ${VAR:-default} placeholders in YAML config values."""
    if isinstance(value, str):
        def _repl(match: re.Match[str]) -> str:
            var_name = match.group(1)
            default = match.group(2) if match.group(2) is not None else ""
            return os.getenv(var_name, "") or default
        return _ENV_SUB_RE.sub(_repl, value)
    if isinstance(value, dict):
        return {k: expand_env_vars(v) for k, v in value.items()}
    if isinstance(value, list):
        return [expand_env_vars(v) for v in value]
    return value


def strip_think_tags(text: str) -> tuple[str, int]:
    """Strip inline <think>...</think> blocks emitted by local reasoning models."""
    if not text:
        return "", 0
    cleaned = _THINK_BLOCK_RE.sub("", text).strip()
    stripped_chars = max(len(text.strip()) - len(cleaned), 0)
    return cleaned, stripped_chars


def parse_model_ref(spec: str) -> tuple[str, str]:
    """Parse 'provider/model' or unprefixed OpenRouter model ID into (provider_name, model_id)."""
    s = (spec or "").strip()
    if not s:
        return "openrouter", ""
    known_prefixes = ("openrouter/", "ollama/", "lmstudio/", "localai/")
    for pref in known_prefixes:
        if s.startswith(pref):
            return pref[:-1], s[len(pref):]
    # Check custom provider prefix like "vllm/..." only if first segment is not a known HF org
    return "openrouter", s


def get_openrouter_api_key() -> str:
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not key or key.startswith("REPLACE_WITH_") or key == "CHANGE_ME":
        raise ProviderNotConfiguredError("OPENROUTER_API_KEY is not set in server/.env")
    return key


def is_openrouter_configured() -> bool:
    try:
        get_openrouter_api_key()
        return True
    except ProviderNotConfiguredError:
        return False


def resolve_providers(raw_providers: dict[str, Any] | None) -> dict[str, dict[str, Any]]:
    """Build normalized provider map, auto-enabling local providers when env URLs are set."""
    defaults: dict[str, dict[str, Any]] = {
        "openrouter": {
            "type": "openrouter",
            "base_url": OPENROUTER_BASE_URL,
            "enabled": True,
        },
        "ollama": {
            "type": "ollama",
            "base_url": os.getenv("OLLAMA_BASE_URL", "http://host.docker.internal:11434/v1"),
            "enabled": bool(os.getenv("OLLAMA_BASE_URL", "").strip()),
            "num_ctx": int(os.getenv("OLLAMA_NUM_CTX", "32768")),
        },
        "lmstudio": {
            "type": "openai_compatible",
            "base_url": os.getenv("LMSTUDIO_BASE_URL", "http://host.docker.internal:1234/v1"),
            "enabled": bool(os.getenv("LMSTUDIO_BASE_URL", "").strip()),
        },
        "localai": {
            "type": "openai_compatible",
            "base_url": os.getenv("LOCAL_AI_BASE_URL", "http://host.docker.internal:8080/v1"),
            "enabled": bool(os.getenv("LOCAL_AI_BASE_URL", "").strip()),
        },
    }

    expanded = expand_env_vars(raw_providers or {})
    merged: dict[str, dict[str, Any]] = {}
    for name, dcfg in defaults.items():
        cfg = dict(dcfg)
        if name in expanded and isinstance(expanded[name], dict):
            cfg.update(expanded[name])
        # Auto-enable if user explicitly set env var
        if name == "ollama" and os.getenv("OLLAMA_BASE_URL", "").strip():
            cfg["enabled"] = True
            cfg["base_url"] = os.getenv("OLLAMA_BASE_URL", "").strip()
        if name == "lmstudio" and os.getenv("LMSTUDIO_BASE_URL", "").strip():
            cfg["enabled"] = True
            cfg["base_url"] = os.getenv("LMSTUDIO_BASE_URL", "").strip()
        if name == "localai" and os.getenv("LOCAL_AI_BASE_URL", "").strip():
            cfg["enabled"] = True
            cfg["base_url"] = os.getenv("LOCAL_AI_BASE_URL", "").strip()
        merged[name] = cfg

    # Include any custom user-defined providers
    for name, ucfg in expanded.items():
        if name not in merged and isinstance(ucfg, dict):
            merged[name] = dict(ucfg)
    return merged


def _build_headers(provider_name: str, pcfg: dict[str, Any]) -> dict[str, str]:
    ptype = pcfg.get("type", "openai_compatible")
    headers = {"Content-Type": "application/json"}
    if ptype == "openrouter" or provider_name == "openrouter":
        api_key = get_openrouter_api_key()
        headers["Authorization"] = f"Bearer {api_key}"
        headers["HTTP-Referer"] = os.getenv("OPENROUTER_SITE_URL", "https://github.com/RobieElliz/AnvilMCP")
        headers["X-Title"] = os.getenv("OPENROUTER_APP_NAME", "AnvilMCP")
    else:
        api_key_env = pcfg.get("api_key_env")
        token = os.getenv(api_key_env, "").strip() if api_key_env else (pcfg.get("api_key") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
    return headers


async def _single_completion(
    provider_name: str,
    pcfg: dict[str, Any],
    *,
    model_id: str,
    messages: list[dict[str, Any]],
    temperature: float,
    max_tokens: int,
    reasoning: dict[str, Any] | None,
    tools: list[dict[str, Any]] | None,
    tool_choice: Any,
    timeout_seconds: float,
) -> CompletionResult:
    ptype = pcfg.get("type", "openai_compatible")
    base_url = str(pcfg.get("base_url") or OPENROUTER_BASE_URL).rstrip("/")
    headers = _build_headers(provider_name, pcfg)

    payload: dict[str, Any] = {
        "model": model_id,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
    }
    if tools:
        payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
    if ptype == "openrouter":
        payload["usage"] = {"include": True}
        if reasoning:
            payload["reasoning"] = reasoning
    elif ptype == "ollama":
        num_ctx = int(pcfg.get("num_ctx") or 32768)
        payload["options"] = {"num_ctx": num_ctx}

    connect_timeout = 3.0 if ptype != "openrouter" else 10.0
    timeout = httpx.Timeout(timeout_seconds, connect=connect_timeout)

    async with httpx.AsyncClient(timeout=timeout) as client:
        resp = await client.post(
            f"{base_url}/chat/completions",
            headers=headers,
            json=payload,
        )
        # Fallback if an older local OpenAI-compatible server rejects Ollama's options field
        if resp.status_code == 400 and "options" in payload:
            payload.pop("options", None)
            resp = await client.post(
                f"{base_url}/chat/completions",
                headers=headers,
                json=payload,
            )

    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")

    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("empty choices")

    choice = choices[0]
    msg_obj = choice.get("message") or {}
    raw_content = msg_obj.get("content") or ""
    cleaned_content, _ = strip_think_tags(raw_content)
    tool_calls = msg_obj.get("tool_calls") or []
    finish_reason = str(choice.get("finish_reason") or "stop")
    usage = data.get("usage") or {}
    cost = usage.get("cost")
    if cost is None:
        cost = usage.get("total_cost", 0.0)
    details = usage.get("completion_tokens_details") or {}
    reasoning_tokens = int(details.get("reasoning_tokens") or 0)

    return CompletionResult(
        content=cleaned_content,
        model=data.get("model") or model_id,
        provider=provider_name,
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        total_tokens=int(usage.get("total_tokens") or 0),
        cost_usd=float(cost or 0.0) if ptype == "openrouter" else 0.0,
        finish_reason=finish_reason,
        reasoning_tokens=reasoning_tokens,
        tool_calls=tool_calls,
    )


async def chat_completion(
    *,
    messages: list[dict[str, Any]],
    primary_model: str,
    fallback_models: list[str] | None = None,
    providers_cfg: dict[str, dict[str, Any]] | None = None,
    local_only: bool = False,
    temperature: float = 0.15,
    max_tokens: int = 8192,
    reasoning: dict[str, Any] | None = None,
    tools: list[dict[str, Any]] | None = None,
    tool_choice: Any = None,
    timeout_seconds: float = 120.0,
) -> CompletionResult:
    """Route chat completion across OpenRouter and local AI providers with local_only privacy enforcement."""
    providers = providers_cfg or resolve_providers(None)
    models_to_try = [primary_model] + [m for m in (fallback_models or []) if m != primary_model]
    errors: list[str] = []

    for spec in models_to_try:
        provider_name, model_id = parse_model_ref(spec)
        pcfg = providers.get(provider_name)
        if not pcfg:
            errors.append(f"{spec} -> unknown provider '{provider_name}'")
            continue
        ptype = pcfg.get("type", "openai_compatible")
        if local_only and ptype == "openrouter":
            errors.append(f"{spec} -> blocked by local_only=true privacy lock")
            continue
        if not pcfg.get("enabled", True):
            errors.append(f"{spec} -> provider '{provider_name}' is disabled")
            continue

        try:
            res = await _single_completion(
                provider_name,
                pcfg,
                model_id=model_id,
                messages=messages,
                temperature=temperature,
                max_tokens=max_tokens,
                reasoning=reasoning if ptype == "openrouter" else None,
                tools=tools,
                tool_choice=tool_choice,
                timeout_seconds=timeout_seconds,
            )
            # If the model returned tool_calls, that's a valid step even with empty text content
            if res.tool_calls:
                return res

            # Empty-output / reasoning-starvation auto-recovery
            reasoning_starved = (
                res.finish_reason == "length"
                and res.reasoning_tokens > 0
                and res.completion_tokens > 0
                and res.reasoning_tokens >= (res.completion_tokens * 0.5)
            )
            if (
                not res.content.strip()
                or (res.finish_reason == "length" and len(res.content.strip()) < 80)
                or reasoning_starved
            ):
                if ptype == "openrouter" and (reasoning or {}).get("effort") != "none":
                    retry_res = await _single_completion(
                        provider_name,
                        pcfg,
                        model_id=model_id,
                        messages=messages,
                        temperature=temperature,
                        max_tokens=max_tokens,
                        reasoning={"effort": "none", "exclude": True},
                        tools=tools,
                        tool_choice=tool_choice,
                        timeout_seconds=timeout_seconds,
                    )
                    if retry_res.tool_calls or (
                        retry_res.content.strip()
                        and not (
                            retry_res.finish_reason == "length"
                            and len(retry_res.content.strip()) < 80
                        )
                    ):
                        return retry_res
                errors.append(
                    f"{spec} -> empty/starved content (finish_reason={res.finish_reason}, reasoning_tokens={res.reasoning_tokens})"
                )
                continue
            return res
        except Exception as exc:
            errors.append(f"{spec} -> {type(exc).__name__}: {exc}")

    if local_only and not errors:
        raise ProviderCallError("local_only=true tier has no enabled local models.")
    raise ProviderCallError("All provider models failed: " + " | ".join(errors))


async def check_providers_health(providers_cfg: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """Probe configured providers concurrently for live online/offline status and loaded models."""
    async def _probe(name: str, pcfg: dict[str, Any]) -> tuple[str, dict[str, Any]]:
        ptype = pcfg.get("type", "openai_compatible")
        enabled = bool(pcfg.get("enabled", False))
        base_url = str(pcfg.get("base_url") or "").rstrip("/")

        if ptype == "openrouter":
            configured = is_openrouter_configured()
            return name, {
                "type": ptype,
                "enabled": enabled,
                "status": "configured" if configured else "unconfigured",
                "base_url": base_url,
            }

        if not enabled:
            return name, {
                "type": ptype,
                "enabled": False,
                "status": "disabled",
                "base_url": base_url,
            }

        try:
            async with httpx.AsyncClient(timeout=2.0) as client:
                r = await client.get(f"{base_url}/models", headers=_build_headers(name, pcfg))
            if r.status_code < 400:
                data = r.json().get("data") or []
                sample = [m.get("id") for m in data[:5] if isinstance(m, dict) and m.get("id")]
                return name, {
                    "type": ptype,
                    "enabled": True,
                    "status": "online",
                    "base_url": base_url,
                    "models_count": len(data),
                    "models_sample": sample,
                }
            return name, {
                "type": ptype,
                "enabled": True,
                "status": f"http_{r.status_code}",
                "base_url": base_url,
            }
        except Exception as exc:
            return name, {
                "type": ptype,
                "enabled": True,
                "status": "offline",
                "base_url": base_url,
                "error": type(exc).__name__,
            }

    results = await asyncio.gather(*(_probe(n, c) for n, c in providers_cfg.items()))
    return dict(results)


async def fetch_openrouter_account_spend() -> dict[str, Any]:
    """Query live OpenRouter key usage and prepaid credits balance."""
    try:
        api_key = get_openrouter_api_key()
    except ProviderNotConfiguredError as exc:
        return {"configured": False, "error": str(exc)}

    headers = {"Authorization": f"Bearer {api_key}"}

    async def _get(client: httpx.AsyncClient, path: str) -> dict[str, Any]:
        try:
            r = await client.get(f"{OPENROUTER_BASE_URL}{path}", headers=headers)
            if r.status_code >= 400:
                return {"_error": f"HTTP {r.status_code}: {r.text[:200]}"}
            return r.json().get("data") or r.json()
        except Exception as exc:
            return {"_error": f"{type(exc).__name__}: {exc}"}

    async with httpx.AsyncClient(timeout=15.0) as client:
        key_info, credits_info = await asyncio.gather(
            _get(client, "/key"),
            _get(client, "/credits"),
        )

    total_credits = credits_info.get("total_credits")
    total_usage = credits_info.get("total_usage")
    remaining = None
    if isinstance(total_credits, (int, float)) and isinstance(total_usage, (int, float)):
        remaining = round(float(total_credits) - float(total_usage), 6)

    return {
        "configured": True,
        "credits": {
            "total_credits_usd": total_credits,
            "total_usage_usd": total_usage,
            "remaining_usd": remaining,
            "raw_error": credits_info.get("_error"),
        },
        "key": {
            "label": key_info.get("label"),
            "limit_usd": key_info.get("limit"),
            "limit_remaining_usd": key_info.get("limit_remaining"),
            "usage_usd": key_info.get("usage"),
            "usage_daily_usd": key_info.get("usage_daily"),
            "usage_weekly_usd": key_info.get("usage_weekly"),
            "usage_monthly_usd": key_info.get("usage_monthly"),
            "is_free_tier": key_info.get("is_free_tier"),
            "raw_error": key_info.get("_error"),
        },
    }
