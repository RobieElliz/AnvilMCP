"""Backward-compatible OpenRouter facade wrapping server.app.providers."""

from __future__ import annotations

from .providers import (
    OPENROUTER_BASE_URL,
    CompletionResult,
    ProviderCallError as OpenRouterCallError,
    ProviderNotConfiguredError as OpenRouterNotConfiguredError,
    chat_completion,
    fetch_openrouter_account_spend,
    get_openrouter_api_key as get_api_key,
    is_openrouter_configured,
)

__all__ = [
    "OPENROUTER_BASE_URL",
    "CompletionResult",
    "OpenRouterCallError",
    "OpenRouterNotConfiguredError",
    "chat_completion",
    "fetch_openrouter_account_spend",
    "get_api_key",
    "is_openrouter_configured",
]
