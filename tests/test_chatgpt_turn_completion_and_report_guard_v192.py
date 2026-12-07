"""
Isolated automated regression tests for ZeroHub v=192:
Preventing false mid-turn cutoffs and enforcing final report delivery for ChatGPT (`codex:*`)
and Claude (`claude-code:*`).

Covers all 6 mandatory scenarios:
1. No false `done` on post-commentary long reasoning (`360.0s` timeout for `@high`/`@xhigh`, `240.0s`
   for `@medium`/`@low`) and real timeout -> `Auto-Continue` via `thread/resume` -> file write + full
   report + cumulative `usage`.
2. Premature `turn/completed` on `agentMessage.phase == "commentary"`, promissory status text, or
   missing post-tool report automatically resumes in the same thread and stitches via `\\n\\n`.
3. Exhausted unfinished-turn resumes never emit silent `done`; emit Russian `type="error"` preserving
   `content`, `thinking`, `tool_calls`, `usage`, and `codex_thread_id`, and `main.py` stores
   `status="error"` eligible for `continue_turn`.
4. `turn/completed` with `status="incomplete"` or non-user `status="interrupted"` recovers via
   `Auto-Continue` (or Russian `type="error"` when exhausted), never silent `done` or user `cancelled`;
   explicit `run_state.cancelled == True` still returns `type="cancelled"` immediately.
5. Adaptive `Auto-Continue` resets `consecutive_auto_continues` on real progress
   (`completed_tools_in_proc > 0`), surviving 3+ stream drops on a long turn and emitting
   `tool_step` transitions `ACTIVE -> INTERRUPTED`.
6. Symmetric Claude Code fix: no 65s `watchdog_post_text` false `done` before `parser.result_seen`,
   `CLAUDE_HIGH_REASONING_IDLE_TIMEOUT_SEC = 300.0` for `@high`, plus zero false positives on normal
   answers, `?` clarifying questions, `</TASK_PROFILE>` plans, and empty lightweight mocks.

Runs 100% inside `tempfile.TemporaryDirectory()` — NEVER touches live `data/hub.db` or network.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable, Optional
from unittest.mock import AsyncMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

os.environ.update(
    CUDA_VISIBLE_DEVICES="",
    ORT_DISABLE_ALL_GPU="1",
    NVIDIA_VISIBLE_DEVICES="none",
    BROWSER="echo",
    CI="1",
)

from app import (
    agy_engine as agy,
    brain_reader,
    claude_engine as claude,
    codex_engine as codex,
    config,
    database as db,
    main,
    proxy_router,
)
from tests.test_chatgpt_codex_integration import (
    _make_auth_json_str,
    _unlink_test_junctions,
)


class _QueueStreamReader:
    """Async stdout/stderr mock supporting normal lines, real delays, hangs, and EOF."""

    def __init__(self, initial: Optional[list[Any]] = None) -> None:
        self._q: asyncio.Queue[Any] = asyncio.Queue()
        for item in initial or []:
            self._q.put_nowait(item)

    def push_bytes(self, data: bytes) -> None:
        self._q.put_nowait(data)

    def push_json(self, obj: dict[str, Any]) -> None:
        self._q.put_nowait((json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8"))

    def push_delay(self, seconds: float) -> None:
        self._q.put_nowait(("__DELAY__", float(seconds)))

    def push_hang(self) -> None:
        self._q.put_nowait(("__HANG__",))

    def push_eof(self) -> None:
        self._q.put_nowait(None)

    async def readline(self) -> bytes:
        while True:
            item = await self._q.get()
            if item is None:
                return b""
            if isinstance(item, tuple):
                tag = item[0]
                if tag == "__DELAY__":
                    await asyncio.sleep(item[1])
                    continue
                if tag == "__HANG__":
                    await asyncio.sleep(3600.0)
                    return b""
            return bytes(item)

    async def read(self, _n: int = -1) -> bytes:
        chunks: list[bytes] = []
        while not self._q.empty():
            item = self._q.get_nowait()
            if item is None:
                break
            if isinstance(item, bytes):
                chunks.append(item)
        return b"".join(chunks)


class _CallbackStdinWriter:
    """Async stdin mock dispatching each JSON-RPC line to `on_rpc` (or capturing Claude prompt)."""

    def __init__(
        self,
        proc: "_FakeRpcProcess",
        on_rpc: Optional[Callable[[dict[str, Any], "_FakeRpcProcess"], None]] = None,
    ) -> None:
        self._proc = proc
        self._on_rpc = on_rpc
        self._buf = b""
        self.raw_chunks: list[bytes] = []
        self.received_rpcs: list[dict[str, Any]] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.raw_chunks.append(bytes(data))
        if self._on_rpc is None:
            return
        self._buf += data
        while b"\n" in self._buf:
            raw_line, self._buf = self._buf.split(b"\n", 1)
            line = raw_line.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except Exception:
                continue
            if isinstance(msg, dict):
                self.received_rpcs.append(msg)
                self._on_rpc(msg, self._proc)

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    @property
    def text(self) -> str:
        return b"".join(self.raw_chunks).decode("utf-8", errors="replace")


class _FakeRpcProcess:
    _pid_seq = 71000

    def __init__(
        self,
        *,
        on_rpc: Optional[Callable[[dict[str, Any], "_FakeRpcProcess"], None]] = None,
        stdout_items: Optional[list[Any]] = None,
        stderr_bytes: bytes = b"",
    ) -> None:
        _FakeRpcProcess._pid_seq += 1
        self.pid = _FakeRpcProcess._pid_seq
        self.returncode: Optional[int] = None
        self.stdout = _QueueStreamReader(stdout_items)
        self.stderr = _QueueStreamReader([stderr_bytes] if stderr_bytes else [None])
        self.stdin = _CallbackStdinWriter(self, on_rpc=on_rpc)

    def push_json(self, obj: dict[str, Any]) -> None:
        self.stdout.push_json(obj)

    def push_delay(self, seconds: float) -> None:
        self.stdout.push_delay(seconds)

    def push_hang(self) -> None:
        self.stdout.push_hang()

    def finish(self, rc: int = 0) -> None:
        self.returncode = rc
        self.stdout.push_eof()

    def kill(self) -> None:
        self.returncode = -9
        self.stdout.push_eof()

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = 0
        return self.returncode


def _usage_notification(
    inp: int,
    out: int,
    *,
    cached: int = 0,
    reasoning: int = 0,
    ctx_win: int = 272_000,
) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "method": "thread/tokenUsage/updated",
        "params": {
            "tokenUsage": {
                "modelContextWindow": ctx_win,
                "last": {
                    "inputTokens": inp,
                    "cachedInputTokens": cached,
                    "outputTokens": out,
                    "reasoningOutputTokens": reasoning,
                    "totalTokens": inp + out,
                },
            }
        },
    }


def _rate_limits_reply(rid: Any) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": rid,
        "result": {
            "rateLimits": {
                "planType": "pro",
                "ordinaryUsageAllowed": True,
                "primary": {"usedPercent": 12.0, "windowDurationMins": 300, "resetsAt": 1900000000},
                "secondary": {"usedPercent": 24.0, "windowDurationMins": 10080, "resetsAt": 1900600000},
            }
        },
    }


class TestChatGPTTurnCompletionAndReportGuardV192(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._live_db = ROOT_DIR / "data" / "hub.db"
        self._live_stat_before = (
            (self._live_db.stat().st_mtime_ns, self._live_db.stat().st_size)
            if self._live_db.exists()
            else None
        )

        self._tmp = tempfile.TemporaryDirectory(
            prefix="hub_v192_codex_guard_", ignore_cleanup_errors=True
        )
        self.root = Path(self._tmp.name)
        self.stack = ExitStack()

        tmp_db = self.root / "hub_test.db"
        tmp_cli = self.root / "cli_homes"
        tmp_agy = tmp_cli / "admin" / ".gemini" / "antigravity-cli"
        tmp_proj = self.root / "projects_root"
        tmp_ws = self.root / "workspaces"
        tmp_sh = self.root / "shared_projects"
        tmp_up = self.root / "uploads"
        tmp_sbx = self.root / "chat_sandbox"
        tmp_users = self.root / "users"
        self.proj_dir = tmp_proj / "HdmiNvencProj"
        for d in (
            tmp_agy / "conversations",
            tmp_proj,
            self.proj_dir,
            tmp_ws,
            tmp_sh,
            tmp_up,
            tmp_sbx,
            tmp_users,
        ):
            d.mkdir(parents=True, exist_ok=True)

        attr_map = {
            "DB_PATH": tmp_db,
            "CLI_HOMES_DIR": tmp_cli,
            "AGY_CLI_DATA_DIR": tmp_agy,
            "PROJECTS_ROOT": tmp_proj,
            "USER_WORKSPACES_DIR": tmp_ws,
            "SHARED_PROJECTS_DIR": tmp_sh,
            "UPLOADS_DIR": tmp_up,
            "CHAT_SANDBOX_DIR": tmp_sbx,
            "USERS_ROOT_DIR": tmp_users,
        }
        for mod in (config, db, brain_reader, agy, claude, codex):
            for attr, val in attr_map.items():
                if hasattr(mod, attr):
                    self.stack.enter_context(patch.object(mod, attr, val))

        self.fake_codex_bin = self.root / "fake_codex.exe"
        self.fake_codex_bin.write_bytes(b"MZ")
        self.fake_claude_bin = self.root / "fake_claude.cmd"
        self.fake_claude_bin.write_text("@echo off\n", encoding="utf-8")

        self.stack.enter_context(patch.object(codex, "resolve_codex_bin", return_value=str(self.fake_codex_bin)))
        self.stack.enter_context(patch.object(codex, "_terminate_codex_proc_tree", new=AsyncMock()))
        self.stack.enter_context(patch.object(codex, "AUTO_CONTINUE_PAUSE_SEC", 0.005))
        self.stack.enter_context(patch.object(codex, "CAPACITY_RETRY_BACKOFF_SECS", (0.005, 0.005)))
        self.stack.enter_context(patch.object(claude, "resolve_claude_bin", return_value=str(self.fake_claude_bin)))
        self.stack.enter_context(patch.object(claude, "_terminate_proc_tree", new=AsyncMock()))
        self.stack.enter_context(patch.object(claude, "AUTO_CONTINUE_PAUSE_SEC", 0.005))
        self.stack.enter_context(patch.object(claude, "CAPACITY_RETRY_BACKOFF_SECS", (0.005, 0.005)))
        self.stack.enter_context(
            patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value=""))
        )
        self.stack.enter_context(
            patch.object(main, "_broadcast_chatgpt_state_to_user", AsyncMock())
        )
        self.stack.enter_context(
            patch.object(main, "_broadcast_claude_state_to_user", AsyncMock())
        )
        self.stack.enter_context(
            patch.object(main, "_refresh_and_broadcast_quotas", AsyncMock())
        )
        self.stack.enter_context(
            patch.object(
                main,
                "check_docker_status",
                AsyncMock(return_value={"installed": False, "sandbox_mcp_ready": False}),
            )
        )
        self.stack.enter_context(
            patch.object(
                config,
                "get_claude_cli_info",
                return_value={
                    "installed": True,
                    "path": str(self.fake_claude_bin),
                    "cli_js": "",
                    "node_bin": "",
                    "source": "bundled",
                    "version": "2.1.330",
                    "npm_available": True,
                },
            )
        )

        main.ACTIVE_TURN_TASKS.clear()
        main.CHAT_TURN_QUEUES.clear()
        main.CHAT_QUEUE_PAUSED.clear()
        main.COMPACTING_CHATS.clear()
        agy.ACTIVE_RUNS.clear()

        await db.init_db()
        self.admin = await db.get_user_by_id("admin")
        assert self.admin is not None

        self.chatgpt_acc = await db.upsert_user_chatgpt_account(
            "admin",
            raw_auth_json=_make_auth_json_str("sol_user@example.test", "acc_sol_v192", "pro"),
            chatgpt_account_id="acc_sol_v192",
            email="sol_user@example.test",
            label="Pro Main",
            plan_type="pro",
        )
        self.claude_acc = await db.upsert_user_claude_account(
            "admin",
            raw_credentials_json=json.dumps(
                {
                    "claudeAiOauth": {
                        "accessToken": "dummy-claude-oauth-v192",
                        "refreshToken": "dummy-claude-refresh-v192",
                    }
                }
            ),
            claude_account_id="cld_acc_v192",
            email="claude_v192@example.test",
            label="Claude Max",
        )

    async def asyncTearDown(self) -> None:
        tasks = list(main.ACTIVE_TURN_TASKS.values())
        for task in tasks:
            task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        main.ACTIVE_TURN_TASKS.clear()
        main.CHAT_TURN_QUEUES.clear()
        main.CHAT_QUEUE_PAUSED.clear()
        main.COMPACTING_CHATS.clear()
        agy.ACTIVE_RUNS.clear()

        await db.close_db_pool()
        self.stack.close()
        _unlink_test_junctions(self.root)
        self._tmp.cleanup()

        if (
            os.environ.get("HUB_ALLOW_EXTERNAL_LIVE_DB_ACTIVITY") != "1"
            and self._live_stat_before is not None
            and self._live_db.exists()
        ):
            stat_after = (
                self._live_db.stat().st_mtime_ns,
                self._live_db.stat().st_size,
            )
            self.assertEqual(
                self._live_stat_before,
                stat_after,
                "CRITICAL INVARIANT VIOLATION: live data/hub.db was touched!",
            )

    async def _run_codex(
        self,
        *,
        chat_id: str,
        model: str = "codex:gpt-6.2-sol@high",
        prompt: str = "Проведи аудит и запиши отчёт ТЗ №25.",
        kind: str = "project",
        access_mode: str = "full_access",
        codex_thread_id: str = "",
        initial_content: str = "",
        initial_tool_calls: Optional[list[dict[str, Any]]] = None,
    ) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        async for ev in codex.stream_codex_turn(
            chat_id=chat_id,
            kind=kind,
            project_name="HdmiNvencProj" if kind == "project" else "",
            model=model,
            access_mode=access_mode,
            prompt=prompt,
            attachments=[],
            codex_thread_id=codex_thread_id,
            codex_account_id="",
            history_messages=[],
            user=self.admin,
            resolved_project_dir=self.proj_dir if kind == "project" else None,
            initial_content=initial_content,
            initial_tool_calls=initial_tool_calls,
        ):
            events.append(ev)
        return events

    async def test_01_no_false_done_on_post_commentary_long_reasoning_and_timeout_auto_continues(self) -> None:
        """
        Exact reproduction of the screenshot cutoff incident:
        1) Verify `360.0s` idle timeout is used for `@high`/`@xhigh` (and `240.0s` for `@medium`)
           even after a long completed-looking commentary sentence ending with `.` (never 65s!).
        2) Verify real stdout timeout before `turn/completed` NEVER returns false `done`,
           instead resumes via `thread/resume`, writes `reports/hdmi_nvenc_architecture_codex.md`,
           and emits a single `done` with full report and cumulative `usage`.
        """
        self.assertEqual(codex.CODEX_STANDARD_IDLE_TIMEOUT_SEC, 240.0)
        self.assertEqual(codex.CODEX_HIGH_REASONING_IDLE_TIMEOUT_SEC, 360.0)
        self.assertEqual(codex.MAX_CODEX_CONSECUTIVE_AUTO_CONTINUES, 3)
        self.assertEqual(codex.MAX_CODEX_TOTAL_AUTO_CONTINUES, 10)
        self.assertEqual(codex.MAX_CODEX_UNFINISHED_TURN_RESUMES, 2)

        commentary_text = (
            "Выполнил все 36 диагностических проверок конвейера захвата HDMI и кодирования NVENC, "
            "сверил задержки буферов и профиль цвета. "
            "Собираю результаты в отчёт ТЗ №25. В план ТЗ №26 включу отдельную проверку "
            "стабильности при переключении частоты кадров."
        )
        self.assertTrue(
            agy.looks_like_completed_response(commentary_text),
            "Sanity check: old 65s heuristic would have misclassified this commentary as completed!",
        )

        # Part A: Verify exact timeout values passed to asyncio.wait_for (360s for @high, 240s for @medium)
        for model_id, expected_idle in (
            ("codex:gpt-6.2-sol@high", 360.0),
            ("codex:gpt-5.4@xhigh", 360.0),
            ("codex:gpt-5.4@medium", 240.0),
        ):
            seen_timeouts: list[float] = []
            orig_wait_for = codex.asyncio.wait_for

            async def _spy_wait_for(aw: Any, timeout: Optional[float] = None) -> Any:
                if timeout is not None:
                    seen_timeouts.append(float(timeout))
                return await orig_wait_for(aw, timeout=timeout)

            def _make_quick_proc(*_a: Any, **_kw: Any) -> _FakeRpcProcess:
                def _on_rpc(req: dict[str, Any], proc: _FakeRpcProcess) -> None:
                    rid = req.get("id")
                    m = req.get("method")
                    if m == "initialize":
                        proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {}})
                    elif m == "thread/start":
                        proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_to_chk"}}})
                    elif m == "turn/start":
                        proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": "turn_chk"}}})
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/agentMessage/delta",
                            "params": {"itemId": "m_done", "delta": "Отчёт полностью сформирован и проверен. Все 36 проверок пройдены без замечаний, артефакты проверены и готовы к сдаче в релиз без дополнительных доработок."},
                        })
                        proc.push_json({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": "turn_chk", "status": "completed"}}})
                    elif m == "account/rateLimits/read":
                        proc.push_json(_rate_limits_reply(rid))
                        proc.finish(0)
                return _FakeRpcProcess(on_rpc=_on_rpc)

            with (
                patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_make_quick_proc),
                patch.object(codex.asyncio, "wait_for", side_effect=_spy_wait_for),
            ):
                evts_chk = await self._run_codex(chat_id=f"chat_to_{expected_idle}", model=model_id)
            self.assertTrue(any(e.get("type") == "done" for e in evts_chk))
            self.assertIn(expected_idle, seen_timeouts)
            self.assertNotIn(65.0, seen_timeouts, f"Old 65s watchdog must never be used for {model_id}!")

        # Part B: Full incident reproduction with real timeout -> thread/resume -> file creation -> done
        report_rel = "reports/hdmi_nvenc_architecture_codex.md"
        report_abs = self.proj_dir / report_rel
        rpc_calls: list[dict[str, Any]] = []
        attempt_no = 0

        async def _spawn_incident(*_a: Any, **_kw: Any) -> _FakeRpcProcess:
            nonlocal attempt_no
            attempt_no += 1
            cur_attempt = attempt_no

            def _on_rpc(req: dict[str, Any], proc: _FakeRpcProcess) -> None:
                rid = req.get("id")
                m = req.get("method")
                params = req.get("params") or {}
                rpc_calls.append({"attempt": cur_attempt, "method": m, "params": params})
                if m == "initialize":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {}})
                elif m == "thread/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_sol_25"}}})
                elif m == "thread/resume":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": params.get("threadId") or "thr_sol_25"}}})
                elif m == "turn/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": f"turn_{cur_attempt}"}}})
                    if cur_attempt == 1:
                        # Tool step completes, then long commentary with period, then long silent reasoning (> timeout)
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/started",
                            "params": {"item": {"id": "cmd_36", "type": "commandExecution", "command": "pytest -q", "status": "inProgress"}},
                        })
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/completed",
                            "params": {"item": {"id": "cmd_36", "type": "commandExecution", "command": "pytest -q", "status": "completed", "exitCode": 0}},
                        })
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/agentMessage/delta",
                            "params": {"itemId": "msg_commentary_1", "delta": commentary_text},
                        })
                        proc.push_json(_usage_notification(120_617, 400, cached=98_000, reasoning=150))
                        # Stall before next tool / turn/completed -> triggers real asyncio.TimeoutError
                        proc.push_hang()
                    else:
                        # Resumed attempt creates the promised report file and emits the final report!
                        report_abs.parent.mkdir(parents=True, exist_ok=True)
                        report_abs.write_text("# Отчёт ТЗ №25: HDMI + NVENC\n\nВсе 36 проверок пройдены.\n", encoding="utf-8")
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/started",
                            "params": {"item": {"id": "fc_rep", "type": "fileChange", "status": "inProgress", "changes": [{"path": report_rel, "kind": "add"}]}},
                        })
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/completed",
                            "params": {"item": {"id": "fc_rep", "type": "fileChange", "status": "completed", "changes": [{"path": report_rel, "kind": "add"}]}},
                        })
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/agentMessage/delta",
                            "params": {
                                "itemId": "msg_final_2",
                                "delta": f"Итоговый отчёт ТЗ №25 записан в `{report_rel}`. Архитектура HDMI->NVENC подтверждена.",
                            },
                        })
                        proc.push_json(_usage_notification(122_400, 750, cached=115_000, reasoning=250))
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "turn/completed",
                            "params": {"turn": {"id": f"turn_{cur_attempt}", "status": "completed"}},
                        })
                elif m == "account/rateLimits/read":
                    proc.push_json(_rate_limits_reply(rid))
                    proc.finish(0)

            return _FakeRpcProcess(on_rpc=_on_rpc)

        with (
            patch.object(codex, "CODEX_HIGH_REASONING_IDLE_TIMEOUT_SEC", 0.05),
            patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_spawn_incident),
        ):
            evts = await self._run_codex(chat_id="chat_incident_25", model="codex:gpt-6.2-sol@high")

        self.assertEqual(attempt_no, 2, f"Expected 2 attempts (timeout -> thread/resume), got {attempt_no}")
        self.assertTrue(any(c["method"] == "thread/resume" and c["params"].get("threadId") == "thr_sol_25" for c in rpc_calls))
        ts_call = next(c for c in rpc_calls if c["method"] == "thread/start")
        self.assertIn("Дисциплина завершения хода", ts_call["params"].get("developerInstructions", ""))

        done_evts = [e for e in evts if e.get("type") == "done"]
        self.assertEqual(len(done_evts), 1, f"Expected single done event, got: {evts}")
        done = done_evts[0]
        self.assertIn("Собираю результаты в отчёт ТЗ №25", done["content"])
        self.assertIn(report_rel, done["content"])
        self.assertTrue(report_abs.is_file(), "Promised report file must exist on disk")
        self.assertEqual(done["codex_thread_id"], "thr_sol_25")

        # Verify cumulative usage across sub-attempts: fresh input_tokens, summed output & thinking tokens
        usage = done["usage"]
        self.assertEqual(usage["input_tokens"], 122_400)
        self.assertEqual(usage["context_input_tokens"], 122_400)
        self.assertEqual(usage["cache_read_tokens"], 115_000)
        self.assertEqual(usage["output_tokens"], 1150)  # 400 + 750
        self.assertEqual(usage["thinking_tokens"], 400)  # 150 + 250
        self.assertEqual(usage["provider"], "chatgpt_codex")

    async def test_02_premature_turn_completed_on_commentary_or_promissory_text_auto_finishes_report(self) -> None:
        """
        Premature `turn/completed` (`status="completed"`) on:
        A) `agentMessage.phase == "commentary"`,
        B) promissory status text ("Собираю результаты в отчёт ТЗ №25…"),
        C) post-tool silence (`not got_text_since_last_tool`)
        must auto-resume in the same `threadId`, stitch via `\\n\\n`, and return the full final report.
        """
        scenarios = [
            ("commentary_phase", "thr_p2_a"),
            ("promissory_text", "thr_p2_b"),
            ("no_post_tool_text", "thr_p2_c"),
        ]
        for mode, tid in scenarios:
            with self.subTest(mode=mode):
                calls: list[dict[str, Any]] = []
                attempt = 0

                async def _spawn(*_a: Any, **_kw: Any) -> _FakeRpcProcess:
                    nonlocal attempt
                    attempt += 1
                    cur = attempt

                    def _on_rpc(req: dict[str, Any], proc: _FakeRpcProcess) -> None:
                        rid = req.get("id")
                        m = req.get("method")
                        params = req.get("params") or {}
                        calls.append({"attempt": cur, "method": m, "params": params})
                        if m == "initialize":
                            proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {}})
                        elif m == "thread/start":
                            proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": tid}}})
                        elif m == "thread/resume":
                            proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": tid}}})
                        elif m == "turn/start":
                            proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": f"t_{cur}"}}})
                            if cur == 1:
                                if mode == "commentary_phase":
                                    proc.push_json({
                                        "jsonrpc": "2.0",
                                        "method": "item/started",
                                        "params": {"item": {"id": "cm_1", "type": "agentMessage", "phase": "commentary"}},
                                    })
                                    proc.push_json({
                                        "jsonrpc": "2.0",
                                        "method": "item/agentMessage/delta",
                                        "params": {"itemId": "cm_1", "delta": "Проверил все модули, готовлю итоговый вывод."},
                                    })
                                    proc.push_json({
                                        "jsonrpc": "2.0",
                                        "method": "item/completed",
                                        "params": {"item": {"id": "cm_1", "type": "agentMessage", "phase": "commentary", "text": "Проверил все модули, готовлю итоговый вывод."}},
                                    })
                                elif mode == "promissory_text":
                                    proc.push_json({
                                        "jsonrpc": "2.0",
                                        "method": "item/agentMessage/delta",
                                        "params": {"itemId": "pr_1", "delta": "Все тесты пройдены. Собираю результаты в отчёт ТЗ №25."},
                                    })
                                else:  # no_post_tool_text
                                    proc.push_json({
                                        "jsonrpc": "2.0",
                                        "method": "item/agentMessage/delta",
                                        "params": {"itemId": "pre_1", "delta": "Запускаю проверку файлов."},
                                    })
                                    proc.push_json({
                                        "jsonrpc": "2.0",
                                        "method": "item/started",
                                        "params": {"item": {"id": "cmd_last", "type": "commandExecution", "command": "git status", "status": "inProgress"}},
                                    })
                                    proc.push_json({
                                        "jsonrpc": "2.0",
                                        "method": "item/completed",
                                        "params": {"item": {"id": "cmd_last", "type": "commandExecution", "command": "git status", "status": "completed", "exitCode": 0}},
                                    })
                                proc.push_json({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": f"t_{cur}", "status": "completed"}}})
                            else:
                                proc.push_json({
                                    "jsonrpc": "2.0",
                                    "method": "item/started",
                                    "params": {"item": {"id": "fin_2", "type": "agentMessage", "phase": "final_answer"}},
                                })
                                proc.push_json({
                                    "jsonrpc": "2.0",
                                    "method": "item/agentMessage/delta",
                                    "params": {"itemId": "fin_2", "delta": "Итоговый отчёт: все проверки выполнены, дефектов нет."},
                                })
                                proc.push_json({
                                    "jsonrpc": "2.0",
                                    "method": "item/completed",
                                    "params": {"item": {"id": "fin_2", "type": "agentMessage", "phase": "final_answer", "text": "Итоговый отчёт: все проверки выполнены, дефектов нет."}},
                                })
                                proc.push_json({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": f"t_{cur}", "status": "completed"}}})
                        elif m == "account/rateLimits/read":
                            proc.push_json(_rate_limits_reply(rid))
                            proc.finish(0)

                    return _FakeRpcProcess(on_rpc=_on_rpc)

                with patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_spawn):
                    evts = await self._run_codex(chat_id=f"chat_p2_{mode}")

                self.assertEqual(attempt, 2, f"Mode {mode} must auto-resume once")
                self.assertTrue(any(c["method"] == "thread/resume" and c["params"].get("threadId") == tid for c in calls))
                resume_turn = next(c for c in calls if c["attempt"] == 2 and c["method"] == "turn/start")
                resume_input = json.dumps(resume_turn["params"].get("input"), ensure_ascii=False)
                self.assertIn("СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА", resume_input)

                done = next((e for e in evts if e.get("type") == "done"), None)
                self.assertIsNotNone(done, f"Mode {mode} expected done, got: {evts}")
                assert done is not None
                self.assertIn("\n\nИтоговый отчёт: все проверки выполнены, дефектов нет.", done["content"])

    async def test_03_exhausted_unfinished_resumes_emits_russian_error_never_silent_done(self) -> None:
        """
        If ChatGPT stubbornly finishes all `1 + MAX_CODEX_UNFINISHED_TURN_RESUMES` attempts on
        commentary/promissory text without a final report:
        - `stream_codex_turn` NEVER returns `type="done"`, emits exact Russian `type="error"` with
          preserved `content`, `thinking`, `tool_calls`, `usage`, and `codex_thread_id`.
        - End-to-end through `main._run_turn_task_inner`, the saved assistant message has
          `status="error"` and is accepted by `database.get_continue_turn_messages(...)` for `continue_turn`.
        """
        expected_err = (
            "Ход ChatGPT остановился на промежуточном шаге без итогового отчёта. "
            "Нажмите «Продолжить», чтобы завершить запись отчёта с сохранённого места."
        )
        attempts_seen = 0
        orig_create_subproc = asyncio.create_subprocess_exec

        async def _spawn_stubborn(*args: Any, **kwargs: Any) -> Any:
            nonlocal attempts_seen
            if "app-server" not in [str(a) for a in args]:
                return await orig_create_subproc(*args, **kwargs)
            attempts_seen += 1
            cur = attempts_seen

            def _on_rpc(req: dict[str, Any], proc: _FakeRpcProcess) -> None:
                rid = req.get("id")
                m = req.get("method")
                if m == "initialize":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {}})
                elif m == "thread/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_stubborn_99"}}})
                elif m == "thread/resume":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_stubborn_99"}}})
                elif m == "turn/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": f"ts_{cur}"}}})
                    if cur == 1:
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/reasoning/summaryTextDelta",
                            "params": {"delta": "Анализирую данные HDMI."},
                        })
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/started",
                            "params": {"item": {"id": "cmd_1", "type": "commandExecution", "command": "dir", "status": "inProgress"}},
                        })
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/completed",
                            "params": {"item": {"id": "cmd_1", "type": "commandExecution", "command": "dir", "status": "completed", "exitCode": 0}},
                        })
                    proc.push_json({
                        "jsonrpc": "2.0",
                        "method": "item/started",
                        "params": {"item": {"id": f"cm_{cur}", "type": "agentMessage", "phase": "commentary"}},
                    })
                    proc.push_json({
                        "jsonrpc": "2.0",
                        "method": "item/agentMessage/delta",
                        "params": {"itemId": f"cm_{cur}", "delta": f"Попытка {cur}: сейчас оформляю итоговый отчёт."},
                    })
                    proc.push_json(_usage_notification(10_000 + cur * 500, 120, reasoning=30))
                    proc.push_json({
                        "jsonrpc": "2.0",
                        "method": "turn/completed",
                        "params": {"turn": {"id": f"ts_{cur}", "status": "completed"}},
                    })
                elif m == "account/rateLimits/read":
                    proc.push_json(_rate_limits_reply(rid))
                    proc.finish(0)

            return _FakeRpcProcess(on_rpc=_on_rpc)

        # 1) Direct stream_codex_turn assertion
        with patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_spawn_stubborn):
            evts = await self._run_codex(chat_id="chat_stubborn_direct")

        self.assertEqual(attempts_seen, 1 + codex.MAX_CODEX_UNFINISHED_TURN_RESUMES)
        self.assertFalse(any(e.get("type") == "done" for e in evts), "Must NEVER emit silent done")
        err_evts = [e for e in evts if e.get("type") == "error"]
        self.assertEqual(len(err_evts), 1)
        err = err_evts[0]
        self.assertEqual(err["error"], expected_err)
        self.assertIn("Попытка 1: сейчас оформляю итоговый отчёт.", err["content"])
        self.assertIn("Анализирую данные HDMI.", err["thinking"])
        self.assertEqual(len(err["tool_calls"]), 1)
        self.assertEqual(err["codex_thread_id"], "thr_stubborn_99")
        self.assertEqual(err["usage"]["output_tokens"], 360)  # 120 * 3
        self.assertEqual(err["usage"]["thinking_tokens"], 90)  # 30 * 3

        # 2) Full main.py integration: persisted status="error" & eligible for continue_turn
        attempts_seen = 0
        chat = await db.create_chat(
            kind="project",
            project_name="HdmiNvencProj",
            model="codex:gpt-6.2-sol@high",
            access_mode="full_access",
            owner_id="admin",
        )
        with patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_spawn_stubborn):
            await main._run_turn_task_inner(
                chat_id=chat["id"],
                prompt="Сделай отчёт ТЗ №25",
                attachments=[],
                override_model="codex:gpt-6.2-sol@high",
                override_access_mode="full_access",
                trigger_user=self.admin,
            )

        msgs = await db.get_messages(chat["id"])
        asst_msgs = [m for m in msgs if m["role"] == "assistant"]
        self.assertEqual(len(asst_msgs), 1)
        asst = asst_msgs[0]
        self.assertEqual(asst["status"], "error")
        self.assertIn("Попытка 1: сейчас оформляю итоговый отчёт.", asst["content"])
        self.assertIn(expected_err, asst["content"])
        self.assertGreater(int((asst.get("usage") or {}).get("output_tokens") or 0), 0)

        saved_chat = await db.get_chat(chat["id"])
        assert saved_chat is not None
        self.assertEqual(saved_chat["codex_thread_id"], "thr_stubborn_99")

        target_msg, orig_user_msg = await db.get_continue_turn_messages(chat["id"])
        self.assertIsNotNone(target_msg, "Saved error message must be eligible for continue_turn")
        self.assertIsNotNone(orig_user_msg)
        assert target_msg is not None and orig_user_msg is not None
        self.assertEqual(target_msg["id"], asst["id"])
        self.assertEqual(orig_user_msg["content"], "Сделай отчёт ТЗ №25")

    async def test_04_incomplete_and_non_user_interrupted_turn_statuses_recover_not_silent_done_or_cancelled(self) -> None:
        """
        A) `turn.status == "incomplete"` auto-continues in the same thread and finishes as `done`.
        B) `turn.status == "interrupted"` when `run_state.cancelled == False` auto-continues and,
           if exhausted, yields Russian `type="error"` (NEVER `cancelled` or silent `done`).
        C) Explicit user stop (`run_state.cancelled == True`) immediately yields `type="cancelled"`.
        """
        # Sub-case A: incomplete -> auto-continue -> completed
        att_a = 0

        async def _spawn_incomplete(*_a: Any, **_kw: Any) -> _FakeRpcProcess:
            nonlocal att_a
            att_a += 1
            cur = att_a

            def _on_rpc(req: dict[str, Any], proc: _FakeRpcProcess) -> None:
                rid = req.get("id")
                m = req.get("method")
                if m == "initialize":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {}})
                elif m == "thread/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_inc_1"}}})
                elif m == "thread/resume":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_inc_1"}}})
                elif m == "turn/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": f"ti_{cur}"}}})
                    if cur == 1:
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/agentMessage/delta",
                            "params": {"itemId": "m_inc_1", "delta": "Первая часть большого отчёта."},
                        })
                        proc.push_json(_usage_notification(30_000, 500))
                        proc.push_json({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": f"ti_{cur}", "status": "incomplete"}}})
                    else:
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/agentMessage/delta",
                            "params": {"itemId": "m_inc_2", "delta": "Вторая часть: вывод и итоги готовы."},
                        })
                        proc.push_json(_usage_notification(31_000, 400))
                        proc.push_json({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": f"ti_{cur}", "status": "completed"}}})
                elif m == "account/rateLimits/read":
                    proc.push_json(_rate_limits_reply(rid))
                    proc.finish(0)

            return _FakeRpcProcess(on_rpc=_on_rpc)

        with patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_spawn_incomplete):
            evts_a = await self._run_codex(chat_id="chat_inc_a")

        self.assertEqual(att_a, 2)
        self.assertFalse(any(e.get("type") == "cancelled" for e in evts_a))
        done_a = next((e for e in evts_a if e.get("type") == "done"), None)
        self.assertIsNotNone(done_a)
        assert done_a is not None
        self.assertIn("Первая часть большого отчёта.", done_a["content"])
        self.assertIn("Вторая часть: вывод и итоги готовы.", done_a["content"])
        self.assertEqual(done_a["usage"]["output_tokens"], 900)

        # Sub-case B: non-user `interrupted` without progress exhausts retries -> Russian `error`, NOT `cancelled`
        att_b = 0

        async def _spawn_ext_interrupted(*_a: Any, **_kw: Any) -> _FakeRpcProcess:
            nonlocal att_b
            att_b += 1
            cur = att_b

            def _on_rpc(req: dict[str, Any], proc: _FakeRpcProcess) -> None:
                rid = req.get("id")
                m = req.get("method")
                if m == "initialize":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {}})
                elif m == "thread/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_ext_int"}}})
                elif m == "thread/resume":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_ext_int"}}})
                elif m == "turn/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": f"te_{cur}"}}})
                    proc.push_json(_usage_notification(15_000, 50))
                    proc.push_json({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": f"te_{cur}", "status": "interrupted"}}})
                elif m == "account/rateLimits/read":
                    proc.push_json(_rate_limits_reply(rid))
                    proc.finish(0)

            return _FakeRpcProcess(on_rpc=_on_rpc)

        with patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_spawn_ext_interrupted):
            evts_b = await self._run_codex(chat_id="chat_ext_int_b")

        self.assertEqual(att_b, 1 + codex.MAX_CODEX_CONSECUTIVE_AUTO_CONTINUES)
        self.assertFalse(any(e.get("type") == "cancelled" for e in evts_b), "External interrupted must NOT emit user cancelled")
        self.assertFalse(any(e.get("type") == "done" for e in evts_b), "External interrupted must NOT emit done")
        err_b = next((e for e in evts_b if e.get("type") == "error"), None)
        self.assertIsNotNone(err_b)
        assert err_b is not None
        self.assertIn("прерван на стороне сервера", err_b["error"])
        self.assertEqual(err_b["codex_thread_id"], "thr_ext_int")

        # Sub-case C: Explicit user cancellation (`run_state.cancelled == True`) immediately returns `cancelled`
        att_c = 0

        async def _spawn_user_cancel(*_a: Any, **_kw: Any) -> _FakeRpcProcess:
            nonlocal att_c
            att_c += 1

            def _on_rpc(req: dict[str, Any], proc: _FakeRpcProcess) -> None:
                rid = req.get("id")
                m = req.get("method")
                if m == "initialize":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {}})
                elif m == "thread/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_cancel_c"}}})
                elif m == "turn/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": "tc_1"}}})
                    proc.push_json(_usage_notification(9_000, 45))
                    proc.push_json({
                        "jsonrpc": "2.0",
                        "method": "item/agentMessage/delta",
                        "params": {"itemId": "mc_1", "delta": "Начинаю разбор..."},
                    })
                    proc.push_hang()

            return _FakeRpcProcess(on_rpc=_on_rpc)

        evts_c: list[dict[str, Any]] = []
        with patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_spawn_user_cancel):
            async for ev in codex.stream_codex_turn(
                chat_id="chat_user_cancel_c",
                kind="project",
                project_name="HdmiNvencProj",
                model="codex:gpt-6.2-sol@high",
                access_mode="full_access",
                prompt="Разбери проект",
                attachments=[],
                codex_thread_id="",
                codex_account_id="",
                history_messages=[],
                user=self.admin,
                resolved_project_dir=self.proj_dir,
            ):
                evts_c.append(ev)
                if ev.get("type") == "text_delta":
                    rs = agy.ACTIVE_RUNS.get("chat_user_cancel_c")
                    if rs is not None:
                        rs.cancelled = True

        self.assertEqual(att_c, 1, "User cancellation must stop immediately without retrying")
        canc_c = next((e for e in evts_c if e.get("type") == "cancelled"), None)
        self.assertIsNotNone(canc_c)
        assert canc_c is not None
        self.assertEqual(canc_c["content"], "Начинаю разбор...")
        self.assertEqual(canc_c["usage"]["output_tokens"], 45)

    async def test_05_adaptive_auto_continue_resets_consecutive_counter_on_real_progress(self) -> None:
        """
        3 consecutive mid-turn stream drops on different stages with real progress
        (`completed_tools_in_proc > 0`) reset `consecutive_auto_continues`, surpass the old `< 2`
        hard cap, transition every dropped `ACTIVE` tool step to `INTERRUPTED` (yielding `tool_step`),
        and finish with `done`.
        """
        attempt = 0

        async def _spawn_long_run(*_a: Any, **_kw: Any) -> _FakeRpcProcess:
            nonlocal attempt
            attempt += 1
            cur = attempt

            def _on_rpc(req: dict[str, Any], proc: _FakeRpcProcess) -> None:
                rid = req.get("id")
                m = req.get("method")
                if m == "initialize":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {}})
                elif m == "thread/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_long_15m"}}})
                elif m == "thread/resume":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": "thr_long_15m"}}})
                elif m == "turn/start":
                    proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": f"tl_{cur}"}}})
                    if cur <= 3:
                        # Complete one tool (real progress -> resets consecutive counter), then leave a 2nd tool ACTIVE and drop!
                        done_id = f"cmd_done_{cur}"
                        hung_id = f"cmd_hung_{cur}"
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/started",
                            "params": {"item": {"id": done_id, "type": "commandExecution", "command": f"step_{cur}_ok", "status": "inProgress"}},
                        })
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/completed",
                            "params": {"item": {"id": done_id, "type": "commandExecution", "command": f"step_{cur}_ok", "status": "completed", "exitCode": 0}},
                        })
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/started",
                            "params": {"item": {"id": hung_id, "type": "commandExecution", "command": f"step_{cur}_drop", "status": "inProgress"}},
                        })
                        proc.push_json(_usage_notification(20_000 * cur, 200, reasoning=50))
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "error",
                            "params": {"error": {"message": "upstream stream was interrupted: unexpected EOF"}, "willRetry": False},
                        })
                        proc.finish(1)
                    else:
                        proc.push_json({
                            "jsonrpc": "2.0",
                            "method": "item/agentMessage/delta",
                            "params": {"itemId": "msg_long_done", "delta": "Длинный прогон успешно завершён, все 3 этапа пройдены и проверены."},
                        })
                        proc.push_json(_usage_notification(75_000, 350, reasoning=100))
                        proc.push_json({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": f"tl_{cur}", "status": "completed"}}})
                elif m == "account/rateLimits/read":
                    proc.push_json(_rate_limits_reply(rid))
                    proc.finish(0)

            return _FakeRpcProcess(on_rpc=_on_rpc)

        with patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_spawn_long_run):
            evts = await self._run_codex(chat_id="chat_long_progress_5")

        self.assertEqual(attempt, 4, f"Expected 3 drops + 4th completion attempt, got {attempt}")
        done = next((e for e in evts if e.get("type") == "done"), None)
        self.assertIsNotNone(done, f"Expected final done after 3 adaptive resumes, got: {evts}")
        assert done is not None
        self.assertIn("Длинный прогон успешно завершён", done["content"])

        interrupted_step_evts = [
            e for e in evts
            if e.get("type") == "tool_step" and (e.get("step") or {}).get("state") == "INTERRUPTED"
        ]
        self.assertEqual(
            len(interrupted_step_evts),
            3,
            f"All 3 dropped ACTIVE tools must emit tool_step INTERRUPTED updates, got: {interrupted_step_evts}",
        )
        final_states = {
            (tc.get("parameters") or {}).get("CommandLine"): tc.get("state")
            for tc in done["tool_calls"]
        }
        self.assertEqual(final_states["step_1_ok"], "DONE")
        self.assertEqual(final_states["step_1_drop"], "INTERRUPTED")
        self.assertEqual(final_states["step_2_ok"], "DONE")
        self.assertEqual(final_states["step_2_drop"], "INTERRUPTED")
        self.assertEqual(final_states["step_3_ok"], "DONE")
        self.assertEqual(final_states["step_3_drop"], "INTERRUPTED")

        self.assertEqual(done["usage"]["input_tokens"], 75_000)
        self.assertEqual(done["usage"]["output_tokens"], 950)  # 200*3 + 350
        self.assertEqual(done["usage"]["thinking_tokens"], 250)  # 50*3 + 100

    async def test_06_claude_stream_no_false_done_before_result_seen_and_zero_false_positives(self) -> None:
        """
        Part A: In `stream_claude_turn`, a stdout timeout after a long intermediate paragraph before
        JSON `type="result"` triggers `Auto-Continue` (`--resume`), NEVER false `done`, and uses
        `CLAUDE_HIGH_REASONING_IDLE_TIMEOUT_SEC = 300.0` for `@high` (`165.0` for `@medium`).
        Part B: Zero false positives in `detect_unfinished_codex_turn` and single-pass `stream_codex_turn`
        for normal completed answers, clarifying questions ending with `?`, `</TASK_PROFILE>` plans,
        and empty lightweight mocks without tools or thinking.
        """
        self.assertEqual(claude.CLAUDE_HIGH_REASONING_IDLE_TIMEOUT_SEC, 300.0)

        # Part A1: Verify Claude idle timeout selection (300.0s for @high, 165.0s for @medium)
        long_claude_para = (
            "Проверил архитектуру модуля захвата видео, проверил буферы синхронизации и параметры "
            "кодировщика для всех поддерживаемых режимов вывода. Подготавливаю подробную сводку "
            "с финальными рекомендациями по каждому узлу системы."
        )
        self.assertTrue(agy.looks_like_completed_response(long_claude_para))

        for model_id, expected_idle in (
            ("claude-code:opus@high", 300.0),
            ("claude-code:sonnet@medium", claude.STREAM_NETWORK_IDLE_TIMEOUT_SEC),
        ):
            seen_readline_timeouts: list[float] = []
            orig_wf = claude.asyncio.wait_for

            async def _spy_claude_wf(aw: Any, timeout: Optional[float] = None) -> Any:
                # Track only stdout.readline() watchdog timeouts (exclude DB/stderr cleanup wait_for calls)
                cr_name = getattr(getattr(aw, "cr_code", None), "co_name", "")
                if timeout is not None and cr_name == "readline":
                    seen_readline_timeouts.append(float(timeout))
                return await orig_wf(aw, timeout=timeout)

            async def _spawn_cl_ok(argv: list[str], env: dict[str, str], cwd: Path) -> _FakeRpcProcess:
                _ = (argv, env, cwd)
                p = _FakeRpcProcess()
                p.push_json({"type": "system", "subtype": "init", "session_id": "sess_cl_to"})
                p.push_json({
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": long_claude_para}]},
                })
                p.push_json({"type": "result", "subtype": "success", "session_id": "sess_cl_to", "usage": {"input_tokens": 500, "output_tokens": 80}})
                p.finish(0)
                return p

            with (
                patch.object(claude, "_spawn", side_effect=_spawn_cl_ok),
                patch.object(claude.asyncio, "wait_for", side_effect=_spy_claude_wf),
            ):
                cl_evts = [
                    ev async for ev in claude.stream_claude_turn(
                        chat_id=f"chat_cl_to_{expected_idle}",
                        kind="chat",
                        project_name="",
                        model=model_id,
                        access_mode="read_only",
                        prompt="Проверь архитектуру",
                        attachments=[],
                        claude_session_id="",
                        claude_account_id="",
                        history_messages=[],
                        user=self.admin,
                    )
                ]
            self.assertTrue(any(e.get("type") == "done" for e in cl_evts))
            # First readline uses startup timeout (65s); every subsequent readline (including post-text!) uses expected_idle
            self.assertGreaterEqual(len(seen_readline_timeouts), 3, seen_readline_timeouts)
            self.assertEqual(seen_readline_timeouts[0], claude.STREAM_STARTUP_IDLE_TIMEOUT_SEC)
            post_start_timeouts = seen_readline_timeouts[1:]
            self.assertTrue(
                all(t == expected_idle for t in post_start_timeouts),
                f"Expected all post-start timeouts for {model_id} to be {expected_idle}, got: {seen_readline_timeouts}",
            )

        # Part A2: Claude timeout after long paragraph BEFORE `type="result"` -> Auto-Continue `--resume` -> done
        cl_spawn_argvs: list[list[str]] = []

        async def _spawn_cl_timeout(argv: list[str], env: dict[str, str], cwd: Path) -> _FakeRpcProcess:
            _ = (env, cwd)
            cl_spawn_argvs.append(list(argv))
            cur = len(cl_spawn_argvs)
            p = _FakeRpcProcess()
            p.push_json({"type": "system", "subtype": "init", "session_id": "sess_cl_ac_192"})
            if cur == 1:
                p.push_json({
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": long_claude_para}]},
                })
                # Stall without `type="result"` -> must trigger watchdog_network -> Auto-Continue, NOT false done!
                p.push_hang()
            else:
                p.push_json({
                    "type": "assistant",
                    "message": {"content": [{"type": "text", "text": "Финальный отчёт Claude готов и подтверждён."}]},
                })
                p.push_json({
                    "type": "result",
                    "subtype": "success",
                    "session_id": "sess_cl_ac_192",
                    "usage": {"input_tokens": 1200, "output_tokens": 180},
                })
                p.finish(0)
            return p

        with (
            patch.object(claude, "CLAUDE_HIGH_REASONING_IDLE_TIMEOUT_SEC", 0.05),
            patch.object(claude, "_spawn", side_effect=_spawn_cl_timeout),
        ):
            cl_ac_evts = [
                ev async for ev in claude.stream_claude_turn(
                    chat_id="chat_cl_ac_192",
                    kind="chat",
                    project_name="",
                    model="claude-code:opus@high",
                    access_mode="read_only",
                    prompt="Сделай полный аудит",
                    attachments=[],
                    claude_session_id="",
                    claude_account_id="",
                    history_messages=[],
                    user=self.admin,
                )
            ]

        self.assertEqual(len(cl_spawn_argvs), 2, "Claude timeout before result_seen must trigger Auto-Continue")
        self.assertIn("--resume", cl_spawn_argvs[1])
        self.assertIn("sess_cl_ac_192", cl_spawn_argvs[1])
        cl_done = next((e for e in cl_ac_evts if e.get("type") == "done"), None)
        self.assertIsNotNone(cl_done)
        assert cl_done is not None
        self.assertIn(long_claude_para, cl_done["content"])
        self.assertIn("Финальный отчёт Claude готов и подтверждён.", cl_done["content"])

        # Part B1: Pure unit tests for `detect_unfinished_codex_turn` (positive + zero false positives)
        self.assertEqual(codex.detect_unfinished_codex_turn("", had_any_tools_or_thinking=False), (False, ""))
        self.assertEqual(codex.detect_unfinished_codex_turn("", had_any_tools_or_thinking=True), (True, "empty_after_work"))
        self.assertEqual(
            codex.detect_unfinished_codex_turn("Текст до тула.", had_tools_in_proc=True, got_text_since_last_tool=False),
            (True, "no_post_tool_report"),
        )
        self.assertEqual(
            codex.detect_unfinished_codex_turn("Проверил файлы.", last_phase="commentary"),
            (True, "commentary_only"),
        )
        self.assertEqual(
            codex.detect_unfinished_codex_turn("```python\nprint('unclosed')"),
            (True, "truncated_syntax"),
        )
        self.assertEqual(
            codex.detect_unfinished_codex_turn("Сейчас оформлю отчёт:"),
            (True, "truncated_syntax"),
        )
        self.assertEqual(
            codex.detect_unfinished_codex_turn("Отчёт проверен. **Собираю результаты в отчёт** ТЗ №25."),
            (True, "promissory_status"),
        )
        self.assertEqual(
            codex.detect_unfinished_codex_turn("Now generating the report for step 25."),
            (True, "promissory_status"),
        )
        # Zero false positives:
        self.assertEqual(
            codex.detect_unfinished_codex_turn("Готово! Отчёт записан в `reports/a.md`, тесты зелёные."),
            (False, ""),
        )
        self.assertEqual(
            codex.detect_unfinished_codex_turn("Сначала проверю конфиг — подойдёт ли такой формат отчёта?"),
            (False, ""),
        )
        self.assertEqual(
            codex.detect_unfinished_codex_turn(
                "План готов.\n<TASK_PROFILE>\n{\"mode\":\"plan\"}\n</TASK_PROFILE>"
            ),
            (False, ""),
        )
        self.assertEqual(
            codex.detect_unfinished_codex_turn("```python\n# сейчас оформляю\nprint(1)\n```"),
            (False, ""),
        )

        # Part B2: Single-pass `stream_codex_turn` for normal answers, `?` questions, `</TASK_PROFILE>`, and empty mock
        single_pass_cases = [
            ("normal_answer", "Аудит завершён. Все 36 тестов зелёные, критичных проблем не найдено."),
            ("clarifying_question", "Сначала проверю конфиг или сразу перейти к экспорту отчёта?"),
            ("task_profile_plan", "Утверждённый план шагов:\n1. Проверить тесты.\n<TASK_PROFILE>\n{\"scope\":\"codex\"}\n</TASK_PROFILE>"),
            ("empty_lightweight_mock", ""),
        ]
        for label, reply_text in single_pass_cases:
            with self.subTest(single_pass=label):
                spawns = 0

                async def _spawn_one_shot(*_a: Any, **_kw: Any) -> _FakeRpcProcess:
                    nonlocal spawns
                    spawns += 1

                    def _on_rpc(req: dict[str, Any], proc: _FakeRpcProcess) -> None:
                        rid = req.get("id")
                        m = req.get("method")
                        if m == "initialize":
                            proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {}})
                        elif m == "thread/start":
                            proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"thread": {"id": f"thr_1p_{label}"}}})
                        elif m == "turn/start":
                            proc.push_json({"jsonrpc": "2.0", "id": rid, "result": {"turn": {"id": "t_1p"}}})
                            if reply_text:
                                proc.push_json({
                                    "jsonrpc": "2.0",
                                    "method": "item/agentMessage/delta",
                                    "params": {"itemId": "m_1p", "delta": reply_text},
                                })
                            proc.push_json({"jsonrpc": "2.0", "method": "turn/completed", "params": {"turn": {"id": "t_1p", "status": "completed"}}})
                        elif m == "account/rateLimits/read":
                            proc.push_json(_rate_limits_reply(rid))
                            proc.finish(0)

                    return _FakeRpcProcess(on_rpc=_on_rpc)

                with patch.object(codex.asyncio, "create_subprocess_exec", side_effect=_spawn_one_shot):
                    evts_1p = await self._run_codex(chat_id=f"chat_1p_{label}", kind="chat", access_mode="read_only")

                self.assertEqual(spawns, 1, f"{label} must complete in 1 pass without extra resumes")
                done_1p = next((e for e in evts_1p if e.get("type") == "done"), None)
                self.assertIsNotNone(done_1p)
                assert done_1p is not None
                self.assertEqual(done_1p["content"], reply_text)


if __name__ == "__main__":
    unittest.main()
