#!/usr/bin/env python3
"""Interactive setup wizard for AnvilMCP.

Cross-platform (Windows/macOS/Linux), Python 3.10+, stdlib-only.
"""

from __future__ import annotations

import json
import os
import secrets
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = REPO_ROOT / "server" / ".env"

MODES = {
    "1": "OpenRouter (Cloud prepaid, <$0.01/run)",
    "2": "Ollama (Local GPU, $0.00/call)",
    "3": "LM Studio (Local GPU, $0.00/call)",
    "4": "Hybrid (Local GPU first + OpenRouter fallback)",
}

DEFAULT_LOCAL_URLS = {
    "2": "http://host.docker.internal:11434/v1",
    "3": "http://host.docker.internal:1234/v1",
    "4": "http://host.docker.internal:11434/v1",
}


def _abort() -> None:
    print("\nAborted.")
    sys.exit(1)


def prompt(text: str, default: str | None = None) -> str:
    suffix = f" [{default}]" if default else ""
    while True:
        try:
            value = input(f"{text}{suffix}: ").strip()
        except (EOFError, KeyboardInterrupt):
            _abort()
        if value:
            return value
        if default:
            return default
        print("  Please enter a value.")


def confirm(text: str, default: bool = False) -> bool:
    suffix = " [Y/n]" if default else " [y/N]"
    try:
        value = input(f"{text}{suffix}: ").strip().lower()
    except (EOFError, KeyboardInterrupt):
        _abort()
    if not value:
        return default
    return value in ("y", "yes")


def choose_mode() -> str:
    print("\nSelect a mode:")
    for key, label in MODES.items():
        print(f"  {key}) {label}")
    while True:
        try:
            choice = input("Mode [1-4]: ").strip()
        except (EOFError, KeyboardInterrupt):
            _abort()
        if choice in MODES:
            return choice
        print("  Please enter 1, 2, 3, or 4.")


def build_env(mode: str) -> dict[str, str]:
    env: dict[str, str] = {
        "PORT": "8787",
        "MAX_INPUT_BYTES": "400000",
        "DEFAULT_MAX_RETURN_CHARS": "3000",
        "LOCAL_DAILY_CAP_USD": "0",
        "ANVIL_API_TOKEN": secrets.token_hex(32),
    }

    if mode in ("1", "4"):
        default_key = os.environ.get("OPENROUTER_API_KEY")
        env["OPENROUTER_API_KEY"] = prompt("OPENROUTER_API_KEY", default_key)

    if mode in ("2", "4"):
        env["OLLAMA_BASE_URL"] = prompt("Local base URL", DEFAULT_LOCAL_URLS[mode])

    if mode == "3":
        env["LMSTUDIO_BASE_URL"] = prompt("Local base URL", DEFAULT_LOCAL_URLS[mode])

    return env


def write_env(env: dict[str, str]) -> None:
    ENV_PATH.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(f"{key}={value}" for key, value in env.items()) + "\n"
    ENV_PATH.write_text(content, encoding="utf-8")


def print_next_steps(env: dict[str, str]) -> None:
    token = env["ANVIL_API_TOKEN"]
    worker_url = "http://127.0.0.1:8787"

    print("\n" + "=" * 60)
    print("Setup complete!")
    print("=" * 60)

    print("\nNext steps:")
    print("  1) Start the server:")
    print("       cd server && docker compose up -d --build")
    print("  2) Open the Web UI:")
    print(f"       {worker_url}/")

    snippet = {
        "mcpServers": {
            "anvil": {
                "command": "anvil-mcp",
                "env": {
                    "ANVIL_API_TOKEN": token,
                    "ANVIL_WORKER_URLS": worker_url,
                },
            }
        }
    }

    print("\nAdd this to your MCP client config (Antigravity, Claude Code, Cursor):")
    print(json.dumps(snippet, indent=2))


def main() -> None:
    print("=" * 60)
    print("AnvilMCP Setup Wizard")
    print("=" * 60)
    print(f"Repo root: {REPO_ROOT}")
    print(f"Env file:  {ENV_PATH}")

    if ENV_PATH.exists():
        if not confirm(f"{ENV_PATH} already exists. Overwrite?", default=False):
            print("Aborted. Existing .env left untouched.")
            return

    mode = choose_mode()
    print(f"\nSelected mode: {MODES[mode]}")
    env = build_env(mode)
    write_env(env)
    print(f"\nWrote {ENV_PATH}")
    print_next_steps(env)


if __name__ == "__main__":
    main()
