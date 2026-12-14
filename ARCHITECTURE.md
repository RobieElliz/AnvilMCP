# ARCHITECTURE.md — AnvilMCP

## 1. High-Level Topology

```mermaid
flowchart LR
    subgraph Clients["MCP Clients (AGY / Claude Code / Cursor / Windsurf)"]
        Agent["Primary Agent (Architect + Checker)"]
        MCP["AnvilMCP Stdio Bridge (anvil-mcp)"]
        FS["Local Workspace + .worker_staging/"]
        Agent --> MCP
        MCP <--> FS
    end

    subgraph Backend["AnvilMCP Server (Docker / Homelab / VPS - :8787)"]
        API["FastAPI Service"]
        DB["SQLite WAL (/app/data/worker.db)"]
        Stage["Remote Staging (/app/data/staging/)"]
        SSH["AsyncSSH Runner (/root/.ssh:ro)"]
        API <--> DB
        API <--> Stage
        API --> SSH
    end

    subgraph Remote["Allowlisted SSH / Tailscale Hosts (Optional)"]
        Targets["targets.yaml hosts"]
    end

    OR["OpenRouter API"]

    MCP -- "LAN -> Tailscale Failover + Bearer Token" --> API
    SSH -- "Allowlisted paths" --> Targets
    API -- "Scout / Coder / Writer" --> OR
```

## 2. Design Principles
- **Hybrid Bridge:** Running a lightweight Stdio MCP (`anvil-mcp`) on your workstation alongside a centralized FastAPI backend keeps local OS file permissions intact while centralizing your OpenRouter API key, SQLite SHA-256 cache, spend ledger, and optional SSH runner.
- **Zero-Context-Leakage Scanning:** Local files are collected and secret-filtered by the local MCP and posted directly to the AnvilMCP backend → OpenRouter. The primary agent only receives a compact, line-cited answer (`max_return_chars`).
- **LAN → Tailscale Failover:** `ANVIL_WORKER_URLS` accepts a comma-separated list of endpoints (e.g. `http://192.168.1.50:8787,http://100.64.0.10:8787`) with a `2.5s` connect timeout on the first URL for fast automatic failover when switching networks.

## 3. SQLite Persistence (`server/app/db.py`)
- **`scan_cache`**: Keyed by `SHA-256(project_id | scope_mode | content_hash | prompt_hash | model)`. Repeat scans on unchanged files return at `$0.00` and increment `estimated_saved_usd`.
- **`spend_ledger`**: Records every call (`project_id`, `endpoint`, `tier`, `provider`, `model`, `prompt_tokens`, `completion_tokens`, `reasoning_tokens`, `total_tokens`, `cost_usd`, `cache_hit`, `saved_usd`, `finish_reason`, `job_id`, `created_at`).
- **`staged_jobs`**: Tracks `job_id`, `project_id`, `target`, `file_path`, `base_sha256`, `staged_content`, `diff_text`, `status` (`staged` | `revised` | `applied`).

## 4. HTTP API Surface (`server/app/main.py`)
- `GET /` — Embedded zero-build dark-mode Web Dashboard (`server/app/static/index.html`, token-gated + `?demo=1`).
- `GET /health` — Unauthenticated health & `openrouter_configured` check.
- `GET /api/v1/status` — Authenticated providers health, models, targets, cache stats, and today's USD spend.
- `GET /api/v1/spend?days=30&project_id=...` — Live OpenRouter `/api/v1/credits` + `/api/v1/key` combined with local SQLite breakdown by project, provider, tier, model, and cache savings.
- `GET /api/v1/jobs` — Recent staged/revised/applied diff jobs for the Web UI Diff Inspector.
- `GET/PUT/DELETE /api/v1/config*` — Pydantic-validated live tier, provider, and preset management (`models.yaml.bak` + hot-reload).
- `POST /api/v1/scan` — Isolated, multi-project, or inter-project scan with SHA-256 cache.
- `POST /api/v1/draft` & `POST /api/v1/batch_draft` — Diff-first staged code/doc generation.
- `POST /api/v1/revise` — Iterative revision on an existing `job_id`.
- `POST /api/v1/apply` — Remote SSH atomic apply with SHA-256 drift check + `.bak`, or local apply confirmation.
- `POST /api/v1/ask` — Stateless low-cost delegation.
- `POST /api/v1/agent_step` — Single tool-calling LLM turn for `worker_run_agent` (`client/anvil_mcp/agent_tools.py` & `downstream.py`).
- `POST /api/v1/cache/clear` — Clear `scan_cache` (all or per-project).
- `POST /api/v1/reload` — Hot-reload YAML configs without container restart.

## 5. Security Model
- **Bearer Auth:** All `/api/v1/*` endpoints require `Authorization: Bearer <ANVIL_API_TOKEN>` verified with `hmac.compare_digest`.
- **Secret Denylist:** Enforced both in the local MCP before upload and on the backend before forwarding to OpenRouter.
- **SSH Allowlist:** Remote targets must be explicitly declared with `enabled: true` and `allowed_paths` in `server/config/targets.yaml`.
- **Path Traversal Guard:** `project_id` is regex-validated and all file joins verify containment inside `project_root` or `allowed_paths`.
