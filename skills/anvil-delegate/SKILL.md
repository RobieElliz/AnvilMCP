---
name: anvil-delegate
description: >-
  Delegates bulk file/repo scanning, remote SSH host inspection, boilerplate/test/doc
  drafting, and cross-project comparisons to AnvilMCP (self-hosted OpenRouter subagent
  backend) using the Architect -> Worker -> Checker workflow to save frontier AI credits.
---

# AnvilMCP Delegation (`anvil-mcp`)

Use `anvil-mcp` tools when a task involves **reading many files**, **comparing multiple/inter-project codebases**, **scanning allowlisted SSH/Tailscale hosts**, or **writing boilerplate, unit tests, docs, or mechanical refactors**.

## Mandatory Approval Gate (Ask First — Never Auto-Invoke)
- **Do NOT automatically invoke** `worker_scan`, `worker_compare_projects`, `worker_draft`, `worker_batch_draft`, or `worker_ask` on your own.
- Whenever offloading to AnvilMCP would help, **ask the user first** in 1–2 concise sentences specifying:
  1. What you want to delegate (scope / `project_id` / target), and
  2. Which tier (`scout` / `coder` / `writer`) you plan to use.
- Only call the worker tools after the user confirms (or if the user explicitly asked to use AnvilMCP).
- Read-only `worker_status` / `worker_spend` may be called directly whenever the user asks about worker health or OpenRouter spend.

## Core Loop: Architect → Worker → Checker
1. **Architect (Primary Agent):** Scope the smallest relevant `project_root` + `globs` (or `target` + `remote_paths`), pass a clean `project_id`, and write an explicit specification.
2. **Worker (AnvilMCP + OpenRouter):**
   - `worker_scan` — Isolated single-project scan (SHA-256 cached).
   - `worker_compare_projects` — Multi-project / inter-project comparison.
   - `worker_draft` / `worker_batch_draft` — Diff-first staged file generation.
   - `worker_ask` — Cheap stateless triage/summarization.
3. **Checker (Primary Agent):** Inspect only the returned unified diff, `diff_stats`, and `lint_status` (or line-cited scan brief). Use `worker_revise(job_id, feedback)` for fixes, and `worker_apply_staged(job_id)` only after verifying the diff.
