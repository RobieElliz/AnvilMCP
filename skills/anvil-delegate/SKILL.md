---
name: anvil-delegate
description: >-
  Use proactively before reading >3 unfamiliar files, mapping or auditing a repository,
  comparing multiple projects, inspecting SSH/Tailscale hosts, drafting >40-line
  code/tests, or updating README/CHANGELOG/ARCHITECTURE docs. Enforces an Ask-First
  Approval Gate before calling AnvilMCP.
---

# AnvilMCP Partner Delegation (`anvil-mcp`)

Offload bulk reading, cross-project comparison, and boilerplate/test/doc drafting to **AnvilMCP** (`scout`, `coder`, `writer`) while keeping the primary frontier agent focused on **architecture, precision specs, and diff verification**.

---

## 1. Mandatory Ask-First Approval Gate
- **NEVER auto-invoke** `worker_scan`, `worker_compare_projects`, `worker_draft`, `worker_batch_draft`, `worker_ask`, `worker_run_agent`, `worker_forge_start`, `worker_forge_steer`, `worker_forge_stop`, or mutating `worker_configure` actions (`set_tier`, `delete_tier`, `set_provider`, `apply_preset`) without user confirmation.
- **Proactive `Anvil Forge` Suggestion:** When you encounter a large multi-file feature, deep refactor (>5 files), or long autonomous research/build/test-and-fix job, proactively suggest **Anvil Forge** (`worker_forge_start`) to save frontier tokens, stating the proposed `project_id`, `plan_context`, `trust_level` (`"safe"` staged vs. `"dev"` direct writes + dev shell self-testing in git repos), enabled powers, and `soft_budget_usd` checkpoint (default `$0.25`). **Do NOT use Anvil Forge for small single-file (<100 KB) refactors** — do those directly or via `worker_batch_draft` to avoid polling overhead.
- Whenever offloading to AnvilMCP (or tuning a tier/provider via `worker_configure`) would help, **ask first in 1–2 concise sentences** stating:
  - **Scope & `project_id`:** What files/folders/targets will be read or drafted (or which powers—`trust_level`, `enable_web`, `enable_staging`, `enable_shell`, `skills`, `mcp_servers`—will be enabled on `worker_run_agent` / `worker_forge_start`).
  - **Tier & Goal:** `scout` (scan/research/compare), `coder` (code/tests/refactors), `writer` (docs), or `forge` (unlocked-step autonomous Forge run).
- Proceed immediately if the user confirms or already asked to use AnvilMCP (or says **"Use Anvil Forge"** / **"Use Anvil Forge in dev mode"**).
- Read-only `worker_status`, `worker_spend`, `worker_list_capabilities`, `worker_forge_status`, `worker_forge_wait`, and `worker_configure(action="get")` may be called directly when checking health, spend, capabilities, Forge progress, or active config. Use `worker_forge_wait(run_id, timeout_seconds=180)` instead of tight `schedule` + `worker_forge_status` polling loops.

---

## 2. Delegation Triage Matrix

| Task Type | Route | Why |
| :--- | :--- | :--- |
| Reading >3 unfamiliar files, repo mapping, log/config audits | **Delegate → `scout`** (or `local-scout` / `private`) | Keeps raw file contents out of primary context; SHA-256 cached (`$0.00` repeats). Use `private` (`local_only: true`) for strict offline privacy. |
| Multi-repo or inter-project contract/drift comparison | **Delegate → `worker_compare_projects`** | Isolates per-project scopes while comparing interfaces cleanly. |
| Web research, doc lookup, or calling installed skills/downstream MCPs | **Delegate → `worker_run_agent`** | Offloads multi-step search/fetch (`enable_web=True`) and MCP tool loops (`mcp_servers=[...]`, `skills=[...]`) at `<0.1¢`/run with full audit trace. |
| Large multi-file features (>5 files), deep refactors, or long autonomous research/build/test loops | **Delegate → `Anvil Forge`** (`worker_forge_start`) | Extreme token-saver mode: primary agent scans & writes a tight `plan_context`, then Forge runs unlocked steps (500 KB compaction + pinned `[FILES MANIFEST]` + same-file rewrite guard + `$0.25` soft budget checkpoint; use `trust_level="dev"` in git repos for edit→test→fix loops) while primary agent awaits `worker_forge_wait`. *(Skip Forge for single-file <100 KB refactors!)* |
| New modules/scripts >40 lines, unit tests, repetitive refactors | **Delegate → `coder`** (`worker_draft` / `worker_batch_draft`) | Saves frontier output tokens; produces diff-first staged files + syntax check. |
| `README.md`, `CHANGELOG.md`, `ARCHITECTURE.md`, docstrings | **Delegate → `writer`** | High-volume prose/markdown drafted cheaply for fast diff review. |
| Surgical <15-line edits, auth/crypto/security logic, subtle race/concurrency bugs | **Do Directly** | Frontier reasoning is faster and safer than round-tripping a small edit. |
| Deterministic/structured CAD & generated formats (`.kicad_sch`, `.kicad_pcb`, lockfiles, schemas) | **Do Directly (scripts / CLI)** | Deterministic Python scripts and native CLI tools are faster and safer than LLM diffs. |

---

## 3. 1-Shot Worker Brief Rules
Cheap models succeed on the first try when specs leave zero ambiguity:
1. **Stable `project_id`:** Always pass a consistent slug (e.g., repo folder name) to keep SQLite cache, spend ledger, and `.worker_staging/<project_id>/` isolated. Projects do **not** need to appear in `registered_projects` (`projects.yaml`) to be scanned or drafted.
2. **Local vs. Remote Paths:** With `target="local"` (default), the local MCP reads `project_root` directly from your local filesystem (including network/mapped drives) and sends filtered files to the server—the workspace does **not** need to be mounted on the server. Only use `target="<ssh-alias>"` + `remote_paths` for remote SSH hosts.
3. **Narrowest `globs`:** Pass `["src/**/*.py", "pyproject.toml"]` instead of scanning everything.
4. **Explicit Contracts:** Name exact function/class signatures, types, error cases, and **non-goals** ("do NOT modify existing public exports").
5. **Line-Cited Scans:** Require `path:line_number` citations and keep `max_return_chars` tight (`2000–3500`).
6. **Template Library:** Read [references/prompt-templates.md](references/prompt-templates.md) before drafting complex scans or batch jobs.

---

## 4. Strict Checker & Escalation Loop
Never blindly apply staged output. After `worker_draft` or `worker_batch_draft`:
1. **Inspect `diff_stats`, `lint_status`, and the unified diff** against [references/checker-checklist.md](references/checker-checklist.md):
   - Hallucinated imports, symbols, or non-existent helper methods
   - Accidental deletion of existing logic, comments, or edge-case guards
   - Unhandled error paths or type/interface mismatches
   - Syntax/lint failures in `lint_status`
2. **Revise, Don't Rewrite:** If something is off, send 2–3 surgical bullets to `worker_revise(job_id, feedback)` rather than regenerating the file in the primary agent.
3. **Max 2 Revisions:** If a `job_id` still fails verification after **2** `worker_revise` rounds, stop delegating that file and finish it directly in the primary agent.
4. **Safe Apply:** Call `worker_apply_staged(job_id)` only after the diff passes review. If SHA-256 drift is reported, re-draft against the updated file.

---

## 5. Cache & Spend Discipline
- Keep `project_id` and `globs` consistent across turns so unchanged files hit the SQLite SHA-256 cache (`$0.00`).
- Leave `bypass_cache=False` unless files were modified in a way not captured or you explicitly need a fresh pass.
- Use `worker_spend(days=30, project_id="")` when asked to report OpenRouter prepaid balance, per-project costs, and cache savings.
