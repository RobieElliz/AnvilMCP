# AGENTS.md — Operational Contract for AnvilMCP

This file defines the operating rules for AI agents (primary frontier agents and OpenRouter subagents) interacting with or maintaining **AnvilMCP**.

## 1. Roles: Architect → Worker → Checker
- **Primary Agent (Frontier Model):** Acts as **Architect** (scopes files, writes exact specifications) and **Checker** (inspects compact diffs, lint results, and line-cited briefs).
- **AnvilMCP Worker (OpenRouter):** Acts as **Scout** for bulk file scanning/extraction and **Coder/Writer** for boilerplate, tests, docs, and mechanical refactors.

## 2. Non-Negotiable Invariants
1. **Explicit User Approval Gate:** Primary agents should **never** automatically call OpenRouter/LocalAI execution tools (`worker_scan`, `worker_compare_projects`, `worker_draft`, `worker_batch_draft`, `worker_ask`, `worker_run_agent`, or mutating `worker_configure` actions). When offloading would help, ask the user first (naming the scope, enabled powers, and tier) unless explicitly requested. Read-only `worker_status`, `worker_spend`, `worker_list_capabilities`, and `worker_configure(action="get")` may be called directly.
2. **Diff-First Staging Only:** Workers never overwrite live files directly. Every draft/edit produces a `job_id` in `.worker_staging/<project_id>/<job_id>/` (local) or `/app/data/staging/<project_id>/<job_id>/` (remote) with a unified diff and SHA-256 `base_sha256`.
3. **Drift Protection on Apply:** `worker_apply_staged` must verify the live file's SHA-256 matches `base_sha256` before writing, and must create a backup (`backup.orig` locally, `.bak` remotely).
4. **Secret & Binary Denylist:** Never send `.env*`, `*.pem`, `*.key`, `id_rsa*`, `id_ed25519*`, `*secret*`, `*credential*`, `.git/`, `node_modules/`, `.venv/`, `.worker_staging/`, or binary blobs to OpenRouter.
5. **Token-Budgeted Responses:** Scan and ask calls enforce `max_return_chars` (default `3000`) so bulk output never floods the primary agent's context window.
6. **OpenRouter-Managed Spend Caps:** Spend caps are managed on OpenRouter directly; AnvilMCP tracks per-project, per-tier, per-model spend and cache savings in SQLite and exposes live OpenRouter credit/key usage via `GET /api/v1/spend` (`worker_spend`).

## 3. Project Isolation & Multi/Inter-Project Rules
- **Isolated Project (`mode="isolated"`):** Always pass a stable `project_id` (e.g., repo folder name). Cache keys, spend ledger rows, and staging directories are strictly partitioned by `project_id`.
- **Multi-Project (`mode="multi"`):** Pass explicit `scopes` with distinct `project_id`s; findings are grouped by `[project_id] path:line`.
- **Inter-Project (`mode="interproject"`):** Use `worker_compare_projects` to compare interfaces, configs, or patterns across multiple isolated projects (local and/or remote SSH targets) without merging their staging areas.
