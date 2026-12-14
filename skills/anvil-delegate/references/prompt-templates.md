# AnvilMCP 1-Shot Prompt Templates

Use these templates to write tight, zero-ambiguity specifications for `anvil-mcp` tools.

---

## 1. Isolated Repo Scan (`worker_scan` — `scout`)
```json
{
  "project_id": "my-service",
  "project_root": "/abs/path/to/my-service",
  "globs": ["src/**/*.py", "pyproject.toml"],
  "tier": "scout",
  "max_return_chars": 3000,
  "questions": "1. List all HTTP endpoints with file:line and auth middleware.\n2. Identify where DB connections are opened/closed.\n3. Flag any hardcoded timeouts or retries.\nFormat as concise bullets with exact path:line_number citations."
}
```

---

## 2. Inter-Project Comparison (`worker_compare_projects` — `scout`)
```json
{
  "mode": "interproject",
  "tier": "scout",
  "max_return_chars": 3500,
  "projects": [
    {
      "project_id": "backend-api",
      "project_root": "/abs/path/to/backend-api",
      "globs": ["src/schemas/*.py", "src/routes/*.py"]
    },
    {
      "project_id": "web-client",
      "project_root": "/abs/path/to/web-client",
      "globs": ["src/api/*.ts", "src/types/*.ts"]
    }
  ],
  "questions": "Compare request/response field names and types between [backend-api] and [web-client]. List every mismatch with [project_id] path:line_number."
}
```

---

## 3. Single File Draft (`worker_draft` — `coder` or `writer`)
```json
{
  "project_id": "my-service",
  "project_root": "/abs/path/to/my-service",
  "file_path": "tests/test_auth.py",
  "context_paths": ["src/auth.py", "tests/conftest.py"],
  "tier": "coder",
  "spec": "Write pytest unit tests for src/auth.py:\n- Test valid JWT, expired JWT, missing Bearer prefix, and wrong signature.\n- Use existing fixtures from tests/conftest.py.\n- Constraints: do NOT mock hmac.compare_digest; keep tests deterministic and offline.\n- Acceptance: all tests runnable via `pytest tests/test_auth.py`."
}
```

---

## 4. Parallel Batch Draft (`worker_batch_draft`)
```json
{
  "default_project_id": "my-service",
  "default_project_root": "/abs/path/to/my-service",
  "items": [
    {
      "file_path": "src/models/user.py",
      "tier": "coder",
      "context_paths": ["src/models/base.py"],
      "spec": "Add `last_login_at: datetime | None = None` field and `to_public_dict()` method. Preserve all existing fields and docstrings."
    },
    {
      "file_path": "CHANGELOG.md",
      "tier": "writer",
      "spec": "Add an Unreleased section documenting the new `last_login_at` user field in Keep-a-Changelog format."
    }
  ]
}
```

---

## 5. Surgical Revision (`worker_revise`)
```json
{
  "job_id": "<job_id>",
  "project_root": "/abs/path/to/my-service",
  "feedback": "- Line 24: `verify_token` raises ValueError instead of HTTPException(401); match src/auth.py.\n- Line 52: restore the `expires_at` null check that was removed.\n- Keep everything else unchanged."
}
```
