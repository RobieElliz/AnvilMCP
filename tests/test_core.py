from __future__ import annotations

import sys
import tempfile
import unittest
from pathlib import Path

# Allow importing server/app and client modules without installing as packages
REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / "server"))
sys.path.insert(0, str(REPO_ROOT / "client"))

from app.db import WorkerDB, sha256_text  # noqa: E402
from app.providers import ProviderCallError, chat_completion, parse_model_ref, strip_think_tags  # noqa: E402
from app.security import is_secret_or_ignored_path, safe_join, sanitize_project_id  # noqa: E402
from app.staging import StagingStore, compute_unified_diff, extract_file_content  # noqa: E402
from anvil_mcp.server import _collect_local_files  # noqa: E402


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
            "package-lock.json",
            "uv.lock",
            "dist/bundle.min.js",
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

    def test_fence_strip_with_leading_chatter(self) -> None:
        raw_closed = "Here is the complete file:\n```html\n<html><body>hi</body></html>\n```\n"
        self.assertEqual(extract_file_content(raw_closed), "<html><body>hi</body></html>\n")

        raw_unclosed = "Sure, here it is:\n```python\nprint('hello')\n"
        self.assertEqual(extract_file_content(raw_unclosed), "print('hello')\n")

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


class TestCacheHygieneAndClientCollection(unittest.TestCase):
    def test_empty_response_rejected_and_clear_cache(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = WorkerDB(Path(tmp) / "worker.db")
            k = db.build_scan_cache_key("proj-x", "isolated", "h1", "p1", "qwen/qwen4-35b-a3b")
            db.put_scan_cache(
                cache_key=k,
                project_id="proj-x",
                scope_mode="isolated",
                content_hash="h1",
                prompt_hash="p1",
                model="qwen/qwen4-35b-a3b",
                response_text="   \n",
                last_cost_usd=0.001,
            )
            self.assertIsNone(db.get_scan_cache(k))

            db.put_scan_cache(
                cache_key=k,
                project_id="proj-x",
                scope_mode="isolated",
                content_hash="h1",
                prompt_hash="p1",
                model="qwen/qwen4-35b-a3b",
                response_text="Valid summary",
                last_cost_usd=0.001,
            )
            self.assertIsNotNone(db.get_scan_cache(k))
            deleted = db.clear_scan_cache("proj-x")
            self.assertEqual(deleted, 1)
            self.assertIsNone(db.get_scan_cache(k))

    def test_reasoning_tokens_recorded_in_spend_ledger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = WorkerDB(Path(tmp) / "worker.db")
            db.record_spend(
                project_id="proj-r",
                endpoint="/api/v1/scan",
                tier="scout",
                model="qwen/qwen4-35b-a3b",
                prompt_tokens=100,
                completion_tokens=200,
                reasoning_tokens=50,
                total_tokens=300,
                cost_usd=0.0002,
                finish_reason="stop",
            )
            summary = db.get_spend_summary(days=30, project_id="proj-r")
            self.assertEqual(summary["totals"]["reasoning_tokens"], 50)

    def test_client_exclude_globs_and_per_file_truncation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "app.py").write_text("print('ok')\n", encoding="utf-8")
            (root / "CHANGELOG.md").write_text("old changelog\n", encoding="utf-8")
            (root / "big.txt").write_text(
                "\n".join(f"line {i}: " + ("x" * 80) for i in range(200)),
                encoding="utf-8",
            )

            files, skipped = _collect_local_files(
                str(root),
                exclude_globs=["CHANGELOG.md"],
                max_file_bytes=2000,
            )
            paths = [f["path"] for f in files]
            self.assertIn("app.py", paths)
            self.assertNotIn("CHANGELOG.md", paths)
            self.assertIn("CHANGELOG.md", skipped)
            big_entry = next(f for f in files if f["path"] == "big.txt")
            self.assertIn("truncated", big_entry["content"])


class TestLocalAIProvidersAndWebUI(unittest.TestCase):
    def test_strip_think_tags_and_parse_model_ref(self) -> None:
        raw = "<think>internal chain of thought\nline 2</think>\n\nfinal answer"
        cleaned, stripped = strip_think_tags(raw)
        self.assertEqual(cleaned, "final answer")
        self.assertGreater(stripped, 10)

        self.assertEqual(parse_model_ref("ollama/qwen3:8b"), ("ollama", "qwen3:8b"))
        self.assertEqual(parse_model_ref("lmstudio/qwen2.5-coder"), ("lmstudio", "qwen2.5-coder"))
        self.assertEqual(parse_model_ref("openrouter/qwen/qwen4-35b-a3b"), ("openrouter", "qwen/qwen4-35b-a3b"))
        self.assertEqual(parse_model_ref("qwen/qwen4-35b-a3b"), ("openrouter", "qwen/qwen4-35b-a3b"))

    def test_local_only_blocks_openrouter_cloud(self) -> None:
        import asyncio

        providers = {
            "openrouter": {"type": "openrouter", "enabled": True, "base_url": "https://openrouter.ai/api/v1"},
            "ollama": {"type": "ollama", "enabled": False, "base_url": "http://127.0.0.1:11434/v1"},
        }
        with self.assertRaises(ProviderCallError) as ctx:
            asyncio.run(
                chat_completion(
                    messages=[{"role": "user", "content": "hi"}],
                    primary_model="openrouter/qwen/qwen4-35b-a3b",
                    fallback_models=[],
                    providers_cfg=providers,
                    local_only=True,
                )
            )
        self.assertIn("local_only=true", str(ctx.exception))

    def test_by_provider_spend_and_list_jobs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = WorkerDB(Path(tmp) / "worker.db")
            db.record_spend(
                project_id="proj-l",
                endpoint="/api/v1/scan",
                tier="local-scout",
                provider="ollama",
                model="qwen3:8b",
                total_tokens=500,
                cost_usd=0.0,
            )
            summary = db.get_spend_summary(days=30, project_id="proj-l")
            self.assertEqual(summary["by_provider"][0]["provider"], "ollama")
            self.assertEqual(summary["by_provider"][0]["cost_usd"], 0.0)

            db.save_staged_job(
                job_id="job123",
                project_id="proj-l",
                target="local",
                file_path="a.py",
                base_sha256="abc",
                staged_content="x=1\n",
                diff_text="+x=1",
                status="staged",
                tier="coder",
                model="qwen2.5-coder",
                cost_usd=0.0,
            )
            jobs = db.list_staged_jobs(limit=10, project_id="proj-l")
            self.assertEqual(len(jobs), 1)
            self.assertEqual(jobs[0]["job_id"], "job123")

    def test_web_ui_exists(self) -> None:
        html_path = REPO_ROOT / "server" / "app" / "static" / "index.html"
        self.assertTrue(html_path.exists())
        text = html_path.read_text(encoding="utf-8")
        self.assertIn("AnvilMCP", text)
        self.assertIn("/api/v1/spend", text)
        self.assertIn("/api/v1/config/tier/", text)

    def test_config_models_validation_and_bootstrap(self) -> None:
        import os
        from pydantic import ValidationError

        with tempfile.TemporaryDirectory() as tmp:
            os.environ.setdefault("WORKER_CONFIG_DIR", str(Path(tmp) / "cfg"))
            os.environ.setdefault("WORKER_DATA_DIR", str(Path(tmp) / "data"))
            from app.main import ProviderConfigUpdate, RuntimeConfig, TierConfigUpdate

        ok_tier = TierConfigUpdate(primary="qwen/qwen4-35b-a3b", max_tokens=12288, temperature=0.1, reasoning={"effort": "low"})
        self.assertEqual(ok_tier.max_tokens, 12288)
        with self.assertRaises(ValidationError):
            TierConfigUpdate(primary="x", temperature=5.0)
        with self.assertRaises(ValidationError):
            TierConfigUpdate(primary="x", reasoning={"effort": "invalid"})
        with self.assertRaises(ValidationError):
            ProviderConfigUpdate(type="ollama", base_url="ftp://bad")

        with tempfile.TemporaryDirectory() as tmp:
            cdir = Path(tmp)
            (cdir / "models.example.yaml").write_text(
                "tiers:\n  scout:\n    primary: qwen/qwen4-35b-a3b\n",
                encoding="utf-8",
            )
            rc = RuntimeConfig(cdir)
            self.assertTrue((cdir / "models.yaml").exists())
            self.assertIn("scout", rc.models)

    def test_setup_wizard_non_interactive_json(self) -> None:
        import json
        import subprocess

        with tempfile.TemporaryDirectory() as tmp:
            env_out = Path(tmp) / "server" / ".env"
            proc = subprocess.run(
                [
                    sys.executable,
                    str(REPO_ROOT / "scripts" / "setup.py"),
                    "--non-interactive",
                    "--mode",
                    "hybrid",
                    "--ollama-url",
                    "http://localhost:11434/v1",
                    "--env-path",
                    str(env_out),
                    "--force",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=True,
            )
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["openrouter_placeholder"])
            self.assertTrue(env_out.exists())
            env_text = env_out.read_text(encoding="utf-8")
            self.assertIn("OLLAMA_BASE_URL=http://localhost:11434/v1", env_text)
            self.assertIn("ANVIL_API_TOKEN=", env_text)


class TestAgenticToolkitSecurity(unittest.TestCase):
    def test_ssrf_guard_blocks_private_and_tailscale(self) -> None:
        from anvil_mcp.agent_tools import is_safe_public_url

        blocked = [
            "http://127.0.0.1:8787/health",
            "http://localhost:8080/",
            "http://192.168.1.50/admin",
            "http://10.0.0.1/",
            "http://100.64.0.10:8787/",
            "http://169.254.169.254/latest/meta-data/",
            "file:///etc/passwd",
        ]
        for url in blocked:
            ok, _ = is_safe_public_url(url)
            self.assertFalse(ok, f"Expected SSRF guard to block: {url}")

        ok_pub, _ = is_safe_public_url("https://1.1.1.1/")
        self.assertTrue(ok_pub)

    def test_shell_run_allowlist_and_injection_guard(self) -> None:
        import json
        from anvil_mcp.agent_tools import shell_run

        with tempfile.TemporaryDirectory() as tmp:
            res_empty = json.loads(shell_run(tmp, "python --version", allowed_commands=[]))
            self.assertIn("error", res_empty)

            res_inj = json.loads(shell_run(tmp, "python --version && echo pwned", allowed_commands=["python"]))
            self.assertIn("error", res_inj)

            res_unlisted = json.loads(shell_run(tmp, "whoami", allowed_commands=["python"]))
            self.assertIn("error", res_unlisted)

            res_ok = json.loads(shell_run(tmp, f"{sys.executable} --version", allowed_commands=[sys.executable]))
            self.assertEqual(res_ok["returncode"], 0)

    def test_sandboxed_fs_tools_and_staging(self) -> None:
        import json
        from anvil_mcp.agent_tools import fs_list, fs_read, fs_search, fs_stage_write

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".env").write_text("SECRET=123\n", encoding="utf-8")
            (root / "hello.py").write_text("def greet():\n    return 'hi'\n", encoding="utf-8")

            listed = json.loads(fs_list(tmp))
            self.assertIn("hello.py", listed["entries"])
            self.assertNotIn(".env", listed["entries"])

            searched = json.loads(fs_search(tmp, "greet"))
            self.assertEqual(searched["count"], 1)

            blocked_read = json.loads(fs_read(tmp, ".env"))
            self.assertIn("error", blocked_read)

            staged = fs_stage_write(tmp, "test-proj", "hello.py", "def greet():\n    return 'hello'\n")
            self.assertEqual(staged["lint_status"], "py_compile: ok")
            # Live file untouched
            self.assertIn("'hi'", (root / "hello.py").read_text(encoding="utf-8"))

    def test_self_recursion_mcp_blocked(self) -> None:
        import asyncio
        import json
        from anvil_mcp.downstream import DownstreamMCPHub, list_downstream_servers

        with tempfile.TemporaryDirectory() as tmp:
            cfg = Path(tmp) / "mcp_config.json"
            cfg.write_text(
                json.dumps(
                    {
                        "mcpServers": {
                            "pve-worker": {"command": "python", "args": []},
                            "anvil-mcp": {"command": "anvil-mcp", "args": []},
                            "other-tool": {"url": "http://127.0.0.1:9999/mcp"},
                        }
                    }
                ),
                encoding="utf-8",
            )
            listed = [s["name"] for s in list_downstream_servers(cfg)]
            self.assertEqual(listed, ["other-tool"])

            async def _try_hub() -> list[str]:
                async with DownstreamMCPHub(["pve-worker", "anvil-mcp"], config_path=cfg) as hub:
                    return hub.connection_errors

            errs = asyncio.run(_try_hub())
            self.assertEqual(len(errs), 2)
            self.assertTrue(all("self-recursion" in e for e in errs))

    def test_forge_stall_detector(self) -> None:
        from anvil_mcp.forge_runner import StallDetector

        detector = StallDetector(repeat_threshold=3, max_consecutive_errors=3)
        tc = [{"function": {"name": "fs_read", "arguments": '{"path": "a.py"}'}}]
        tr_ok = [{"step": 1, "tool": "fs_read", "ok": True}]
        self.assertIsNone(detector.record_step(tc, tr_ok))
        self.assertIsNone(detector.record_step(tc, tr_ok))
        reason = detector.record_step(tc, tr_ok)
        self.assertIsNotNone(reason)
        self.assertIn("Loop detected", reason)

        detector.reset()
        tr_err = [{"step": 1, "tool": "shell_exec", "ok": False}]
        self.assertIsNone(detector.record_step([{"function": {"name": "shell_exec", "arguments": '{"command": "x"}'}}], tr_err))
        self.assertIsNone(detector.record_step([{"function": {"name": "shell_exec", "arguments": '{"command": "y"}'}}], tr_err))
        err_reason = detector.record_step([{"function": {"name": "shell_exec", "arguments": '{"command": "z"}'}}], tr_err)
        self.assertIsNotNone(err_reason)
        self.assertIn("consecutive steps", err_reason)

    def test_forge_context_compaction(self) -> None:
        from anvil_mcp.forge_runner import compact_messages

        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "original task"},
        ]
        for i in range(12):
            messages.append({"role": "assistant", "content": f"thinking {i} " + ("x" * 200)})
            messages.append({"role": "user", "content": f"obs {i} " + ("y" * 200)})

        compacted = compact_messages(messages, max_chars=1500, keep_recent=4)
        self.assertEqual(compacted[0]["content"], "sys")
        self.assertEqual(compacted[1]["content"], "original task")
        self.assertIn("COMPACTED HISTORY", compacted[2]["content"])
        self.assertLess(len(compacted), len(messages))

    def test_forge_runs_db_upsert_and_list(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db = WorkerDB(Path(tmp) / "worker.db")
            db.upsert_forge_run(
                run_id="forge_abc123",
                project_id="proj-alpha",
                tier="forge",
                status="running",
                step_count=4,
                cost_usd=0.0123,
                tokens=4200,
                soft_budget_usd=0.25,
                current_phase="executing",
                last_action="step 4: fs_read",
            )
            db.upsert_forge_run(
                run_id="forge_abc123",
                project_id="proj-alpha",
                tier="forge",
                status="completed",
                step_count=9,
                cost_usd=0.025,
                tokens=9800,
                soft_budget_usd=0.25,
                current_phase="completed",
                last_action="completed in 9 steps",
                summary="All done",
            )
            runs = db.list_forge_runs(project_id="proj-alpha")
            self.assertEqual(len(runs), 1)
            self.assertEqual(runs[0]["status"], "completed")
            self.assertEqual(runs[0]["step_count"], 9)
            self.assertEqual(runs[0]["summary"], "All done")

    def test_forge_read_staged_and_exports(self) -> None:
        import json
        from anvil_mcp.agent_tools import fs_read_staged, fs_stage_write

        with tempfile.TemporaryDirectory() as tmp:
            staged_jobs: list[dict] = []
            res = fs_stage_write(
                tmp,
                "proj-x",
                "mod.py",
                "MAX_ITEMS = 10\n\ndef compute_total(x):\n    return x + 1\n",
            )
            self.assertIn("MAX_ITEMS", res["exports"])
            self.assertIn("compute_total", res["exports"])
            staged_jobs.append({"job_id": res["job_id"], "rel_path": res["rel_path"], "lint_status": res["lint_status"], "exports": res["exports"]})

            read_back = json.loads(fs_read_staged(tmp, "proj-x", "mod.py", staged_jobs))
            self.assertEqual(read_back["job_id"], res["job_id"])
            self.assertIn("compute_total", read_back["content"])

    def test_forge_direct_write_and_dev_shell_profile(self) -> None:
        import json
        import sys
        from anvil_mcp.agent_tools import fs_direct_write, shell_run

        with tempfile.TemporaryDirectory() as tmp:
            with self.assertRaises(ValueError):
                fs_direct_write(tmp, ".env", "SECRET=nope\n")

            res = fs_direct_write(tmp, "app.py", "def ok():\n    return 42\n")
            self.assertEqual(res["mode"], "direct")
            self.assertEqual(res["lint_status"], "py_compile: ok")
            self.assertIn("ok", res["exports"])
            self.assertTrue((Path(tmp) / "app.py").is_file())

            blocked = json.loads(shell_run(tmp, "rm -rf /", allowed_commands=[], shell_profile="dev"))
            self.assertIn("error", blocked)

            chained = json.loads(
                shell_run(
                    tmp,
                    f"{sys.executable} -m py_compile app.py && {sys.executable} --version",
                    allowed_commands=[sys.executable],
                    shell_profile="dev",
                )
            )
            self.assertEqual(chained["returncode"], 0)
            self.assertIn("Python", chained["stdout"])

    def test_forge_stall_detector_same_file_rewrite(self) -> None:
        from anvil_mcp.forge_runner import StallDetector

        detector = StallDetector(max_same_file_writes=3)
        for i in range(2):
            tc = [{"function": {"name": "fs_stage_write", "arguments": f'{{"rel_path": "x.py", "content": "v{i}"}}'}}]
            self.assertIsNone(detector.record_step(tc, [{"step": i + 1, "tool": "fs_stage_write", "ok": True}]))
        tc3 = [{"function": {"name": "fs_stage_write", "arguments": '{"rel_path": "x.py", "content": "v2"}'}}]
        reason = detector.record_step(tc3, [{"step": 3, "tool": "fs_stage_write", "ok": True}])
        self.assertIsNotNone(reason)
        self.assertIn("Rewrite loop detected", reason)

    def test_forge_compaction_preserves_file_manifest(self) -> None:
        from anvil_mcp.forge_runner import compact_messages

        messages = [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "task"},
        ]
        for i in range(12):
            messages.append({"role": "assistant", "content": f"step {i} " + ("a" * 200)})
            messages.append({"role": "user", "content": f"obs {i} " + ("b" * 200)})

        manifest = [
            {"rel_path": "pkg/store.py", "job_id": "job123", "lint_status": "py_compile: ok", "exports": ["DRY", "watchdog_touch"]}
        ]
        compacted = compact_messages(messages, max_chars=1500, keep_recent=4, file_manifest=manifest)
        self.assertIn("FILES MANIFEST", compacted[2]["content"])
        self.assertIn("pkg/store.py", compacted[2]["content"])
        self.assertIn("watchdog_touch", compacted[2]["content"])


class TestMcpToolAnnotations(unittest.TestCase):
    def test_all_mcp_tools_declare_boolean_hints(self) -> None:
        import asyncio
        from anvil_mcp import server

        expected = {
            "worker_status": (True, False, True, True),
            "worker_spend": (True, False, True, True),
            "worker_scan": (False, False, False, True),
            "worker_compare_projects": (False, False, False, True),
            "worker_draft": (False, False, False, True),
            "worker_batch_draft": (False, False, False, True),
            "worker_revise": (False, False, False, True),
            "worker_apply_staged": (False, True, False, True),
            "worker_ask": (False, False, False, True),
            "worker_configure": (False, True, False, True),
            "worker_list_capabilities": (True, False, True, False),
            "worker_run_agent": (False, True, False, True),
            "worker_forge_start": (False, True, False, True),
            "worker_forge_wait": (True, False, True, True),
            "worker_forge_status": (True, False, True, True),
            "worker_forge_steer": (False, False, False, True),
            "worker_forge_stop": (False, True, True, True),
        }

        tools = asyncio.run(server.mcp.list_tools())
        by_name = {tool.name: tool for tool in tools}
        self.assertEqual(set(by_name), set(expected))

        for name, hints in expected.items():
            with self.subTest(tool=name):
                annotations = by_name[name].annotations
                self.assertIsNotNone(annotations, f"{name} is missing annotations")
                # Dump by alias so this works with both the v1 camelCase attributes
                # and the v2 snake_case Python fields (wire format always uses the hints).
                data = annotations.model_dump(by_alias=True)
                for key in ("readOnlyHint", "destructiveHint", "idempotentHint", "openWorldHint"):
                    self.assertIn(key, data, f"{name} is missing {key}")
                    self.assertIsInstance(data[key], bool, f"{name}.{key} must be a boolean")
                actual = (
                    data["readOnlyHint"],
                    data["destructiveHint"],
                    data["idempotentHint"],
                    data["openWorldHint"],
                )
                self.assertEqual(actual, hints)


if __name__ == "__main__":
    unittest.main()
