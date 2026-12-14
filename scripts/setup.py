#!/usr/bin/env python3
"""Interactive and non-interactive setup wizard for AnvilMCP.

Cross-platform (Windows/macOS/Linux), Python 3.10+, stdlib-only.
"""

from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_ENV_PATH = REPO_ROOT / "server" / ".env"

MODES = {
    "1": "OpenRouter (Cloud prepaid, <$0.01/run)",
    "2": "Ollama (Local GPU, $0.00/call)",
    "3": "LM Studio (Local GPU, $0.00/call)",
    "4": "Hybrid (Local GPU first + OpenRouter fallback)",
}

MODE_ALIASES = {
    "1": "1",
    "openrouter": "1",
    "2": "2",
    "ollama": "2",
    "3": "3",
    "lmstudio": "3",
    "lm-studio": "3",
    "4": "4",
    "hybrid": "4",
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
            choice = input("Mode [1-4]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            _abort()
        if choice in MODE_ALIASES:
            return MODE_ALIASES[choice]
        print("  Please enter 1, 2, 3, or 4.")


def build_env_interactive(mode: str) -> dict[str, str]:
    env: dict[str, str] = {
        "PORT": "8787",
        "MAX_INPUT_BYTES": "400000",
        "DEFAULT_MAX_RETURN_CHARS": "3000",
        "LOCAL_DAILY_CAP_USD": "0",
        "ANVIL_API_TOKEN": secrets.token_hex(32),
    }
    if mode in ("1", "4"):
        default_key = os.environ.get("OPENROUTER_API_KEY") or "REPLACE_WITH_YOUR_OPENROUTER_KEY"
        env["OPENROUTER_API_KEY"] = prompt("OPENROUTER_API_KEY", default_key)
    if mode in ("2", "4"):
        env["OLLAMA_BASE_URL"] = prompt("Ollama base URL", DEFAULT_LOCAL_URLS[mode])
    if mode == "3":
        env["LMSTUDIO_BASE_URL"] = prompt("LM Studio base URL", DEFAULT_LOCAL_URLS[mode])
    return env


def build_env_non_interactive(args: argparse.Namespace, mode: str) -> dict[str, str]:
    env: dict[str, str] = {
        "PORT": "8787",
        "MAX_INPUT_BYTES": "400000",
        "DEFAULT_MAX_RETURN_CHARS": "3000",
        "LOCAL_DAILY_CAP_USD": "0",
        "ANVIL_API_TOKEN": secrets.token_hex(32),
    }
    if mode in ("1", "4"):
        key = (args.openrouter_key or os.environ.get("OPENROUTER_API_KEY") or "").strip()
        env["OPENROUTER_API_KEY"] = key or "REPLACE_WITH_YOUR_OPENROUTER_KEY"
    if mode in ("2", "4"):
        env["OLLAMA_BASE_URL"] = (args.ollama_url or DEFAULT_LOCAL_URLS[mode]).strip()
    if mode == "3":
        env["LMSTUDIO_BASE_URL"] = (args.lmstudio_url or DEFAULT_LOCAL_URLS[mode]).strip()
    return env


def write_env(env_path: Path, env: dict[str, str]) -> None:
    env_path.parent.mkdir(parents=True, exist_ok=True)
    content = "\n".join(f"{key}={value}" for key, value in env.items()) + "\n"
    env_path.write_text(content, encoding="utf-8")


def build_mcp_snippet(token: str, worker_urls: str) -> dict[str, object]:
    return {
        "mcpServers": {
            "anvil-mcp": {
                "command": "anvil-mcp",
                "args": [],
                "env": {
                    "ANVIL_WORKER_URLS": worker_urls,
                    "ANVIL_API_TOKEN": token,
                },
            }
        }
    }


def print_next_steps(env_path: Path, env: dict[str, str], worker_urls: str) -> None:
    token = env["ANVIL_API_TOKEN"]
    primary_url = worker_urls.split(",")[0].strip()

    print("\n" + "=" * 60)
    print("Setup complete!")
    print("=" * 60)
    print(f"\nWrote {env_path}")
    print("\nNext steps:")
    print("  1) Start the server:")
    print("       cd server && docker compose up -d --build")
    print("  2) Open the Web UI:")
    print(f"       {primary_url}/")

    snippet = build_mcp_snippet(token, worker_urls)
    print("\nAdd this to your MCP client config (Antigravity, Claude Code, Cursor):")
    print(json.dumps(snippet, indent=2))


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="AnvilMCP Setup Wizard")
    parser.add_argument("--non-interactive", action="store_true", help="Run without stdin prompts.")
    parser.add_argument(
        "--mode",
        default="openrouter",
        help="Mode: openrouter|1, ollama|2, lmstudio|3, hybrid|4 (used with --non-interactive).",
    )
    parser.add_argument("--openrouter-key", default="", help="OpenRouter API key (optional).")
    parser.add_argument("--ollama-url", default="", help="Ollama OpenAI-compatible base URL.")
    parser.add_argument("--lmstudio-url", default="", help="LM Studio OpenAI-compatible base URL.")
    parser.add_argument("--worker-urls", default="http://127.0.0.1:8787", help="Comma-separated worker URLs.")
    parser.add_argument("--env-path", default="", help="Override output .env path.")
    parser.add_argument("--force", action="store_true", help="Overwrite existing .env without prompting.")
    parser.add_argument("--json", action="store_true", dest="json_out", help="Output setup summary as JSON.")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = parse_args(argv)
    env_path = Path(args.env_path).expanduser().resolve() if args.env_path else DEFAULT_ENV_PATH

    if args.non_interactive:
        raw_mode = args.mode.strip().lower()
        if raw_mode not in MODE_ALIASES:
            raise SystemExit(f"Invalid --mode '{args.mode}'. Choose: openrouter, ollama, lmstudio, hybrid.")
        mode = MODE_ALIASES[raw_mode]
        if env_path.exists() and not args.force:
            raise SystemExit(f"{env_path} already exists. Pass --force to overwrite.")
        env = build_env_non_interactive(args, mode)
        write_env(env_path, env)
        snippet = build_mcp_snippet(env["ANVIL_API_TOKEN"], args.worker_urls)
        if args.json_out:
            print(
                json.dumps(
                    {
                        "ok": True,
                        "env_path": str(env_path),
                        "mode": MODES[mode],
                        "worker_urls": args.worker_urls,
                        "openrouter_placeholder": env.get("OPENROUTER_API_KEY", "").startswith("REPLACE_WITH_"),
                        "mcp_config_snippet": snippet,
                    },
                    indent=2,
                )
            )
        else:
            print_next_steps(env_path, env, args.worker_urls)
        return

    print("=" * 60)
    print("AnvilMCP Setup Wizard")
    print("=" * 60)
    print(f"Repo root: {REPO_ROOT}")
    print(f"Env file:  {env_path}")

    if env_path.exists() and not args.force:
        if not confirm(f"{env_path} already exists. Overwrite?", default=False):
            print("Aborted. Existing .env left untouched.")
            return

    mode = choose_mode()
    print(f"\nSelected mode: {MODES[mode]}")
    env = build_env_interactive(mode)
    write_env(env_path, env)
    print_next_steps(env_path, env, args.worker_urls)


if __name__ == "__main__":
    main()
