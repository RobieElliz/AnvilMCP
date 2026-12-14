# Changelog

All notable changes to **AnvilMCP** will be documented in this file.

## [0.3.1] - 2026-12-14
### Added & Improved
- **Project Logo (`assets/anvil-mcp-logo.svg`):** Added custom AnvilMCP emblem to `README.md`.
- **Real-World Cost Benchmark (`README.md`):** Documented measured `< 1¢` (`$0.00977`) repo audit + 3-file parallel refactor numbers.
- **0-Context Skill Triggering (`skills/anvil-delegate/SKILL.md`):** Updated frontmatter `description:` to trigger proactively on >3-file reads, repo audits, multi-project comparisons, >40-line code/test drafts, and doc updates, plus added deterministic/CAD format guidance to the Triage Matrix.

## [0.3.0] - 2026-12-14
### Fixed & Improved
- **Reasoning Control & Token Budgets (`models.yaml`, `openrouter.py`):** Added per-tier OpenRouter `reasoning` effort caps (`scout`: `low`, `coder`: `medium`, `writer`: `low`, all `exclude: true`) and raised `max_tokens` (`scout: 8192`, `coder: 16384`, `writer: 12288`) so thinking models cannot starve visible output.
- **Empty-Response Auto-Recovery (`openrouter.py`):** If a model returns empty or severely truncated content, AnvilMCP automatically retries with `reasoning.effort: "none"` or falls back to the tier's fallback model (`deepseek/deepseek-v4.1-flash`).
- **Zero Cache Poisoning (`db.py`, `main.py`):** Refuses to cache empty/starved responses, auto-purges any empty `scan_cache` rows on startup, and adds `POST /api/v1/cache/clear`.
- **Reasoning Telemetry (`db.py`, `main.py`):** Tracks `reasoning_tokens` and `finish_reason` in `spend_ledger` and exposes them in `/api/v1/scan`, `/api/v1/ask`, and `/api/v1/spend`.
- **Smart File Budgeting (`client/`, `security.py`):** Added `exclude_globs`, default lockfile/minified ignores (`package-lock.json`, `uv.lock`, `*.min.js`, etc.), per-file head/tail truncation (`max_file_bytes=65536`), and `files_manifest` in scan responses.

## [0.2.0] - 2026-12-14
### Added
- **Partner Skill Kit (`skills/anvil-delegate/`):**
  - Expanded `SKILL.md` with a **Delegation Triage Matrix**, **1-Shot Worker Brief Rules**, **2-Round Checker & Escalation Loop**, and **Cache & Spend Discipline** alongside the **Ask-First Approval Gate**.
  - Added `references/prompt-templates.md` with ready-to-use specs for `worker_scan`, `worker_compare_projects`, `worker_draft`, `worker_batch_draft`, and `worker_revise`.
  - Added `references/checker-checklist.md` for structured diff auditing before `worker_apply_staged`.
- **Cross-Agent Skill Install Docs (`README.md`):** Added copy-paste skill installation instructions for Antigravity (AGY), Claude Code, Cursor, Windsurf, and Codex.

## [0.1.0] - 2026-12-14
### Added
- **Self-Hosted FastAPI Backend (`server/`):** Dockerized OpenRouter subagent server with Bearer token auth, SQLite WAL persistence, and optional Tailscale/LAN SSH remote runner.
- **Model Tier Routing (`server/config/models.yaml`):** Hot-reloadable tiers (`scout`, `coder`, `writer`) with primary + fallback OpenRouter model chains.
- **Project Isolation & Multi/Inter-Project Support:** Partitioned SQLite `scan_cache`, `spend_ledger`, and staging directories by `project_id`, plus `worker_compare_projects` for cross-repo analysis.
- **Diff-First Safe Staging:** `worker_draft`, `worker_batch_draft`, `worker_revise`, and `worker_apply_staged` with unified diffs, SHA-256 base-file drift checks, automatic backups, and local syntax checks (`py_compile`, `json`, `yaml`, `node --check`).
- **Live OpenRouter Spend Reporting (`GET /api/v1/spend` / `worker_spend`):** Combines OpenRouter `/api/v1/credits` and `/api/v1/key` with per-project, per-tier, per-model spend and cache-savings analytics.
- **Portable Python MCP Package (`client/`):** Installable `anvil-mcp` CLI (`pyproject.toml`) with automatic LAN-to-Tailscale failover and secret/binary filtering.
- **Delegation Skill & CI:** Added `skills/anvil-delegate/SKILL.md` (with Ask-First Approval Gate), unit tests (`tests/test_core.py`), and GitHub Actions CI.
