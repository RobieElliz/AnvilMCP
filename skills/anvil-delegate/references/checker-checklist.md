# AnvilMCP Checker Diff Audit Checklist

Run through these checks before calling `worker_apply_staged(job_id)`:

## 1. Imports & Symbol Verification
- [ ] Every newly imported module/symbol actually exists in the repo or `requirements.txt` / `package.json`.
- [ ] No invented helper functions, nonexistent kwargs, or hallucinated SDK methods.

## 2. Diff Scope & Regressions
- [ ] `diff_stats` (`added` / `removed`) matches the expected scope—watch out for unexpectedly large `removed` counts.
- [ ] No unrelated functions, comments, docstrings, or config keys were accidentally deleted or reformatted.
- [ ] No hardcoded secrets, API keys, or local machine paths slipped into the staged output.

## 3. Correctness & Edge Cases
- [ ] Function signatures, return types, and exception types match the caller's contract.
- [ ] Empty inputs, `None`/null values, and error paths are handled cleanly.
- [ ] File paths and `project_id` boundaries are respected.

## 4. Lint & Drift Safety
- [ ] `lint_status` reports `ok` (or `skipped` only when no checker exists for the file type).
- [ ] If `worker_apply_staged` reports **SHA-256 drift** (live file changed since staging), do **not** force-overwrite—re-run `worker_draft` against the updated live file.

## 5. Escalation Rule
- **1–2 small defects:** Call `worker_revise(job_id, feedback)` with concise line-referenced bullets.
- **Still broken after 2 revisions** (or subtle logic/concurrency issue): Stop delegating that file and apply the fix directly in the primary agent.
