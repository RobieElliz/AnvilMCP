from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass
from typing import Any

import httpx

OPENROUTER_BASE_URL = "https://openrouter.ai/api/v1"


class OpenRouterNotConfiguredError(RuntimeError):
    """Raised when OPENROUTER_API_KEY is missing or still a placeholder."""


class OpenRouterCallError(RuntimeError):
    """Raised when all primary + fallback OpenRouter model calls fail."""


@dataclass
class CompletionResult:
    content: str
    model: str
    prompt_tokens: int
    completion_tokens: int
    total_tokens: int
    cost_usd: float
    finish_reason: str = "stop"
    reasoning_tokens: int = 0


def get_api_key() -> str:
    key = os.getenv("OPENROUTER_API_KEY", "").strip()
    if not key or key.startswith("REPLACE_WITH_") or key == "CHANGE_ME":
        raise OpenRouterNotConfiguredError(
            "OPENROUTER_API_KEY is not set in server/.env"
        )
    return key


def is_openrouter_configured() -> bool:
    try:
        get_api_key()
        return True
    except OpenRouterNotConfiguredError:
        return False


def _headers(api_key: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
        "HTTP-Referer": os.getenv("OPENROUTER_SITE_URL", "https://github.com/RobieElliz/AnvilMCP"),
        "X-Title": os.getenv("OPENROUTER_APP_NAME", "AnvilMCP"),
    }


async def _single_completion(
    client: httpx.AsyncClient,
    api_key: str,
    *,
    model_id: str,
    messages: list[dict[str, str]],
    temperature: float,
    max_tokens: int,
    reasoning: dict[str, Any] | None,
) -> CompletionResult:
    payload: dict[str, Any] = {
        "model": model_id,
        "messages": messages,
        "temperature": temperature,
        "max_tokens": max_tokens,
        "usage": {"include": True},
    }
    if reasoning:
        payload["reasoning"] = reasoning

    resp = await client.post(
        f"{OPENROUTER_BASE_URL}/chat/completions",
        headers=_headers(api_key),
        json=payload,
    )
    if resp.status_code >= 400:
        raise RuntimeError(f"HTTP {resp.status_code}: {resp.text[:300]}")

    data = resp.json()
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("empty choices")

    choice = choices[0]
    content = ((choice.get("message") or {}).get("content")) or ""
    finish_reason = str(choice.get("finish_reason") or "stop")
    usage = data.get("usage") or {}
    cost = usage.get("cost")
    if cost is None:
        cost = usage.get("total_cost", 0.0)
    details = usage.get("completion_tokens_details") or {}
    reasoning_tokens = int(details.get("reasoning_tokens") or 0)

    return CompletionResult(
        content=content,
        model=data.get("model") or model_id,
        prompt_tokens=int(usage.get("prompt_tokens") or 0),
        completion_tokens=int(usage.get("completion_tokens") or 0),
        total_tokens=int(usage.get("total_tokens") or 0),
        cost_usd=float(cost or 0.0),
        finish_reason=finish_reason,
        reasoning_tokens=reasoning_tokens,
    )


async def chat_completion(
    *,
    messages: list[dict[str, str]],
    primary_model: str,
    fallback_models: list[str] | None = None,
    temperature: float = 0.15,
    max_tokens: int = 8192,
    reasoning: dict[str, Any] | None = None,
    timeout_seconds: float = 120.0,
) -> CompletionResult:
    """Call OpenRouter chat completions with reasoning control, empty-output recovery, and fallback routing."""
    api_key = get_api_key()
    models_to_try = [primary_model] + [m for m in (fallback_models or []) if m != primary_model]
    errors: list[str] = []

    async with httpx.AsyncClient(timeout=timeout_seconds) as client:
        for model_id in models_to_try:
            try:
                res = await _single_completion(
                    client,
                    api_key,
                    model_id=model_id,
                    messages=messages,
                    temperature=temperature,
                    max_tokens=max_tokens,
                    reasoning=reasoning,
                )
                # Empty-output / reasoning-starvation auto-recovery
                if not res.content.strip() or (
                    res.finish_reason == "length" and len(res.content.strip()) < 80
                ):
                    current_effort = (reasoning or {}).get("effort")
                    if current_effort != "none":
                        retry_res = await _single_completion(
                            client,
                            api_key,
                            model_id=model_id,
                            messages=messages,
                            temperature=temperature,
                            max_tokens=max_tokens,
                            reasoning={"effort": "none", "exclude": True},
                        )
                        if retry_res.content.strip() and not (
                            retry_res.finish_reason == "length" and len(retry_res.content.strip()) < 80
                        ):
                            return retry_res
                    errors.append(
                        f"{model_id} -> empty/starved content (finish_reason={res.finish_reason}, reasoning_tokens={res.reasoning_tokens})"
                    )
                    continue
                return res
            except Exception as exc:
                errors.append(f"{model_id} -> {type(exc).__name__}: {exc}")

    raise OpenRouterCallError("All OpenRouter models failed: " + " | ".join(errors))


async def fetch_openrouter_account_spend() -> dict[str, Any]:
    """Query live OpenRouter key usage and prepaid credits balance."""
    try:
        api_key = get_api_key()
    except OpenRouterNotConfiguredError as exc:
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
