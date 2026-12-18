# Changelog

All notable changes to **AnvilMCP** will be documented in this file.

## [Unreleased]
### Added & Changed
- **MCP Tool Safety Annotations (`client/anvil_mcp/server.py`):** All 17 MCP tools now declare explicit boolean `ToolAnnotations` (`readOnlyHint`, `destructiveHint`, `idempotentHint`, `openWorldHint`) matching each handler's behavior, and the minimum `mcp` SDK version is raised to `>=1.9.4` (which supports annotations).
- **Tool Annotation Test Coverage (`tests/test_core.py`):** Added a regression test that references every MCP tool by name and verifies all four annotations are present as booleans with the expected values.
- **Live M8ven Badge (`README.md`):** Switched to the canonical live badge URL after connecting the repository through the M8ven GitHub App.

## [0.7.1] - 2026-12-16
### Added & Fixed
- **Opt-In `trust_level="dev"` Mode (`worker_forge_start`, `agent_tools.py`):**
  - Enables `fs_direct_write` (direct writes inside `project_root` with secret denylist enforced) + `shell_profile="dev"` (pre-allowlisted dev/test commands, `120s` timeout, validated `&&` chaining, destructive-command guard) + `enable_web=True` so Forge can edit → run tests → self-heal cross-module bugs in one pass.
- **Eliminated Compaction Amnesia (`forge_runner.py`):**
  - Raised default `max_context_chars` from `180,000` → **`500,000`** (~125k tokens) and injected a pinned `[FILES MANIFEST]` (with `rel_path`, `job_id`/`mode`, `lint_status`, and AST-extracted `exports`) into `compact_messages`.
  - Added `fs_read_staged` so Forge can inspect its own staged artifacts in `safe` mode.
- **Same-File Rewrite Guard (`StallDetector`):** Pauses in `needs_guidance` if the same `rel_path` is written `>= 3` times without steering, and fixed `shell_run` progress tracking.
- **Blocking Wait & Local Apply Fix (`worker_forge_wait`, `worker_apply_staged`):**
  - Added `worker_forge_wait(run_id, timeout_seconds=180)` to cut primary-agent polling turns from 15–20 down to 1–3.
  - Fixed `worker_apply_staged` gracefully handling `HTTP 404` for local-only Forge/agent `fs_stage_write` jobs (`status: "applied_local"`).

## [0.7.0] - 2026-12-15
### Added
- **Anvil Forge (`worker_forge_start`, `worker_forge_status`, `worker_forge_steer`, `worker_forge_stop`):**
  - **Unlocked-Step Autonomous Background Runner (`client/anvil_mcp/forge_runner.py`):** Runs long-horizon tasks in a background `asyncio.Task` with zero artificial step limits, `180 KB` automatic context compaction, and diff-first staging.
  - **Stall Watchdog & Soft Budget Checkpoint (`StallDetector`, `soft_budget_usd=0.25`):** Detects repeated tool loops, consecutive tool failures, empty responses, and no-progress streaks—pausing cleanly in `needs_guidance` until steered via `worker_forge_steer` or stopped via `worker_forge_stop`.
  - **Server `forge` Tier & Run Heartbeats (`forge_runs` table, `POST /api/v1/runs/{run_id}`, `GET /api/v1/runs`):** Tracks live and historical Forge runs in SQLite and adds the `forge` tier to `models.example.yaml` and `CONFIG_PRESETS`.
  - **Proactive Forge Delegation (`SKILL.md`, `anvil-delegation.md`):** Primary agents can now proactively suggest **Anvil Forge** for large multi-file features, deep refactors, or long autonomous research/build jobs under the Ask-First Approval Gate.

## [0.6.1] - 2026-12-14
### Fixed & Polished
- **Safer Default Compose Mount (`server/docker-compose.yml`):** Commented out `${HOME}/.ssh:/root/.ssh:ro` by default so public users don't bind-mount live SSH keys unless using remote SSH targets.
- **Documentation & Version Sync (`ARCHITECTURE.md`, `AGENTS.md`, `SKILL.md`, `pyproject.toml`, `main.py`):** Synced API surface, approval-gate tool list, genericized workstation drive note, and bumped package/app version to `0.6.1`.

## [0.6.0] - 2026-12-14
### Added
- **Gated Agentic Toolkit (`worker_run_agent`, `worker_list_capabilities`, `POST /api/v1/agent_step`):**
  - **Downstream MCP Orchestration (`client/anvil_mcp/downstream.py`):** Connects on-demand to explicitly allowlisted Stdio or Streamable-HTTP MCP servers from `mcp_config.json` with optional `allowed_tools` filtering and hard self-recursion blocking.
  - **Installed Skill Injection (`client/anvil_mcp/agent_tools.py`):** Loads requested `SKILL.md` files into the worker system prompt at zero frontier context cost.
  - **SSRF-Safe Web Research (`web_search`, `web_fetch`):** Zero-API-key DuckDuckGo search + HTML-to-text fetch blocking `localhost`, RFC1918, Tailscale CGNAT (`100.64.0.0/10`), and metadata IPs.
  - **Sandboxed FS, Diff-First Staging & Allowlisted Shell:** `fs_list`, `fs_search`, `fs_read`, `fs_stage_write`, and `shell_run` (`shell=False`, explicit `allowed_commands` prefixes, metacharacter guard, `30s` timeout), returning a full audit `trace` and `staged_jobs` to the primary agent.

## [0.5.0] - 2026-12-14
### Added
- **1-Prompt AI Installer (`INSTALL_FOR_AI.md`, `scripts/setup.py`):** Added an AI-agent installation playbook with a 5-question setup questionnaire and `--non-interactive` / `--json` CLI flags on `scripts/setup.py`.
- **Live Config Management (`GET/PUT/DELETE /api/v1/config*`, `worker_configure`):** Pydantic-validated API and MCP tool allowing users and their AIs to inspect, add, edit, or delete model tiers, toggle local/cloud providers, or apply starter presets (`budget_openrouter`, `local_ollama`, `hybrid`) with automatic `models.yaml.bak` backups and hot-reload.
- **Visual Config Editor & Presets in Web UI (`server/app/static/index.html`):** Added **+ Add Tier**, **Edit** tier/provider modals, and **3 One-Click Preset** buttons directly in the dashboard.
- **Zero-Conflict Config Bootstrap (`server/config/models.example.yaml`):** Auto-copies `models.example.yaml` → `models.yaml` on first boot and gitignores `models.yaml` so user customizations never conflict with `git pull`.

## [0.4.1] - 2026-12-14
### Fixed & Improved
- **Generous Tier `max_tokens` Headroom (`models.yaml`):** Raised `scout` (`12288`), `coder` (`32768`, keeping `reasoning.effort: "medium"`), and `writer` (`24576`) so reasoning models have plenty of room for large single-file outputs.
- **Reasoning-Starvation Auto-Recovery (`providers.py`):** Automatically retries with `reasoning.effort: "none"` if `finish_reason == "length"` and reasoning tokens consumed >=50% of completion tokens.
- **Draft & Revise Telemetry (`main.py`):** Exposes `provider`, `finish_reason`, `completion_tokens`, `reasoning_tokens`, and truncation `warning` on `/api/v1/draft` and `/api/v1/revise`.
- **Resilient Fence Extraction (`staging.py`):** Strips leading chatter before fenced code blocks (including unclosed fences).

## [0.4.0] - 2026-12-14
### Added
- **Local AI Multi-Provider Support (`server/app/providers.py`, `models.yaml`):**
  - Supports **Ollama** (with explicit `num_ctx` and `options` fallback), **LM Studio**, **`llama.cpp`**, **vLLM**, and **LocalAI** alongside OpenRouter (`provider/model` routing; zero API key required for local-only use).
  - Auto-enables local providers when `OLLAMA_BASE_URL`, `LMSTUDIO_BASE_URL`, or `LOCAL_AI_BASE_URL` is set in `.env`.
  - Added `local-scout` (local GPU first with `3s` timeout → OpenRouter fallback) and `private` (`local_only: true` hard privacy lock) tiers.
  - Automatic `<think>...</think>` tag stripping for local reasoning models and per-tier `max_input_bytes` caps.
- **Embedded Dark-Mode Web Dashboard (`GET /`, `server/app/static/index.html`):** Zero-build UI showing OpenRouter balance, per-project/per-provider spend, live provider health pills, Staged Diffs Inspector (`GET /api/v1/jobs`), and Copy MCP Config tabs (plus `?demo=1` preview mode).
- **Interactive Setup Wizard (`scripts/setup.py`):** Cross-platform stdlib-only wizard for OpenRouter, Ollama, LM Studio, or Hybrid mode.
- **Provider Spend Telemetry (`db.py`):** Added `provider` column and `by_provider` breakdown to `GET /api/v1/spend`.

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
