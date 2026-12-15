from __future__ import annotations

import hashlib
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterator


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


class WorkerDB:
    """SQLite persistence for project-isolated scan cache, spend ledger, and staged jobs."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            yield conn
            conn.commit()
        finally:
            conn.close()

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS scan_cache (
                    cache_key TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    scope_mode TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    prompt_hash TEXT NOT NULL,
                    model TEXT NOT NULL,
                    response_text TEXT NOT NULL,
                    last_cost_usd REAL NOT NULL DEFAULT 0.0,
                    hit_count INTEGER NOT NULL DEFAULT 0,
                    created_at TEXT NOT NULL,
                    last_hit_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_scan_cache_project ON scan_cache(project_id);

                CREATE TABLE IF NOT EXISTS spend_ledger (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    project_id TEXT NOT NULL,
                    endpoint TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    provider TEXT NOT NULL DEFAULT 'openrouter',
                    model TEXT NOT NULL,
                    prompt_tokens INTEGER NOT NULL DEFAULT 0,
                    completion_tokens INTEGER NOT NULL DEFAULT 0,
                    reasoning_tokens INTEGER NOT NULL DEFAULT 0,
                    total_tokens INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    cache_hit INTEGER NOT NULL DEFAULT 0,
                    saved_usd REAL NOT NULL DEFAULT 0.0,
                    finish_reason TEXT NOT NULL DEFAULT 'stop',
                    job_id TEXT,
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_spend_project ON spend_ledger(project_id);
                CREATE INDEX IF NOT EXISTS idx_spend_created ON spend_ledger(created_at);

                CREATE TABLE IF NOT EXISTS staged_jobs (
                    job_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    target TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    base_sha256 TEXT NOT NULL,
                    staged_content TEXT NOT NULL,
                    diff_text TEXT NOT NULL,
                    status TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    model TEXT NOT NULL,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_staged_project ON staged_jobs(project_id);
                CREATE TABLE IF NOT EXISTS forge_runs (
                    run_id TEXT PRIMARY KEY,
                    project_id TEXT NOT NULL,
                    tier TEXT NOT NULL,
                    status TEXT NOT NULL,
                    step_count INTEGER NOT NULL DEFAULT 0,
                    cost_usd REAL NOT NULL DEFAULT 0.0,
                    tokens INTEGER NOT NULL DEFAULT 0,
                    soft_budget_usd REAL NOT NULL DEFAULT 0.25,
                    current_phase TEXT NOT NULL DEFAULT '',
                    last_action TEXT NOT NULL DEFAULT '',
                    block_reason TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_forge_runs_project ON forge_runs(project_id, updated_at);
                """
            )
            # Safe migrations for existing databases
            cols = {r["name"] for r in conn.execute("PRAGMA table_info(spend_ledger)").fetchall()}
            if "reasoning_tokens" not in cols:
                conn.execute("ALTER TABLE spend_ledger ADD COLUMN reasoning_tokens INTEGER NOT NULL DEFAULT 0")
            if "finish_reason" not in cols:
                conn.execute("ALTER TABLE spend_ledger ADD COLUMN finish_reason TEXT NOT NULL DEFAULT 'stop'")
            if "provider" not in cols:
                conn.execute("ALTER TABLE spend_ledger ADD COLUMN provider TEXT NOT NULL DEFAULT 'openrouter'")
            # Auto-purge any poisoned empty scan_cache rows
            conn.execute("DELETE FROM scan_cache WHERE TRIM(response_text) = ''")

    @staticmethod
    def build_scan_cache_key(
        project_id: str,
        scope_mode: str,
        content_hash: str,
        prompt_hash: str,
        model: str,
    ) -> str:
        raw = f"{project_id}|{scope_mode}|{content_hash}|{prompt_hash}|{model}"
        return sha256_text(raw)

    def get_scan_cache(self, cache_key: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM scan_cache WHERE cache_key = ?", (cache_key,)
            ).fetchone()
            if row is None:
                return None
            now = utc_now_iso()
            conn.execute(
                "UPDATE scan_cache SET hit_count = hit_count + 1, last_hit_at = ? WHERE cache_key = ?",
                (now, cache_key),
            )
            return dict(row)

    def put_scan_cache(
        self,
        *,
        cache_key: str,
        project_id: str,
        scope_mode: str,
        content_hash: str,
        prompt_hash: str,
        model: str,
        response_text: str,
        last_cost_usd: float,
    ) -> None:
        if not response_text or not response_text.strip():
            return
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO scan_cache (
                    cache_key, project_id, scope_mode, content_hash, prompt_hash,
                    model, response_text, last_cost_usd, hit_count, created_at, last_hit_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 0, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    response_text = excluded.response_text,
                    last_cost_usd = excluded.last_cost_usd,
                    last_hit_at = excluded.last_hit_at
                """,
                (
                    cache_key,
                    project_id,
                    scope_mode,
                    content_hash,
                    prompt_hash,
                    model,
                    response_text,
                    float(last_cost_usd),
                    now,
                    now,
                ),
            )

    def clear_scan_cache(self, project_id: str | None = None) -> int:
        with self._conn() as conn:
            if project_id:
                cur = conn.execute("DELETE FROM scan_cache WHERE project_id = ?", (project_id,))
            else:
                cur = conn.execute("DELETE FROM scan_cache")
            return int(cur.rowcount or 0)

    def record_spend(
        self,
        *,
        project_id: str,
        endpoint: str,
        tier: str,
        model: str,
        provider: str = "openrouter",
        prompt_tokens: int = 0,
        completion_tokens: int = 0,
        reasoning_tokens: int = 0,
        total_tokens: int = 0,
        cost_usd: float = 0.0,
        cache_hit: bool = False,
        saved_usd: float = 0.0,
        finish_reason: str = "stop",
        job_id: str | None = None,
    ) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO spend_ledger (
                    project_id, endpoint, tier, provider, model, prompt_tokens, completion_tokens,
                    reasoning_tokens, total_tokens, cost_usd, cache_hit, saved_usd,
                    finish_reason, job_id, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_id,
                    endpoint,
                    tier,
                    provider,
                    model,
                    int(prompt_tokens),
                    int(completion_tokens),
                    int(reasoning_tokens),
                    int(total_tokens),
                    float(cost_usd),
                    1 if cache_hit else 0,
                    float(saved_usd),
                    finish_reason,
                    job_id,
                    utc_now_iso(),
                ),
            )

    def get_spend_summary(
        self, days: int = 30, project_id: str | None = None
    ) -> dict[str, Any]:
        cutoff = (datetime.now(timezone.utc) - timedelta(days=max(days, 1))).isoformat()
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        where = "WHERE created_at >= ?"
        params: list[Any] = [cutoff]
        if project_id:
            where += " AND project_id = ?"
            params.append(project_id)

        with self._conn() as conn:
            totals_row = conn.execute(
                f"""
                SELECT
                    COUNT(*) AS total_calls,
                    COALESCE(SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END), 0) AS cache_hits,
                    COALESCE(SUM(prompt_tokens), 0) AS prompt_tokens,
                    COALESCE(SUM(completion_tokens), 0) AS completion_tokens,
                    COALESCE(SUM(reasoning_tokens), 0) AS reasoning_tokens,
                    COALESCE(SUM(total_tokens), 0) AS total_tokens,
                    COALESCE(SUM(cost_usd), 0.0) AS total_cost_usd,
                    COALESCE(SUM(saved_usd), 0.0) AS estimated_saved_usd
                FROM spend_ledger
                {where}
                """,
                params,
            ).fetchone()

            today_params: list[Any] = [f"{today_prefix}%"]
            today_where = "WHERE created_at LIKE ?"
            if project_id:
                today_where += " AND project_id = ?"
                today_params.append(project_id)
            today_row = conn.execute(
                f"SELECT COALESCE(SUM(cost_usd), 0.0) AS today_usd FROM spend_ledger {today_where}",
                today_params,
            ).fetchone()

            by_project = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT project_id,
                           COUNT(*) AS calls,
                           SUM(CASE WHEN cache_hit = 1 THEN 1 ELSE 0 END) AS cache_hits,
                           SUM(total_tokens) AS total_tokens,
                           ROUND(SUM(cost_usd), 6) AS cost_usd,
                           ROUND(SUM(saved_usd), 6) AS saved_usd
                    FROM spend_ledger {where}
                    GROUP BY project_id
                    ORDER BY cost_usd DESC
                    """,
                    params,
                ).fetchall()
            ]

            by_tier = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT tier,
                           COUNT(*) AS calls,
                           SUM(total_tokens) AS total_tokens,
                           ROUND(SUM(cost_usd), 6) AS cost_usd
                    FROM spend_ledger {where}
                    GROUP BY tier
                    ORDER BY cost_usd DESC
                    """,
                    params,
                ).fetchall()
            ]

            by_model = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT model,
                           COUNT(*) AS calls,
                           SUM(total_tokens) AS total_tokens,
                           ROUND(SUM(cost_usd), 6) AS cost_usd
                    FROM spend_ledger {where}
                    GROUP BY model
                    ORDER BY cost_usd DESC
                    """,
                    params,
                ).fetchall()
            ]

            by_provider = [
                dict(r)
                for r in conn.execute(
                    f"""
                    SELECT provider,
                           COUNT(*) AS calls,
                           SUM(total_tokens) AS total_tokens,
                           ROUND(SUM(cost_usd), 6) AS cost_usd
                    FROM spend_ledger {where}
                    GROUP BY provider
                    ORDER BY calls DESC
                    """,
                    params,
                ).fetchall()
            ]

            cache_row = conn.execute(
                "SELECT COUNT(*) AS entries, COALESCE(SUM(hit_count), 0) AS total_hits FROM scan_cache"
            ).fetchone()

        return {
            "window_days": days,
            "filter_project_id": project_id,
            "today_cost_usd": round(float(today_row["today_usd"]), 6),
            "totals": {
                "total_calls": int(totals_row["total_calls"]),
                "cache_hits": int(totals_row["cache_hits"]),
                "prompt_tokens": int(totals_row["prompt_tokens"]),
                "completion_tokens": int(totals_row["completion_tokens"]),
                "reasoning_tokens": int(totals_row["reasoning_tokens"]),
                "total_tokens": int(totals_row["total_tokens"]),
                "total_cost_usd": round(float(totals_row["total_cost_usd"]), 6),
                "estimated_saved_usd": round(float(totals_row["estimated_saved_usd"]), 6),
            },
            "cache_store": {
                "entries": int(cache_row["entries"]),
                "total_hits": int(cache_row["total_hits"]),
            },
            "by_project": by_project,
            "by_tier": by_tier,
            "by_model": by_model,
            "by_provider": by_provider,
        }

    def list_staged_jobs(self, limit: int = 25, project_id: str | None = None) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if project_id:
                rows = conn.execute(
                    """
                    SELECT job_id, project_id, target, file_path, status, tier, model,
                           cost_usd, diff_text, created_at, updated_at
                    FROM staged_jobs
                    WHERE project_id = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (project_id, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT job_id, project_id, target, file_path, status, tier, model,
                           cost_usd, diff_text, created_at, updated_at
                    FROM staged_jobs
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]

    def save_staged_job(
        self,
        *,
        job_id: str,
        project_id: str,
        target: str,
        file_path: str,
        base_sha256: str,
        staged_content: str,
        diff_text: str,
        status: str,
        tier: str,
        model: str,
        cost_usd: float,
    ) -> None:
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO staged_jobs (
                    job_id, project_id, target, file_path, base_sha256, staged_content,
                    diff_text, status, tier, model, cost_usd, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(job_id) DO UPDATE SET
                    staged_content = excluded.staged_content,
                    diff_text = excluded.diff_text,
                    status = excluded.status,
                    model = excluded.model,
                    cost_usd = staged_jobs.cost_usd + excluded.cost_usd,
                    updated_at = excluded.updated_at
                """,
                (
                    job_id,
                    project_id,
                    target,
                    file_path,
                    base_sha256,
                    staged_content,
                    diff_text,
                    status,
                    tier,
                    model,
                    float(cost_usd),
                    now,
                    now,
                ),
            )

    def get_staged_job(self, job_id: str) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM staged_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            return dict(row) if row else None

    def update_staged_job_status(self, job_id: str, status: str) -> None:
        with self._conn() as conn:
            conn.execute(
                "UPDATE staged_jobs SET status = ?, updated_at = ? WHERE job_id = ?",
                (status, utc_now_iso(), job_id),
            )

    def upsert_forge_run(
        self,
        *,
        run_id: str,
        project_id: str,
        tier: str,
        status: str,
        step_count: int = 0,
        cost_usd: float = 0.0,
        tokens: int = 0,
        soft_budget_usd: float = 0.25,
        current_phase: str = "",
        last_action: str = "",
        block_reason: str = "",
        summary: str = "",
    ) -> None:
        now = utc_now_iso()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO forge_runs (
                    run_id, project_id, tier, status, step_count, cost_usd, tokens,
                    soft_budget_usd, current_phase, last_action, block_reason, summary,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(run_id) DO UPDATE SET
                    status = excluded.status,
                    step_count = excluded.step_count,
                    cost_usd = excluded.cost_usd,
                    tokens = excluded.tokens,
                    soft_budget_usd = excluded.soft_budget_usd,
                    current_phase = excluded.current_phase,
                    last_action = excluded.last_action,
                    block_reason = excluded.block_reason,
                    summary = excluded.summary,
                    updated_at = excluded.updated_at
                """,
                (
                    run_id,
                    project_id,
                    tier,
                    status,
                    int(step_count),
                    float(cost_usd),
                    int(tokens),
                    float(soft_budget_usd),
                    current_phase[:500],
                    last_action[:1000],
                    block_reason[:1000],
                    summary[:4000],
                    now,
                    now,
                ),
            )

    def list_forge_runs(self, limit: int = 20, project_id: str | None = None) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if project_id:
                rows = conn.execute(
                    """
                    SELECT run_id, project_id, tier, status, step_count, cost_usd, tokens,
                           soft_budget_usd, current_phase, last_action, block_reason, summary,
                           created_at, updated_at
                    FROM forge_runs
                    WHERE project_id = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (project_id, int(limit)),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT run_id, project_id, tier, status, step_count, cost_usd, tokens,
                           soft_budget_usd, current_phase, last_action, block_reason, summary,
                           created_at, updated_at
                    FROM forge_runs
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (int(limit),),
                ).fetchall()
            return [dict(r) for r in rows]
