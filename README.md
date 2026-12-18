<div align="center">
  <img src="assets/anvil-mcp-logo.svg" width="128" height="128" alt="AnvilMCP Logo" />
  <h1>AnvilMCP</h1>
  <p>
    <a href="https://github.com/RobieElliz/AnvilMCP/actions/workflows/ci.yml"><img src="https://github.com/RobieElliz/AnvilMCP/actions/workflows/ci.yml/badge.svg" alt="CI" /></a>
    <a href="LICENSE"><img src="https://img.shields.io/badge/License-MIT-blue.svg" alt="License: MIT" /></a>
  </p>
</div>

[![M8ven Score](https://m8ven.ai/badge/mcp/robieelliz-anvilmcp-33shhk?v=796efd6d771fe1e6f6b293b303a68cf6)](https://m8ven.ai/mcp/robieelliz-anvilmcp-33shhk?s=readme)

<p><strong>Stop burning frontier AI credits on repo scans and boilerplate.</strong><br/>
AnvilMCP is a self-hostable <strong>OpenRouter &amp; Local AI subagent MCP server</strong> that lets your primary coding agent (Antigravity, Claude Code, Cursor, Windsurf) offload bulk file reading, cross-repo comparisons, and boilerplate/test/doc drafting—with <strong>diff-first staging</strong>, <strong>SHA-256 scan caching</strong>, <strong>live config tuning</strong>, and <strong>spend tracking</strong>.</p>

---

## 1-Prompt AI Install (Claude Code / Antigravity / Cursor / Windsurf)

Just paste this into your coding agent—it will run a 5-question setup questionnaire (OpenRouter vs Local Ollama/LM Studio vs Hybrid, keys, and skill install) and wire everything up safely:

```text
Install and configure AnvilMCP from https://github.com/RobieElliz/AnvilMCP by following INSTALL_FOR_AI.md. Ask me the setup questionnaire first before making changes.
```

---

## Why AnvilMCP?

Every time your frontier agent reads 30 files into its context window, you pay for those input tokens repeatedly on every turn. AnvilMCP flips that into an **Architect → Worker → Checker** loop:

1. **Architect (Primary Agent):** Scopes the task and writes a tight, exact spec.
2. **Worker (AnvilMCP + OpenRouter):** Reads the files directly, runs the scan (`scout`) or drafts the file (`coder` / `writer`), and writes to an isolated staging folder.
3. **Checker (Primary Agent):** Reviews only the compact line-cited brief or unified diff + syntax check, then calls `worker_apply_staged` (or `worker_revise` for surgical fixes).

```mermaid
flowchart LR
    Agent["Primary Agent (Architect + Checker)"] --> MCP["AnvilMCP Stdio Bridge"]
    MCP -- "Secret-filtered files / diffs" --> Server["AnvilMCP Backend (Docker :8787)"]
    Server -- "SHA-256 Cache Hit = $0.00" --> DB["SQLite Cache & Spend Ledger"]
    Server -- "Scout / Coder / Writer" --> OR["OpenRouter API"]
    Server -. "Optional Tailscale / LAN SSH" .-> Hosts["Remote Hosts (targets.yaml)"]
```

### Real-World Cost Benchmark
Measured on a live multi-file repository cleanup + parallel refactor:

| Operation | Tier / Model | Tokens Offloaded | OpenRouter Cost | Outcome |
| :--- | :--- | :--- | :--- | :--- |
| **6-file repo audit** (`~57 KB`) | `scout` (`qwen/qwen4-35b-a3b`) | `29,685` | **`$0.002489`** | Line-cited brief (~23 s); kept ~30k tokens out of primary context |
| **3-file parallel refactor** | `coder` + `writer` (`deepseek/deepseek-v4.1-flash-1017`) | `34,571` | **`$0.007280`** | Clean first-try diffs, `py_compile: ok`, `0` revisions needed (~25 s) |
| **Repeat scan** (unchanged files) | `scout` (SHA-256 SQLite cache) | `0` | **`$0.000000`** | Instant cache hit |

**Total for full audit + 3-file parallel refactor:** **`$0.00977` (< 1¢)**.

### 3-Mode Flexibility (Local `$0` vs OpenRouter `<1¢` vs Hybrid)

| Mode | Provider | Cost | Best For |
| :--- | :--- | :--- | :--- |
| **100% Local AI** | Ollama, LM Studio, `llama.cpp`, vLLM (`private` tier, `local_only: true`) | **`$0.00`** | Zero API key, offline/private codebases, local GPU/Apple Silicon |
| **OpenRouter Cloud** | `scout` (`qwen4-35b-a3b`), `coder`/`writer`/`forge` (`deepseek-v4.1-flash-1214`) | **`< 1¢`** | Zero local GPU needed, 1M context, fast parallel `worker_batch_draft` |
| **Hybrid (`local-scout`)** | Local GPU first (`3s` timeout) → OpenRouter fallback | **`$0.00` / `<1¢`** | Uses your desktop/Mac GPU when awake; fails over seamlessly when asleep |

---

## Embedded Web Dashboard

AnvilMCP serves a zero-build dark-mode dashboard at **`http://127.0.0.1:8787/`** (protected by your `ANVIL_API_TOKEN`) featuring live OpenRouter balance & cache savings, provider health pills, a syntax-colored **Staged Diffs Inspector**, and 1-click **Copy MCP Config** tabs:

<p align="center">
  <img src="assets/dashboard-preview.png" alt="AnvilMCP Embedded Web Dashboard" width="900" />
</p>

---

## Key Features

- **SHA-256 Scan Cache (`$0.00` Repeat Scans):** Unchanged files + identical questions hit the SQLite cache and track estimated USD saved.
- **Diff-First Safe Staging:** Workers **never** overwrite live files directly. Every edit produces a `job_id`, unified diff, local syntax check (`py_compile`, `json`, `yaml`, `node --check`), and SHA-256 drift guard + backup on apply.
- **Isolated, Multi-Project & Inter-Project Support:** Cache keys, spend ledger rows, and `.worker_staging/<project_id>/` are strictly partitioned by `project_id`.
- **Live OpenRouter Spend Visibility (`worker_spend`):** Combines live OpenRouter `/api/v1/credits` + `/api/v1/key` usage with local per-project, per-tier, and per-model breakdowns.
- **Automatic Secret & Binary Denylist:** Blocks `.env*`, `*.pem`, `*.key`, SSH keys, `credentials*.json`, `*secret*`, `.git/`, `node_modules/`, `.venv/`, and binaries before anything leaves your machine.
- **Portable Across Machines (LAN → Tailscale Failover):** Run the backend once on a homelab/VPS (or locally in Docker) and connect from Windows, macOS, or Linux with automatic endpoint failover.

---

## Quickstart (3 Steps)

### 1. Run Setup Wizard & Start the Backend (`server/`)

```bash
git clone https://github.com/RobieElliz/AnvilMCP.git
cd AnvilMCP
python scripts/setup.py
```

The interactive wizard lets you pick **OpenRouter**, **Ollama (`$0.00`)**, **LM Studio (`$0.00`)**, or **Hybrid**, generates a secure `ANVIL_API_TOKEN`, writes `server/.env`, and prints your ready-to-paste MCP config.

Start the container:

```bash
cd server
docker compose up -d --build
curl http://127.0.0.1:8787/health
```

Then open **`http://127.0.0.1:8787/`** for the Web Dashboard where you can switch **1-click presets** (`Budget OpenRouter`, `100% Local Ollama`, `Hybrid`) or edit/add model tiers and providers visually. *(AnvilMCP auto-bootstraps `server/config/models.yaml` from `models.example.yaml` on first boot so your custom settings never conflict with `git pull`.)*

### 2. Install the Local MCP Client (`client/`)

```bash
cd ../client
python -m venv .venv
# Linux / macOS:
.venv/bin/pip install -e .
# Windows PowerShell:
# .venv\Scripts\pip.exe install -e .
```

Or on macOS/Linux, run `./install_macos.sh`.

### 3. Register in Your MCP Client

Add `anvil-mcp` to your client's MCP config (`~/.gemini/config/mcp_config.json`, Claude Code, Cursor, etc.):

```json
{
  "mcpServers": {
    "anvil-mcp": {
      "command": "/ABSOLUTE/PATH/TO/AnvilMCP/client/.venv/bin/anvil-mcp",
      "args": [],
      "env": {
        "ANVIL_WORKER_URLS": "http://127.0.0.1:8787",
        "ANVIL_API_TOKEN": "YOUR_ANVIL_API_TOKEN"
      }
    }
  }
}
```

> **Homelab + Tailscale tip:** Set `ANVIL_WORKER_URLS` to `"http://192.168.1.50:8787,http://100.64.0.10:8787"` so your laptop tries LAN first (`2.5s` connect timeout) and automatically fails over to Tailscale when you're away.

---

## Partner Skill Kit (`skills/anvil-delegate/`)

AnvilMCP ships with a progressive-disclosure **Partner Skill** that teaches your primary coding agent how to delegate effectively, write 1-shot worker specs, audit diffs against common cheap-model pitfalls, and enforce an **Ask-First Approval Gate** (so it never spends OpenRouter credits silently).

- **`SKILL.md`** — Ask-First Gate, Delegation Triage Matrix (when to delegate vs. do directly), 1-shot brief rules, and 2-round revision/escalation loop.
- **`references/prompt-templates.md`** — Copy-ready JSON specs for `worker_scan`, `worker_compare_projects`, `worker_draft`, `worker_batch_draft`, and `worker_revise`.
- **`references/checker-checklist.md`** — Diff review rubric (imports, regressions, edge cases, lint, SHA-256 drift).

### Install the Partner Skill
- **Antigravity (AGY):**
  ```bash
  cp -r skills/anvil-delegate ~/.gemini/config/skills/
  ```
- **Claude Code:**
  ```bash
  cp -r skills/anvil-delegate ~/.claude/skills/
  ```
- **Cursor / Windsurf / Codex (Project-Scoped):**
  ```bash
  cp -r skills/anvil-delegate .agents/skills/
  ```

---

## MCP Tool Reference

| Tool | Purpose |
| :--- | :--- |
| `worker_status` | Health check, active route (LAN/Tailscale), configured models, targets, today's spend |
| `worker_spend` | Live OpenRouter prepaid credits/key usage + per-project/tier/model spend & cache savings |
| `worker_scan` | Scan local workspace or allowlisted SSH target with SHA-256 caching |
| `worker_compare_projects` | Multi-project or inter-project comparison across local and/or remote scopes |
| `worker_draft` | Draft a new file or edit into staging (returns unified diff + syntax check) |
| `worker_batch_draft` | Parallel diff-first drafting across multiple files/projects |
| `worker_revise` | Iterate on an existing `job_id` using concise reviewer feedback |
| `worker_apply_staged` | Apply a verified `job_id` after SHA-256 drift check + automatic backup |
| `worker_ask` | Low-cost stateless prompt/triage tagged to a `project_id` |
| `worker_configure` | Inspect or safely update tiers, local/cloud providers, or starter presets (`get \| set_tier \| delete_tier \| set_provider \| apply_preset`) |
| `worker_list_capabilities` | List installed local skills and configured downstream MCP servers available to `worker_run_agent` |
| `worker_run_agent` | Run a gated, multi-step tool-using subagent with opt-in FS, diff-first staging, allowlisted shell, SSRF-safe web research, installed skills, and downstream MCPs |
| `worker_forge_start` | Launch **Anvil Forge** (unlocked-step, 1M-context autonomous background subagent with stall watchdog & soft budget checkpoint; `trust_level="safe"\|"dev"`) |
| `worker_forge_wait` | Block up to `timeout_seconds` (default `180s`) until an Anvil Forge run finishes or pauses in `needs_guidance` |
| `worker_forge_status` | Poll live or persisted Anvil Forge run status, step count, spend, recent trace, and any `needs_guidance` blocker |
| `worker_forge_steer` | Unblock or redirect an Anvil Forge run (especially from `needs_guidance`), optionally raising `soft_budget_usd` |
| `worker_forge_stop` | Gracefully stop an active Anvil Forge run and persist its final state |

### Gated Agentic Toolkit (`worker_run_agent`)
When you want AnvilMCP to act autonomously (e.g., **explore a repo → research docs online → call a downstream MCP like `jlcpcb` → stage edits → run unit tests**), `worker_run_agent` exposes 6 opt-in powers, all gated by your primary agent and returned with a full step-by-step `trace`:
- **Sandboxed FS (`enable_fs=True`):** `fs_list`, `fs_search`, `fs_read` (secret/binary denylist enforced).
- **Diff-First Staging (`enable_staging=False`):** `fs_stage_write` writes only to `.worker_staging/`.
- **Allowlisted Shell (`enable_shell=False`):** `shell_run` requires explicit `allowed_commands` prefixes (`shell=False`, `30s` timeout, metacharacters blocked).
- **Web Research (`enable_web=False`):** `web_search` + `web_fetch` with SSRF protection (blocks `localhost`, RFC1918, Tailscale CGNAT `100.64.0.0/10`, metadata IPs).
- **Installed Skills (`skills=[...]`):** Loads `SKILL.md` directly into the worker at zero frontier context cost.
- **Downstream MCPs (`mcp_servers=[...]`, `allowed_tools=[...]`):** Connects on-demand to other servers in `mcp_config.json` (self-recursion hard-blocked).

### Anvil Forge — Extreme Token-Saver Autonomous Mode
When your primary agent proposes **Anvil Forge** (or you say **"Use Anvil Forge"** / **"Use Anvil Forge in dev mode"**), your frontier model only scans & writes a crisp `plan_context`, then hands off execution to `worker_forge_start` in the background:
- **`trust_level="safe"` vs. `"dev"`:** `safe` (default) uses diff-first `.worker_staging/` + `fs_read_staged`. `dev` unlocks parent-like `fs_direct_write` inside `project_root` + `shell_profile="dev"` (pre-allowlisted dev/test commands, `120s` timeout, validated `&&` chaining, destructive commands blocked) + `enable_web=True` so Forge can edit → run tests → self-heal in one pass.
- **Unlocked Steps & `500 KB` Manifest Compaction:** No fixed step ceiling; compacts older middle turns at `500 KB` while preserving a pinned `[FILES MANIFEST]` (with `rel_path`, `job_id`/`mode`, `lint_status`, and AST-extracted `exports`).
- **Built-in Stall Watchdog (`StallDetector`):** Automatically pauses in `needs_guidance` on repeated identical tool calls, same-file `>= 3x` rewrite loops, consecutive errors, empty responses, or zero-progress streaks.
- **Soft Budget Checkpoint & Blocking Wait:** Defaults to `soft_budget_usd = 0.25` (`0` = unlimited) and uses `worker_forge_wait` so your primary agent waits cleanly without burning turns polling.

---

## Documentation

- [INSTALL_FOR_AI.md](INSTALL_FOR_AI.md) — 1-prompt AI installer playbook & 5-question setup questionnaire
- [ARCHITECTURE.md](ARCHITECTURE.md) — Topology, SQLite schema, API endpoints, and security model
- [AGENTS.md](AGENTS.md) — Operational contract & approval gate for AI agents
- [CHANGELOG.md](CHANGELOG.md) — Release history
- [CONTRIBUTING.md](CONTRIBUTING.md) — Contribution & testing guidelines

## License

[MIT](LICENSE)
