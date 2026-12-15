"""Background autonomous Forge subagent runner for AnvilMCP.

Runs an unlocked-step agent loop inside an asyncio.Task with:
- StallDetector (loop / consecutive-error / no-progress watchdog)
- Soft budget checkpoint (pauses in `needs_guidance` instead of burning unbounded credits)
- Context compaction (keeps 1M-context runs lean and cheap)
- Live heartbeat reporting to the AnvilMCP server (`POST /api/v1/runs/{run_id}`)
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Awaitable, Callable

try:
    from . import agent_tools, downstream
except ImportError:
    import agent_tools  # type: ignore[no-redef]
    import downstream  # type: ignore[no-redef]


RequestFn = Callable[..., Awaitable[tuple[str, dict[str, Any]]]]

FORGE_SYSTEM_PROMPT = """You are Anvil Forge, an autonomous long-horizon subagent running on behalf of a primary coding agent.
You have NO artificial step limit, so work methodically and thoroughly:
1. Follow the provided plan and success criteria carefully.
2. Read the relevant files before proposing edits.
3. In staged mode, use `fs_stage_write` (never overwrite live files) and `fs_read_staged` to inspect your own staged files. In dev mode (`fs_direct_write` + `shell_run`), write directly inside `project_root` and run tests/linters to verify cross-module imports and behavior before finishing.
4. Do NOT rewrite already-completed files repeatedly unless fixing a specific bug or test failure. Keep your reasoning concise and action-oriented.
5. If you are genuinely blocked or need a design decision, explain the exact blocker in your final response without calling more tools.
6. When all objectives are complete and verified, return a clear summary of findings, written/staged changes, and verification results."""


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


class StallDetector:
    """Detects infinite loops, consecutive tool failures, and zero-progress streaks."""

    def __init__(
        self,
        *,
        repeat_window: int = 6,
        repeat_threshold: int = 3,
        max_consecutive_errors: int = 4,
        max_no_progress_steps: int = 10,
        max_empty_responses: int = 2,
        max_same_file_writes: int = 3,
    ) -> None:
        self.repeat_window = repeat_window
        self.repeat_threshold = repeat_threshold
        self.max_consecutive_errors = max_consecutive_errors
        self.max_no_progress_steps = max_no_progress_steps
        self.max_empty_responses = max_empty_responses
        self.max_same_file_writes = max_same_file_writes
        self.recent_sigs: deque[str] = deque(maxlen=repeat_window)
        self.file_write_counts: dict[str, int] = {}
        self.consecutive_errors = 0
        self.no_progress_steps = 0
        self.empty_responses = 0

    def reset(self) -> None:
        self.recent_sigs.clear()
        self.file_write_counts.clear()
        self.consecutive_errors = 0
        self.no_progress_steps = 0
        self.empty_responses = 0

    def record_empty_response(self) -> str | None:
        self.empty_responses += 1
        if self.empty_responses >= self.max_empty_responses:
            return f"Model returned {self.empty_responses} consecutive empty responses."
        return None

    def record_step(self, tool_calls: list[dict[str, Any]], trace_items: list[dict[str, Any]]) -> str | None:
        self.empty_responses = 0
        if not tool_calls:
            return None

        all_failed = bool(trace_items) and all(not item.get("ok", True) for item in trace_items)
        if all_failed:
            self.consecutive_errors += 1
        else:
            self.consecutive_errors = 0

        if self.consecutive_errors >= self.max_consecutive_errors:
            return f"{self.consecutive_errors} consecutive steps had all tool calls fail."

        made_progress = False
        for tc in tool_calls:
            fn = tc.get("function") or {}
            name = str(fn.get("name") or "")
            raw_args = str(fn.get("arguments") or "{}")
            sig_hash = hashlib.sha1(f"{name}:{raw_args}".encode("utf-8", errors="ignore")).hexdigest()[:12]
            sig = f"{name}#{sig_hash}"
            self.recent_sigs.append(sig)
            if name in {"fs_stage_write", "fs_direct_write"}:
                try:
                    parsed = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                    rel_path = str(parsed.get("rel_path") or "").strip()
                except Exception:
                    rel_path = ""
                if rel_path:
                    self.file_write_counts[rel_path] = self.file_write_counts.get(rel_path, 0) + 1
                    if self.file_write_counts[rel_path] >= self.max_same_file_writes:
                        return (
                            f"Rewrite loop detected: '{rel_path}' written {self.file_write_counts[rel_path]} times. "
                            "Inspect existing code or ask for guidance."
                        )
            if name in {"fs_stage_write", "fs_direct_write", "fs_read", "fs_read_staged", "fs_search", "fs_list", "shell_run"}:
                if any(item.get("tool") == name and item.get("ok", True) for item in trace_items):
                    made_progress = True

        # Check for repeated identical tool calls in recent window
        counts: dict[str, int] = {}
        for sig in self.recent_sigs:
            counts[sig] = counts.get(sig, 0) + 1
            if counts[sig] >= self.repeat_threshold:
                tool_name = sig.split("#", 1)[0]
                return f"Loop detected: identical '{tool_name}' call repeated {counts[sig]} times in last {len(self.recent_sigs)} calls."

        if made_progress:
            self.no_progress_steps = 0
        else:
            self.no_progress_steps += 1
            if self.no_progress_steps >= self.max_no_progress_steps:
                return f"No forward progress across {self.no_progress_steps} consecutive steps."

        return None


def compact_messages(
    messages: list[dict[str, Any]],
    *,
    max_chars: int = 500_000,
    keep_recent: int = 8,
    file_manifest: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Compact older middle conversation turns when total serialized size exceeds max_chars."""
    if len(messages) <= keep_recent + 2:
        return messages

    serialized_len = sum(len(json.dumps(m, ensure_ascii=False)) for m in messages)
    if serialized_len <= max_chars:
        return messages

    head = messages[:2]
    # Find a safe cut index so we never orphan a 'tool' message from its preceding 'assistant' tool_calls
    cut_idx = max(2, len(messages) - keep_recent)
    while cut_idx > 2 and messages[cut_idx].get("role") == "tool":
        cut_idx -= 1
    if cut_idx <= 2:
        return messages

    middle = messages[2:cut_idx]
    tail = messages[cut_idx:]

    tools_seen: list[str] = []
    notes: list[str] = []
    for msg in middle:
        role = msg.get("role")
        if role == "assistant" and msg.get("tool_calls"):
            for tc in msg["tool_calls"]:
                tname = (tc.get("function") or {}).get("name")
                if tname and tname not in tools_seen:
                    tools_seen.append(tname)
        elif role == "assistant" and msg.get("content"):
            snippet = re.sub(r"\s+", " ", str(msg["content"])).strip()[:220]
            if snippet:
                notes.append(f"- Assistant: {snippet}")
        elif role == "user" and msg.get("content"):
            snippet = re.sub(r"\s+", " ", str(msg["content"])).strip()[:180]
            if snippet:
                notes.append(f"- Steering/User: {snippet}")

    summary_lines = [
        f"[COMPACTED HISTORY: {len(middle)} earlier messages summarized to save context & cost]",
        f"Tools invoked earlier: {', '.join(tools_seen) if tools_seen else 'none'}",
    ]
    if file_manifest:
        dedup: dict[str, dict[str, Any]] = {}
        for item in file_manifest:
            rp = str(item.get("rel_path") or "")
            if rp:
                dedup[rp] = item
        if dedup:
            summary_lines.append("[FILES MANIFEST — already written/staged; do NOT rewrite unless fixing a bug]:")
            for rp, item in dedup.items():
                tag = f"job_id={item['job_id']}" if item.get("job_id") else "mode=direct"
                lint = item.get("lint_status") or ""
                exports = item.get("exports") or []
                exp_str = f" exports={','.join(exports[:15])}" if exports else ""
                summary_lines.append(f"- {rp} ({tag}, {lint}){exp_str}")
    if notes:
        summary_lines.append("Key earlier milestones:")
        summary_lines.extend(notes[-12:])

    compacted_msg = {"role": "user", "content": "\n".join(summary_lines)}
    return head + [compacted_msg] + tail


@dataclass
class ForgeRunState:
    run_id: str
    project_id: str
    project_root: str
    tier: str
    task: str
    plan_context: str = ""
    status: str = "queued"
    step_count: int = 0
    tokens: int = 0
    cost_usd: float = 0.0
    soft_budget_usd: float = 0.25
    current_phase: str = "initializing"
    last_action: str = ""
    block_reason: str = ""
    summary: str = ""
    model: str = ""
    active_route: str = ""
    trust_level: str = "safe"
    staged_jobs: list[dict[str, Any]] = field(default_factory=list)
    written_files: list[dict[str, Any]] = field(default_factory=list)
    trace: list[dict[str, Any]] = field(default_factory=list)
    downstream_errors: list[str] = field(default_factory=list)
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    stop_requested: bool = False
    steer_queue: asyncio.Queue[str] = field(default_factory=asyncio.Queue)
    wake_event: asyncio.Event = field(default_factory=asyncio.Event)
    done_or_paused_event: asyncio.Event = field(default_factory=asyncio.Event)
    task_handle: asyncio.Task[Any] | None = None

    def to_dict(self, *, include_trace: bool = True) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "run_id": self.run_id,
            "project_id": self.project_id,
            "tier": self.tier,
            "trust_level": self.trust_level,
            "model": self.model,
            "active_route": self.active_route,
            "status": self.status,
            "step_count": self.step_count,
            "tokens": self.tokens,
            "cost_usd": round(self.cost_usd, 6),
            "soft_budget_usd": self.soft_budget_usd,
            "current_phase": self.current_phase,
            "last_action": self.last_action,
            "block_reason": self.block_reason,
            "summary": self.summary,
            "staged_jobs": self.staged_jobs,
            "written_files": self.written_files,
            "created_at": self.created_at,
            "updated_at": self.updated_at,
        }
        if include_trace:
            payload["recent_trace"] = self.trace[-15:]
        if self.downstream_errors:
            payload["downstream_errors"] = self.downstream_errors
        return payload


class ForgeManager:
    """Manages concurrent background Anvil Forge runs."""

    def __init__(self, request_fn: RequestFn) -> None:
        self._request = request_fn
        self.runs: dict[str, ForgeRunState] = {}

    async def start_run(
        self,
        *,
        project_id: str,
        project_root: str,
        task: str,
        plan_context: str = "",
        tier: str = "forge",
        soft_budget_usd: float = 0.25,
        trust_level: str = "safe",
        write_mode: str = "",
        shell_profile: str = "",
        enable_fs: bool = True,
        enable_staging: bool = True,
        enable_shell: bool = False,
        enable_web: bool = False,
        allowed_commands: list[str] | None = None,
        mcp_servers: list[str] | None = None,
        allowed_mcp_tools: list[str] | None = None,
        skills: list[str] | None = None,
        max_context_chars: int = 500_000,
    ) -> dict[str, Any]:
        tl = (trust_level or "safe").strip().lower()
        if tl not in {"safe", "dev"}:
            raise ValueError("trust_level must be 'safe' or 'dev'.")

        wm = (write_mode or ("direct" if tl == "dev" else "staged")).strip().lower()
        sp = (shell_profile or ("dev" if tl == "dev" else "strict")).strip().lower()
        eff_direct = wm == "direct"
        eff_staging = enable_staging and not eff_direct
        eff_shell = True if tl == "dev" else enable_shell
        eff_web = True if tl == "dev" else enable_web
        eff_timeout = 120 if sp == "dev" else 30

        run_id = f"forge_{uuid.uuid4().hex[:10]}"
        state = ForgeRunState(
            run_id=run_id,
            project_id=project_id,
            project_root=project_root,
            tier=tier,
            task=task,
            plan_context=plan_context,
            soft_budget_usd=float(soft_budget_usd),
            trust_level=tl,
        )
        self.runs[run_id] = state
        await self._post_heartbeat(state)

        state.task_handle = asyncio.create_task(
            self._run_loop(
                state,
                enable_fs=enable_fs,
                enable_staging=eff_staging,
                enable_direct_write=eff_direct,
                enable_shell=eff_shell,
                shell_profile=sp,
                shell_timeout=eff_timeout,
                enable_web=eff_web,
                allowed_commands=allowed_commands or [],
                mcp_servers=mcp_servers or [],
                allowed_mcp_tools=allowed_mcp_tools,
                skills=skills or [],
                max_context_chars=max_context_chars,
            )
        )
        return {
            "status": "started",
            "run_id": run_id,
            "project_id": project_id,
            "tier": tier,
            "trust_level": tl,
            "write_mode": wm,
            "shell_profile": sp,
            "soft_budget_usd": state.soft_budget_usd,
            "message": (
                "Anvil Forge started in background. Call `worker_forge_wait` to await completion/pause, "
                "`worker_forge_status` to poll, `worker_forge_steer` if it enters `needs_guidance`, or `worker_forge_stop` to cancel."
            ),
        }

    async def wait_for_run(self, run_id: str, timeout_seconds: int = 180) -> dict[str, Any]:
        rid = run_id.strip()
        state = self.runs.get(rid)
        if state is None:
            return await self.get_status(run_id=rid)
        if state.status in {"completed", "needs_guidance", "failed", "stopped"}:
            out = state.to_dict(include_trace=True)
            out["waited_seconds"] = 0.0
            out["timed_out"] = False
            return out

        t0 = time.monotonic()
        capped = max(5, min(int(timeout_seconds), 600))
        timed_out = False
        try:
            await asyncio.wait_for(state.done_or_paused_event.wait(), timeout=capped)
        except asyncio.TimeoutError:
            timed_out = True
        out = state.to_dict(include_trace=True)
        out["waited_seconds"] = round(time.monotonic() - t0, 2)
        out["timed_out"] = timed_out
        return out

    async def get_status(self, run_id: str = "", project_id: str = "") -> dict[str, Any]:
        if run_id.strip():
            rid = run_id.strip()
            if rid in self.runs:
                return self.runs[rid].to_dict(include_trace=True)
            # Fall back to server persisted runs
            route, data = await self._request("GET", "/api/v1/runs", params={"limit": 50}, timeout=15.0)
            for row in data.get("runs", []):
                if row.get("run_id") == rid:
                    row["active_route"] = route
                    return row
            raise ValueError(f"Forge run '{rid}' not found.")

        local_runs = [
            r.to_dict(include_trace=False)
            for r in self.runs.values()
            if not project_id or r.project_id == project_id
        ]
        if local_runs:
            return {"runs": sorted(local_runs, key=lambda x: x["updated_at"], reverse=True)}
        route, data = await self._request(
            "GET",
            "/api/v1/runs",
            params={"limit": 20, **({"project_id": project_id} if project_id else {})},
            timeout=15.0,
        )
        data["active_route"] = route
        return data

    async def steer_run(
        self,
        run_id: str,
        instruction: str,
        *,
        increase_budget_usd: float | None = None,
    ) -> dict[str, Any]:
        rid = run_id.strip()
        state = self.runs.get(rid)
        if state is None:
            raise ValueError(f"Active Forge run '{rid}' not found in this MCP session.")
        if state.status in {"completed", "failed", "stopped"}:
            raise ValueError(f"Forge run '{rid}' already finished with status '{state.status}'.")

        if increase_budget_usd is not None:
            state.soft_budget_usd = float(increase_budget_usd)
        elif "budget" in state.block_reason.lower() and state.soft_budget_usd > 0:
            state.soft_budget_usd = round(state.cost_usd + 0.25, 4)

        await state.steer_queue.put(instruction.strip())
        state.block_reason = ""
        if state.status == "needs_guidance":
            state.status = "running"
        state.done_or_paused_event.clear()
        state.updated_at = _now_iso()
        state.wake_event.set()
        await self._post_heartbeat(state)
        return {
            "status": "steered",
            "run_id": rid,
            "soft_budget_usd": state.soft_budget_usd,
            "run_status": state.status,
        }

    async def stop_run(self, run_id: str) -> dict[str, Any]:
        rid = run_id.strip()
        state = self.runs.get(rid)
        if state is None:
            raise ValueError(f"Active Forge run '{rid}' not found in this MCP session.")
        state.stop_requested = True
        state.status = "stopped"
        state.block_reason = "Stopped by user/primary agent."
        state.updated_at = _now_iso()
        state.done_or_paused_event.set()
        state.wake_event.set()
        if state.task_handle and not state.task_handle.done():
            state.task_handle.cancel()
        await self._post_heartbeat(state)
        return state.to_dict(include_trace=False)

    async def _post_heartbeat(self, state: ForgeRunState) -> None:
        state.updated_at = _now_iso()
        try:
            await self._request(
                "POST",
                f"/api/v1/runs/{state.run_id}",
                json_body={
                    "project_id": state.project_id,
                    "tier": state.tier,
                    "status": state.status,
                    "step_count": state.step_count,
                    "cost_usd": round(state.cost_usd, 6),
                    "tokens": state.tokens,
                    "soft_budget_usd": state.soft_budget_usd,
                    "current_phase": state.current_phase,
                    "last_action": state.last_action,
                    "block_reason": state.block_reason,
                    "summary": state.summary,
                },
                timeout=10.0,
            )
        except Exception:
            # Heartbeat failure must never crash the autonomous worker
            pass

    async def _pause_for_guidance(self, state: ForgeRunState, reason: str) -> bool:
        """Pause in `needs_guidance` until `worker_forge_steer` or `worker_forge_stop` arrives."""
        state.status = "needs_guidance"
        state.block_reason = reason
        state.wake_event.clear()
        state.done_or_paused_event.set()
        await self._post_heartbeat(state)

        while not state.stop_requested and state.steer_queue.empty():
            await state.wake_event.wait()
            state.wake_event.clear()

        return not state.stop_requested

    async def _run_loop(
        self,
        state: ForgeRunState,
        *,
        enable_fs: bool,
        enable_staging: bool,
        enable_direct_write: bool,
        enable_shell: bool,
        shell_profile: str,
        shell_timeout: int,
        enable_web: bool,
        allowed_commands: list[str],
        mcp_servers: list[str],
        allowed_mcp_tools: list[str] | None,
        skills: list[str],
        max_context_chars: int,
    ) -> None:
        state.status = "running"
        state.current_phase = "loading_tools"
        await self._post_heartbeat(state)

        builtin_tools = agent_tools.get_builtin_tool_schemas(
            enable_fs=enable_fs,
            enable_staging=enable_staging,
            enable_shell=enable_shell,
            enable_web=enable_web,
            enable_direct_write=enable_direct_write,
        )
        skill_text = agent_tools.load_skills(skills, project_root=state.project_root) if skills else ""
        system_prompt = FORGE_SYSTEM_PROMPT
        if skill_text:
            system_prompt += "\n\n## Loaded Domain Skills\n" + skill_text

        user_brief = f"Task:\n{state.task.strip()}"
        if state.plan_context.strip():
            user_brief += f"\n\nPlan & Constraints from Primary Agent:\n{state.plan_context.strip()}"

        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_brief},
        ]
        detector = StallDetector()
        root_path = Path(state.project_root).expanduser().resolve()

        try:
            async with downstream.DownstreamMCPHub(mcp_servers, allowed_tools=allowed_mcp_tools) as hub:
                state.downstream_errors = list(hub.connection_errors)
                all_tools = builtin_tools + hub.tool_schemas
                state.current_phase = "executing"
                await self._post_heartbeat(state)

                while not state.stop_requested:
                    # Drain any steering messages queued by primary agent/user
                    while not state.steer_queue.empty():
                        steering = state.steer_queue.get_nowait()
                        messages.append({"role": "user", "content": f"[STEERING FROM PRIMARY AGENT]: {steering}"})
                        detector.reset()

                    # Soft budget checkpoint
                    if state.soft_budget_usd > 0 and state.cost_usd >= state.soft_budget_usd:
                        resumed = await self._pause_for_guidance(
                            state,
                            f"Soft budget checkpoint reached (${state.cost_usd:.4f} >= ${state.soft_budget_usd:.2f}). "
                            "Call worker_forge_steer to continue/raise budget, or worker_forge_stop to finish.",
                        )
                        if not resumed:
                            break
                        while not state.steer_queue.empty():
                            steering = state.steer_queue.get_nowait()
                            messages.append({"role": "user", "content": f"[STEERING FROM PRIMARY AGENT]: {steering}"})
                            detector.reset()

                    messages = compact_messages(
                        messages,
                        max_chars=max_context_chars,
                        file_manifest=(state.written_files if state.written_files else state.staged_jobs),
                    )
                    state.step_count += 1
                    state.last_action = f"step {state.step_count}: calling {state.tier}"

                    route, step_resp = await self._request(
                        "POST",
                        "/api/v1/agent_step",
                        json_body={
                            "project_id": state.project_id,
                            "tier": state.tier,
                            "messages": messages,
                            "tools": all_tools,
                        },
                        timeout=180.0,
                    )
                    state.active_route = route
                    state.model = step_resp.get("model") or state.model
                    state.cost_usd += float(step_resp.get("cost_usd") or 0.0)
                    state.tokens += int(step_resp.get("tokens") or 0)

                    content = step_resp.get("content") or ""
                    tool_calls = step_resp.get("tool_calls") or []

                    assistant_msg: dict[str, Any] = {"role": "assistant", "content": content}
                    if tool_calls:
                        assistant_msg["tool_calls"] = tool_calls
                    messages.append(assistant_msg)

                    if not tool_calls:
                        if not content.strip():
                            empty_stall = detector.record_empty_response()
                            if empty_stall:
                                resumed = await self._pause_for_guidance(state, empty_stall)
                                if not resumed:
                                    break
                                continue
                            messages.append({"role": "user", "content": "Continue or summarize your findings."})
                            await self._post_heartbeat(state)
                            continue

                        state.status = "completed"
                        state.current_phase = "completed"
                        state.summary = content[:4000]
                        state.last_action = f"completed in {state.step_count} steps"
                        state.done_or_paused_event.set()
                        await self._post_heartbeat(state)
                        return

                    builtin_names = {t["function"]["name"] for t in builtin_tools}

                    async def _exec_one(tc: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
                        tc_id = tc.get("id") or f"call_{state.step_count}"
                        fn = tc.get("function") or {}
                        t_name = str(fn.get("name") or "")
                        raw_args = fn.get("arguments") or "{}"
                        try:
                            parsed_args = json.loads(raw_args) if isinstance(raw_args, str) else dict(raw_args)
                        except Exception:
                            parsed_args = {}

                        ok = True
                        try:
                            if t_name in builtin_names:
                                out = await agent_tools.execute_builtin_tool(
                                    t_name,
                                    parsed_args,
                                    project_root=root_path,
                                    project_id=state.project_id,
                                    allowed_commands=allowed_commands,
                                    staged_jobs=state.staged_jobs,
                                    shell_profile=shell_profile,
                                    shell_timeout=shell_timeout,
                                    written_files=state.written_files,
                                )
                            elif hub.has_tool(t_name):
                                out = await hub.call_tool(t_name, parsed_args)
                            else:
                                ok = False
                                out = json.dumps({"error": f"Unknown or disabled tool '{t_name}'"})
                        except Exception as exc:
                            ok = False
                            out = json.dumps({"error": str(exc)})

                        trace_item = {
                            "step": state.step_count,
                            "tool": t_name,
                            "args_summary": str(parsed_args)[:140],
                            "ok": ok and ('"error":' not in out[:120]),
                            "chars": len(out),
                        }
                        tool_msg = {
                            "role": "tool",
                            "tool_call_id": tc_id,
                            "name": t_name,
                            "content": out[:4000],
                        }
                        return tool_msg, trace_item

                    results = await asyncio.gather(*(_exec_one(tc) for tc in tool_calls))
                    step_traces: list[dict[str, Any]] = []
                    for tool_msg, trace_item in results:
                        messages.append(tool_msg)
                        state.trace.append(trace_item)
                        step_traces.append(trace_item)
                    if len(state.trace) > 100:
                        state.trace = state.trace[-100:]

                    tool_names_str = ", ".join(t["tool"] for t in step_traces)
                    state.last_action = f"step {state.step_count}: {tool_names_str[:120]}"

                    stall_reason = detector.record_step(tool_calls, step_traces)
                    if stall_reason:
                        resumed = await self._pause_for_guidance(state, stall_reason)
                        if not resumed:
                            break
                    else:
                        await self._post_heartbeat(state)

        except asyncio.CancelledError:
            state.status = "stopped"
            state.current_phase = "stopped"
            state.done_or_paused_event.set()
            await self._post_heartbeat(state)
        except Exception as exc:
            state.status = "failed"
            state.current_phase = "failed"
            state.block_reason = str(exc)[:1000]
            state.done_or_paused_event.set()
            await self._post_heartbeat(state)
