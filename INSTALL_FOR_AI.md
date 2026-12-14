# AnvilMCP — AI-Assisted Installation Playbook (`INSTALL_FOR_AI.md`)

If the user asked you to install **AnvilMCP**, follow these 4 steps in order.  
**Do NOT overwrite existing MCP servers** in the user's config, and **do NOT skip the questionnaire** unless the user already answered all 5 items.

---

## Step 1 — Read-Only Environment Check
Check what is available on the user's machine:
1. OS (`Windows` / `macOS` / `Linux`), `git`, `docker compose`, and `python3` (or `python` / `uv`).
2. Which MCP client config files exist:
   - **Antigravity (AGY):** `~/.gemini/config/mcp_config.json`
   - **Claude Code:** `~/.claude.json` (or `.mcp.json` in workspace)
   - **Cursor:** `~/.cursor/mcp.json`
   - **Windsurf:** `~/.codeium/windsurf/mcp_config.json`

---

## Step 2 — Ask the User This 5-Question Setup Questionnaire
Before editing files or running Docker, ask the user these 5 short questions (use multiple-choice UI if your agent supports it, or concise numbered questions):

1. **Provider Mode:**
   - `openrouter` — Cloud prepaid (`<1¢`/run, 1M context, zero GPU needed)
   - `ollama` — 100% Local GPU (`$0.00`/call, no API key needed)
   - `lmstudio` — 100% Local LM Studio (`$0.00`/call)
   - `hybrid` — Local GPU first (`$0.00`) + OpenRouter fallback
2. **Where will the backend run?**
   - Local Docker on this machine (`http://127.0.0.1:8787`)
   - Separate Homelab / VPS / Proxmox LXC (ask for LAN IP and optional Tailscale IP for automatic failover)
3. **Credentials / Local URL:**
   - If `openrouter` or `hybrid`: Ask if they want to paste `OPENROUTER_API_KEY` now OR leave a placeholder (`REPLACE_WITH_YOUR_OPENROUTER_KEY`) to paste into `server/.env` themselves.
   - If `ollama` / `lmstudio` / `hybrid`: Confirm local URL (default `http://host.docker.internal:11434/v1` for Ollama, `http://host.docker.internal:1234/v1` for LM Studio).
4. **Which coding agent(s) should be wired up?**
   - Antigravity (AGY), Claude Code, Cursor, Windsurf, or print JSON only.
5. **Install the Partner Skill (`skills/anvil-delegate/`)?**
   - **Recommended:** Yes — teaches the agent the **Ask-First Approval Gate** (never spends OpenRouter credits silently), 1-shot brief rules, and diff-checker rubric.

---

## Step 3 — Deterministic Installation
Once the user answers:

1. **Clone (if not already cloned):**
   ```bash
   git clone https://github.com/RobieElliz/AnvilMCP.git
   cd AnvilMCP
   ```

2. **Generate `server/.env` non-interactively:**
   ```bash
   python scripts/setup.py --non-interactive --mode <openrouter|ollama|lmstudio|hybrid> \
     --worker-urls "<WORKER_URLS>" \
     --json
   ```
   *(Pass `--openrouter-key "..."` if provided, `--ollama-url "..."` / `--lmstudio-url "..."` if customized, and `--force` only if the user approved overwriting an existing `.env`.)*  
   Capture the returned JSON (`mcp_config_snippet` and `worker_urls`).

3. **Start the backend (if running Docker locally):**
   ```bash
   cd server && docker compose up -d --build
   ```

4. **Install the portable MCP client (`client/`):**
   ```bash
   cd ../client
   python -m venv .venv
   # Linux/macOS: .venv/bin/pip install -e .
   # Windows:     .venv\Scripts\pip.exe install -e .
   ```

5. **Safely merge into the user's MCP config:**
   - Read the existing JSON config file (or create `{"mcpServers": {}}` if missing).
   - Set `mcpServers["anvil-mcp"]` using the absolute path to `client/.venv/bin/anvil-mcp` (or `client\.venv\Scripts\anvil-mcp.exe` on Windows) and the `env` (`ANVIL_WORKER_URLS`, `ANVIL_API_TOKEN`) from step 2.
   - **Preserve all existing `mcpServers` entries untouched.**

6. **Install Partner Skill (if approved):**
   - Antigravity: copy `skills/anvil-delegate/` → `~/.gemini/config/skills/anvil-delegate/`
   - Claude Code: copy `skills/anvil-delegate/` → `~/.claude/skills/anvil-delegate/`
   - Cursor / Codex: copy `skills/anvil-delegate/` → `.agents/skills/anvil-delegate/`

---

## Step 4 — Verify & Hand Off
1. Verify `GET <WORKER_URL>/health` returns `200 OK` and `GET <WORKER_URL>/api/v1/status` succeeds with `Authorization: Bearer <ANVIL_API_TOKEN>`.
2. Tell the user:
   - Their **Web Dashboard** URL (`<WORKER_URL>/`) where they can view spend, live providers, staged diffs, and edit tiers visually.
   - If they left `OPENROUTER_API_KEY` as a placeholder, the exact path (`server/.env`) to paste it and run `cd server && docker compose up -d`.
   - Remind them to reload MCP servers in their editor and try `worker_status` or `worker_configure(action="get")`.
