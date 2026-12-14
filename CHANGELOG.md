# Changelog

All notable changes to **AnvilMCP** will be documented in this file.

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
