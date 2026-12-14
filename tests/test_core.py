from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

# Allow importing server/app modules without installing as a package
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "server"))

from app.db import WorkerDB, sha256_text  # noqa: E402
from app.security import is_secret_or_ignored_path, safe_join, sanitize_project_id  # noqa: E402
from app.staging import StagingStore, compute_unified_diff, extract_file_content  # noqa: E402


class TestSecurity(unittest.TestCase):
    def test_secret_and_ignored_paths(self) -> None:
        blocked = [
            ".env",
            "sub/.env.production",
            "keys/id_ed25519",
            "certs/server.pem",
            "certs/private.key",
            "credentials.json",
            "my_secret_tokens.txt",
            "node_modules/pkg/index.js",
            ".git/HEAD",
            ".worker_staging/proj/job/staged.py",
            "assets/logo.png",
        ]
        for p in blocked:
            self.assertTrue(is_secret_or_ignored_path(p), f"Expected blocked: {p}")

        allowed = [
            "src/main.py",
            "README.md",
            "docker-compose.yml",
            "config/models.yaml",
        ]
        for p in allowed:
            self.assertFalse(is_secret_or_ignored_path(p), f"Expected allowed: {p}")

    def test_sanitize_project_id_and_safe_join(self) -> None:
        self.assertEqual(sanitize_project_id("my-app_01"), "my-app_01")
        self.assertEqual(sanitize_project_id(None), "default")
        with self.assertRaises(Exception):
            sanitize_project_id("../escape")

        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            ok = safe_join(base, "sub/file.py")
            self.assertTrue(str(ok).endswith("file.py"))
            with self.assertRaises(ValueError):
                safe_join(base, "../../etc/passwd")


class TestDBIsolationAndSpend(unittest.TestCase):
    def test_scan_cache_isolated_by_project(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = WorkerDB(Path(tmp) / "worker.db")
            content_hash = sha256_text("print('hello')")
            prompt_hash = sha256_text("summarize")

            k_a = db.build_scan_cache_key("proj-a", "isolated", content_hash, prompt_hash, "qwen/qwen4-35b-a3b")
            k_b = db.build_scan_cache_key("proj-b", "isolated", content_hash, prompt_hash, "qwen/qwen4-35b-a3b")
            self.assertNotEqual(k_a, k_b)

            db.put_scan_cache(
                cache_key=k_a,
                project_id="proj-a",
                scope_mode="isolated",
                content_hash=content_hash,
                prompt_hash=prompt_hash,
                model="qwen/qwen4-35b-a3b",
                response_text="Project A brief",
                last_cost_usd=0.0012,
            )
            self.assertIsNone(db.get_scan_cache(k_b))
            hit = db.get_scan_cache(k_a)
            self.assertIsNotNone(hit)
            assert hit is not None
            self.assertEqual(hit["response_text"], "Project A brief")

    def test_spend_ledger_aggregation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = WorkerDB(Path(tmp) / "worker.db")
            db.record_spend(
                project_id="proj-a",
                endpoint="/api/v1/scan",
                tier="scout",
                model="qwen/qwen4-35b-a3b",
                prompt_tokens=1000,
                completion_tokens=200,
                total_tokens=1200,
                cost_usd=0.0015,
            )
            db.record_spend(
                project_id="proj-a",
                endpoint="/api/v1/scan",
                tier="scout",
                model="qwen/qwen4-35b-a3b",
                cost_usd=0.0,
                cache_hit=True,
                saved_usd=0.0015,
            )
            db.record_spend(
                project_id="proj-b",
                endpoint="/api/v1/draft",
                tier="coder",
                model="deepseek/deepseek-v4.1-flash-1017",
                prompt_tokens=800,
                completion_tokens=600,
                total_tokens=1400,
                cost_usd=0.0025,
            )

            all_summary = db.get_spend_summary(days=30)
            self.assertEqual(all_summary["totals"]["total_calls"], 3)
            self.assertEqual(all_summary["totals"]["cache_hits"], 1)
            self.assertAlmostEqual(all_summary["totals"]["total_cost_usd"], 0.004, places=6)
            self.assertAlmostEqual(all_summary["totals"]["estimated_saved_usd"], 0.0015, places=6)

            proj_a = db.get_spend_summary(days=30, project_id="proj-a")
            self.assertEqual(len(proj_a["by_project"]), 1)
            self.assertAlmostEqual(proj_a["totals"]["total_cost_usd"], 0.0015, places=6)


class TestStaging(unittest.TestCase):
    def test_fence_strip_and_diff(self) -> None:
        raw = "```python\ndef add(a, b):\n    return a + b\n```\n"
        cleaned = extract_file_content(raw)
        self.assertEqual(cleaned, "def add(a, b):\n    return a + b\n")

        diff_text, stats = compute_unified_diff("def add(a, b):\n    return a\n", cleaned, "math.py")
        self.assertEqual(stats["added"], 1)
        self.assertEqual(stats["removed"], 1)
        self.assertIn("+    return a + b", diff_text)

    def test_staging_store_isolation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StagingStore(tmp)
            job_dir = store.write_stage_files(
                project_id="alpha",
                job_id="abc123",
                file_path="src/app.py",
                staged_content="print(1)\n",
                diff_text="+print(1)",
                meta={"tier": "coder"},
            )
            self.assertTrue((job_dir / "staged.txt").exists())
            self.assertTrue((job_dir / "patch.diff").exists())
            self.assertTrue((job_dir / "meta.json").exists())


if __name__ == "__main__":
    unittest.main()
