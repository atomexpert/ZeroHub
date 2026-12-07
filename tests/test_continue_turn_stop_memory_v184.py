"""
Isolated automated regression tests for ZeroHub v=184 (Backend-Only):
Preserving original user prompt, expanded <REPLY_QUOTE> citations, and attachments
when stopping a turn ("СТОП" / early network error) and clicking "Продолжить с места остановки"
(`continue_turn`) across all 4 engines: `agy`, `claude`, `codex`, and `openrouter`.

Runs 100% inside `tempfile.TemporaryDirectory()` — NEVER touches live `data/hub.db` or `run_server.py`.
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
from typing import Any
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
    openrouter_engine,
    proxy_router,
)
from tests.test_chatgpt_codex_integration import (
    MOCK_CODEX_CLI_SCRIPT,
    _make_auth_json_str,
    _unlink_test_junctions,
)

# Minimal valid 1x1 PNG bytes for attachment fixtures
_PNG_1X1_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


class _FakeStreamReader:
    def __init__(self, lines: list[bytes]) -> None:
        self._lines = list(lines)

    async def readline(self) -> bytes:
        if self._lines:
            await asyncio.sleep(0)
            return self._lines.pop(0)
        return b""

    async def read(self, _n: int = -1) -> bytes:
        if not self._lines:
            return b""
        out = b"".join(self._lines)
        self._lines.clear()
        return out


class _FakeStreamWriter:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []
        self.closed = False

    def write(self, data: bytes) -> None:
        self.chunks.append(bytes(data))

    async def drain(self) -> None:
        await asyncio.sleep(0)

    def close(self) -> None:
        self.closed = True

    @property
    def text(self) -> str:
        return b"".join(self.chunks).decode("utf-8", errors="replace")


class _FakeSubprocess:
    _next_pid = 64000

    def __init__(
        self,
        stdout_events: list[dict[str, Any]],
        *,
        returncode: int = 0,
        stderr_bytes: bytes = b"",
    ) -> None:
        _FakeSubprocess._next_pid += 1
        self.pid = _FakeSubprocess._next_pid
        self._desired_rc = returncode
        self.returncode: int | None = None
        self.stdin = _FakeStreamWriter()
        encoded = [
            (json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8")
            for ev in stdout_events
        ]
        self.stdout = _FakeStreamReader(encoded)
        self.stderr = _FakeStreamReader([stderr_bytes] if stderr_bytes else [])

    def kill(self) -> None:
        self.returncode = -9

    async def wait(self) -> int:
        if self.returncode is None:
            self.returncode = self._desired_rc
        return self.returncode


class _DummyWebSocket:
    def __init__(self, payloads: list[dict[str, Any]]) -> None:
        self._payloads = list(payloads)
        self.sent: list[dict[str, Any]] = []
        self.accepted = False

    async def accept(self) -> None:
        self.accepted = True

    async def receive_json(self) -> dict[str, Any]:
        if self._payloads:
            return self._payloads.pop(0)
        raise main.WebSocketDisconnect()

    async def send_json(self, data: dict[str, Any]) -> None:
        self.sent.append(data)

    async def close(self, code: int = 1000) -> None:
        pass


class TestContinueTurnStopMemoryV184(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._live_db = ROOT_DIR / "data" / "hub.db"
        self._live_stat_before = (
            (self._live_db.stat().st_mtime_ns, self._live_db.stat().st_size)
            if self._live_db.exists()
            else None
        )

        self._tmp = tempfile.TemporaryDirectory(
            prefix="hub_v184_continue_mem_", ignore_cleanup_errors=True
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
        for d in (
            tmp_agy / "conversations",
            tmp_proj,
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
        for mod in (config, db, brain_reader, agy, claude, codex, openrouter_engine):
            for attr, val in attr_map.items():
                if hasattr(mod, attr):
                    self.stack.enter_context(patch.object(mod, attr, val))

        self.fake_agy_bin = self.root / "fake_agy.exe"
        self.fake_agy_bin.write_bytes(b"MZ")
        self.fake_claude_bin = self.root / "fake_claude.cmd"
        self.fake_claude_bin.write_text("@echo off\n", encoding="utf-8")

        self.stack.enter_context(
            patch.object(agy, "resolve_agy_bin", return_value=str(self.fake_agy_bin))
        )
        self.stack.enter_context(
            patch.object(claude, "resolve_claude_bin", return_value=str(self.fake_claude_bin))
        )
        self.stack.enter_context(
            patch.object(
                main,
                "fetch_available_models",
                AsyncMock(
                    return_value=[
                        {"id": "claude-opus-4-6-thinking", "label": "Opus 4.6"},
                        {"id": "gemini-4-carbon-medium", "label": "Gemini 4"},
                    ]
                ),
            )
        )
        self.stack.enter_context(
            patch.object(main, "_refresh_and_broadcast_quotas", AsyncMock())
        )
        self.stack.enter_context(
            patch.object(main, "_broadcast_chatgpt_state_to_user", AsyncMock())
        )
        self.stack.enter_context(
            patch.object(main, "_broadcast_claude_state_to_user", AsyncMock())
        )
        self.stack.enter_context(
            patch.object(
                main,
                "check_docker_status",
                AsyncMock(return_value={"installed": False, "sandbox_mcp_ready": False}),
            )
        )
        self.stack.enter_context(
            patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value=""))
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

    def _make_chat_png_attachments(
        self, chat: dict[str, Any], names: list[str]
    ) -> tuple[Path, list[dict[str, Any]]]:
        upload_dir = config.resolve_chat_uploads_dir(
            chat,
            owner_username=str(self.admin.get("username") or "admin"),
            is_shared_project=False,
        )
        upload_dir.mkdir(parents=True, exist_ok=True)
        atts: list[dict[str, Any]] = []
        for idx, nm in enumerate(names, start=1):
            p = upload_dir / nm
            p.write_bytes(_PNG_1X1_BYTES + f"img{idx}".encode("ascii"))
            atts.append(
                {
                    "name": nm,
                    "disk_path": str(p),
                    "path": str(p),
                    "mime": "image/png",
                    "mime_type": "image/png",
                }
            )
        return upload_dir, atts

    async def test_1_agy_early_stop_ws_continue_preserves_prompt_quote_and_3_screenshots(
        self,
    ) -> None:
        """Exact user scenario: active agy_conversation_id on disk, new turn with text +
        <REPLY_QUOTE> + 3 PNG screenshots cancelled before any output -> WS `continue_turn`
        sends full prompt, expanded quote, all 3 attachment paths, and `--add-dir` upload dir,
        and updates the exact same assistant row without duplicating DB messages."""
        conv_id = "aaaa1111-bbbb-2222-cccc-333344445555"
        (agy.AGY_CLI_DATA_DIR / "conversations" / f"{conv_id}.db").write_bytes(b"SQLite")

        chat = await db.create_chat(
            title="Настройка V2RayNG",
            kind="chat",
            access_mode="read_only",
            model="claude-opus-4-6-thinking",
            owner_id="admin",
        )
        await db.update_chat(
            chat["id"],
            agy_conversation_id=conv_id,
            last_engine="agy",
        )

        # Turn 1a: older completed turn whose assistant message will be quoted in Turn 2
        await db.add_message(
            chat["id"],
            user_id="admin",
            role="user",
            content="Подскажи базовую настройку прокси V2RayNG.",
            status="done",
        )
        quoted_full_body = (
            "ПОЛНАЯ ИНСТРУКЦИЯ V2RAYNG: в настройках Mixed/HTTP inbound включи Allow LAN, "
            "порт 10808, и проверь маршрут bypass для локальной подсети."
        )
        quoted_asst_msg = await db.add_message(
            chat["id"],
            user_id="admin",
            role="assistant",
            content=quoted_full_body,
            model="claude-opus-4-6-thinking",
            status="done",
        )
        # Turn 1b: another completed turn so `quoted_asst_msg` is outside the 2-msg live tail
        # and `_expand_reply_quote_for_turn_prompt()` MUST expand it from `hub.db`!
        await db.add_message(
            chat["id"],
            user_id="admin",
            role="user",
            content="Ок, сейчас проверю на телефоне.",
            status="done",
        )
        await db.add_message(
            chat["id"],
            user_id="admin",
            role="assistant",
            content="Хорошо, присылай скриншоты если возникнет ошибка.",
            model="claude-opus-4-6-thinking",
            status="done",
        )

        # Turn 2: user sends question + <REPLY_QUOTE> preview + 3 PNG screenshots -> immediate STOP
        upload_dir, atts = self._make_chat_png_attachments(
            chat, ["v2ray_step1.png", "v2ray_step2.png", "v2ray_step3.png"]
        )
        quoted_id = int(quoted_asst_msg["id"])
        turn2_user_text = (
            f'<REPLY_QUOTE mode="message" msg_id="{quoted_id}">'
            "короткое превью цитаты..."
            "</REPLY_QUOTE>\n\n"
            "Не работает! Сделал всё по шагам, но V2RayNG 127.0.0.1:10808 не пускает трафик."
        )
        await db.add_message(
            chat["id"],
            user_id="admin",
            role="user",
            content=turn2_user_text,
            attachments=atts,
            status="done",
        )
        cancelled_asst = await db.add_message(
            chat["id"],
            user_id="admin",
            role="assistant",
            content="*(Генерация остановлена пользователем)*",
            thinking="",
            tool_calls=[],
            model="claude-opus-4-6-thinking",
            status="cancelled",
        )
        cancelled_msg_id = int(cancelled_asst["id"])
        msgs_before = await db.get_messages(chat["id"], include_thinking=False)
        self.assertEqual(len(msgs_before), 6)

        captured_stream_kwargs: dict[str, Any] = {}
        captured_cli_cmds: list[tuple[str, ...]] = []

        orig_stream_agy_turn = main.stream_agy_turn

        async def _spy_stream_agy_turn(**kwargs: Any):
            captured_stream_kwargs.update(kwargs)
            async for ev in orig_stream_agy_turn(**kwargs):
                yield ev

        async def _fake_create_agy_proc(*cmd_args: str, **kwargs: Any) -> _FakeSubprocess:
            captured_cli_cmds.append(tuple(str(a) for a in cmd_args))
            return _FakeSubprocess(
                [
                    {"event": "init", "conversation_id": conv_id},
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_index": 0,
                            "step_type": "agent_response",
                            "state": "ACTIVE",
                            "text_delta": "По скриншотам видно, что порт 10808 занят локальным SOCKS.",
                        },
                    },
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_index": 0,
                            "step_type": "agent_response",
                            "state": "DONE",
                        },
                    },
                    {
                        "event": "result",
                        "result": {
                            "status": "DONE",
                            "usage": {"input_tokens": 320, "output_tokens": 64},
                        },
                    },
                ]
            )

        ws = _DummyWebSocket(
            [{"action": "continue_turn", "chat_id": chat["id"], "message_id": cancelled_msg_id}]
        )
        with (
            patch.object(main.auth, "authenticate_ws_user", return_value=self.admin),
            patch.object(main, "stream_agy_turn", side_effect=_spy_stream_agy_turn),
            patch.object(agy, "extract_latest_turn_thinking", return_value=""),
            patch.object(
                agy, "create_agy_subprocess_exec", side_effect=_fake_create_agy_proc
            ),
        ):
            await main.websocket_endpoint(ws)  # type: ignore[arg-type]
            await asyncio.sleep(0)
            task = main.ACTIVE_TURN_TASKS.get(chat["id"])
            self.assertIsNotNone(task, f"Expected continue_turn task; ws sent={ws.sent}")
            assert task is not None
            await asyncio.wait_for(task, timeout=10.0)

        # 1) Verify `stream_agy_turn` received full prompt, expanded quote & all 3 attachments
        self.assertTrue(captured_stream_kwargs.get("is_continue_turn"))
        self.assertEqual(captured_stream_kwargs.get("agy_conversation_id"), conv_id)
        stream_prompt = str(captured_stream_kwargs.get("prompt") or "")
        self.assertIn("СИСТЕМНЫЙ ПОВТОР ПРЕРВАННОГО ХОДА", stream_prompt)
        self.assertIn("Не работает! Сделал всё по шагам, но V2RayNG 127.0.0.1:10808", stream_prompt)
        self.assertIn(quoted_full_body, stream_prompt)
        self.assertNotIn("короткое превью цитаты...", stream_prompt)
        self.assertEqual(
            [a["name"] for a in (captured_stream_kwargs.get("attachments") or [])],
            ["v2ray_step1.png", "v2ray_step2.png", "v2ray_step3.png"],
        )

        # 2) Verify actual CLI argv (`-p`, `--conversation`, `--add-dir` upload dir)
        self.assertEqual(len(captured_cli_cmds), 1)
        cmd = list(captured_cli_cmds[0])
        self.assertIn("--conversation", cmd)
        self.assertEqual(cmd[cmd.index("--conversation") + 1], conv_id)
        p_arg = cmd[cmd.index("-p") + 1]
        self.assertIn("Не работает! Сделал всё по шагам, но V2RayNG 127.0.0.1:10808", p_arg)
        self.assertIn(quoted_full_body, p_arg)
        for att in atts:
            self.assertIn(att["disk_path"], p_arg)
            self.assertIn(att["name"], p_arg)

        add_dirs = [
            Path(cmd[i + 1]).resolve()
            for i in range(len(cmd) - 1)
            if cmd[i] == "--add-dir"
        ]
        self.assertIn(upload_dir.resolve(), add_dirs)

        # 3) Verify In-Place DB update: exact same assistant row, zero duplicates
        msgs_after = await db.get_messages(chat["id"], include_thinking=False)
        self.assertEqual(len(msgs_after), 6)
        self.assertEqual(int(msgs_after[-1]["id"]), cancelled_msg_id)
        self.assertEqual(msgs_after[-1]["status"], "done")
        self.assertIn("порт 10808 занят локальным SOCKS", msgs_after[-1]["content"])

    async def test_2_agy_mid_response_stop_keeps_task_anchor_partial_tail_and_attachments(
        self,
    ) -> None:
        """Mid-response STOP in `agy`: `_build_continue_turn_prompt` includes both original
        task anchor (clipped at 6000 chars when huge) and partial tail; `stream_agy_turn`
        retains all 3 attachment paths; `_build_history_recovery_prompt` avoids duplicating
        the trailing user message only when there is no progress."""
        long_orig = "НАЧАЛО_ЗАДАЧИ_" + ("A" * 7000) + "_ФИНАЛ_ЗАДАЧИ"
        prompt_mid = agy._build_continue_turn_prompt(
            "Проверил первый скриншот, перехожу ко второму.",
            was_cancelled=True,
            original_user_prompt=long_orig,
            has_tool_progress=True,
        )
        self.assertIn("СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА", prompt_mid)
        self.assertIn("Исходный запрос пользователя в этом ходе", prompt_mid)
        self.assertIn("НАЧАЛО_ЗАДАЧИ_", prompt_mid)
        self.assertIn("_ФИНАЛ_ЗАДАЧИ", prompt_mid)
        self.assertIn("пропущена середина сообщения", prompt_mid)
        self.assertIn("Проверил первый скриншот, перехожу ко второму.", prompt_mid)

        # Tool-progress-only branch (no assistant text yet, but tools already executed)
        prompt_tools_only = agy._build_continue_turn_prompt(
            "",
            was_cancelled=False,
            original_user_prompt="Проверь все 3 скриншота и конфиг.",
            has_tool_progress=True,
        )
        self.assertIn("СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА", prompt_tools_only)
        self.assertIn("Проверь все 3 скриншота и конфиг.", prompt_tools_only)

        # Recovery prompt: no progress -> pops trailing user msg to avoid duplication;
        # with partial progress -> keeps trailing user msg before partial assistant output.
        hist_with_interrupted = [
            {"id": 1, "role": "user", "content": "Привет, ход 1", "status": "done"},
            {"id": 2, "role": "assistant", "content": "Ответ хода 1", "status": "done"},
            {
                "id": 3,
                "role": "user",
                "content": "УНИКАЛЬНЫЙ_ВОПРОС_ХОДА_2",
                "status": "done",
            },
            {"id": 4, "role": "assistant", "content": "", "status": "streaming"},
        ]
        early_continue_p = agy._build_continue_turn_prompt(
            "",
            was_cancelled=True,
            original_user_prompt="УНИКАЛЬНЫЙ_ВОПРОС_ХОДА_2",
            has_tool_progress=False,
        )
        rec_no_prog = agy._build_history_recovery_prompt(
            hist_with_interrupted,
            early_continue_p,
            resume_tool_calls=[],
            partial_assistant_text="",
            is_continue_turn=True,
        )
        self.assertEqual(rec_no_prog.count("УНИКАЛЬНЫЙ_ВОПРОС_ХОДА_2"), 1)
        self.assertIn("Ответ хода 1", rec_no_prog)

        rec_with_prog = agy._build_history_recovery_prompt(
            hist_with_interrupted,
            "Продолжай с места остановки",
            resume_tool_calls=[],
            partial_assistant_text="Первая часть ответа",
            is_continue_turn=True,
        )
        self.assertIn("УНИКАЛЬНЫЙ_ВОПРОС_ХОДА_2", rec_with_prog)
        self.assertIn("Первая часть ответа", rec_with_prog)

        # Verify `stream_agy_turn` with active conv_id + partial text STILL includes all 3 attachment paths
        conv_id = "bbbb2222-cccc-3333-dddd-444455556666"
        (agy.AGY_CLI_DATA_DIR / "conversations" / f"{conv_id}.db").write_bytes(b"SQLite")
        chat = await db.create_chat(
            title="Средний стоп",
            kind="chat",
            access_mode="read_only",
            model="claude-opus-4-6-thinking",
            owner_id="admin",
        )
        _, atts = self._make_chat_png_attachments(
            chat, ["mid_1.png", "mid_2.png", "mid_3.png"]
        )
        captured_cmds: list[tuple[str, ...]] = []

        async def _fake_exec(*cmd_args: str, **kwargs: Any) -> _FakeSubprocess:
            captured_cmds.append(tuple(str(a) for a in cmd_args))
            return _FakeSubprocess(
                [
                    {"event": "init", "conversation_id": conv_id},
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_index": 0,
                            "step_type": "agent_response",
                            "state": "ACTIVE",
                            "text_delta": " Итог по всем 3 скриншотам.",
                        },
                    },
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_index": 0,
                            "step_type": "agent_response",
                            "state": "DONE",
                        },
                    },
                    {
                        "event": "result",
                        "result": {"status": "DONE", "usage": {"total_tokens": 80}},
                    },
                ]
            )

        with (
            patch.object(agy, "extract_latest_turn_thinking", return_value=""),
            patch.object(agy, "create_agy_subprocess_exec", side_effect=_fake_exec),
        ):
            events = [
                ev
                async for ev in agy.stream_agy_turn(
                    chat_id=chat["id"],
                    kind="chat",
                    project_name="",
                    model="claude-opus-4-6-thinking",
                    access_mode="read_only",
                    prompt=prompt_mid,
                    attachments=atts,
                    user=self.admin,
                    agy_conversation_id=conv_id,
                    history_messages=hist_with_interrupted,
                    initial_content="Проверил первый скриншот, перехожу ко второму.",
                    initial_tool_calls=[
                        {"step_index": 0, "state": "DONE", "name": "read_file", "parameters": {"Path": atts[0]["disk_path"]}}
                    ],
                    is_continue_turn=True,
                )
            ]

        self.assertTrue(any(e.get("type") == "done" for e in events))
        self.assertEqual(len(captured_cmds), 1)
        p_arg = captured_cmds[0][captured_cmds[0].index("-p") + 1]
        self.assertIn("Исходный запрос пользователя в этом ходе", p_arg)
        self.assertIn("Проверил первый скриншот, перехожу ко второму.", p_arg)
        for att in atts:
            self.assertIn(att["disk_path"], p_arg)

    async def test_3_parity_claude_codex_and_openrouter(self) -> None:
        """Parity across `claude`, `codex`, and `openrouter` engines on `continue_turn`."""
        # --- A. Claude Code with active `claude_session_id` ---
        cc_acc = await db.upsert_user_claude_account(
            "admin",
            raw_credentials_json=json.dumps(
                {"claudeAiOauth": {"accessToken": "tok-cc", "refreshToken": "ref-cc"}}
            ),
            email="cc_v184@example.test",
        )
        await db.activate_user_claude_account("admin", cc_acc["id"])

        claude_chat = await db.create_chat(
            title="Claude Continue",
            kind="chat",
            access_mode="read_only",
            model="claude-code:sonnet@high",
            owner_id="admin",
        )
        await db.update_chat(
            claude_chat["id"],
            claude_session_id="sess_claude_existing_v184",
            claude_account_id=cc_acc["id"],
            last_engine="claude",
        )
        await db.add_message(
            claude_chat["id"],
            user_id="admin",
            role="user",
            content="Ход 1 Claude",
            status="done",
        )
        await db.add_message(
            claude_chat["id"],
            user_id="admin",
            role="assistant",
            content="Ответ 1 Claude",
            model="claude-code:sonnet@high",
            status="done",
        )
        _, cc_atts = self._make_chat_png_attachments(
            claude_chat, ["cc_screen1.png", "cc_screen2.png"]
        )
        cc_orig_prompt = "Разбери ошибку TLS на обоих скриншотах Claude."
        await db.add_message(
            claude_chat["id"],
            user_id="admin",
            role="user",
            content=cc_orig_prompt,
            attachments=cc_atts,
            status="done",
        )
        cc_cancelled = await db.add_message(
            claude_chat["id"],
            user_id="admin",
            role="assistant",
            content="",
            model="claude-code:sonnet@high",
            status="cancelled",
        )

        cc_spawned: list[tuple[list[str], _FakeSubprocess]] = []

        async def _fake_claude_spawn(argv: list[str], env: dict[str, str], cwd: Path) -> _FakeSubprocess:
            proc = _FakeSubprocess(
                [
                    {"type": "system", "subtype": "init", "session_id": "sess_claude_existing_v184"},
                    {
                        "type": "assistant",
                        "message": {
                            "content": [
                                {"type": "text", "text": "Ошибка TLS разобрана по двум скриншотам."}
                            ]
                        },
                    },
                    {
                        "type": "result",
                        "subtype": "success",
                        "is_error": False,
                        "session_id": "sess_claude_existing_v184",
                        "usage": {"input_tokens": 100, "output_tokens": 40},
                    },
                ]
            )
            cc_spawned.append((list(argv), proc))
            return proc

        with patch.object(claude, "_spawn", side_effect=_fake_claude_spawn):
            await main._run_turn_task_inner(
                chat_id=claude_chat["id"],
                prompt=cc_orig_prompt,
                attachments=cc_atts,
                override_model="claude-code:sonnet@high",
                override_access_mode="read_only",
                trigger_user=self.admin,
                resume_message_id=int(cc_cancelled["id"]),
            )

        self.assertEqual(len(cc_spawned), 1)
        cc_argv, cc_proc = cc_spawned[0]
        self.assertIn("--resume", cc_argv)
        self.assertEqual(cc_argv[cc_argv.index("--resume") + 1], "sess_claude_existing_v184")
        cc_sent_prompt = cc_proc.stdin.text
        self.assertIn(cc_orig_prompt, cc_sent_prompt)
        for att in cc_atts:
            self.assertIn(att["disk_path"], cc_sent_prompt)

        # --- B. Codex with active `codex_thread_id` ---
        first_cg = await db.upsert_user_chatgpt_account(
            "admin",
            raw_auth_json=_make_auth_json_str("cg1@example.test", "cg1@example.test", "plus"),
            email="cg1@example.test",
        )
        await db.upsert_user_chatgpt_account(
            "admin",
            raw_auth_json=_make_auth_json_str("cg2@example.test", "cg2@example.test", "plus"),
            email="cg2@example.test",
        )
        await db.activate_user_chatgpt_account("admin", first_cg["id"])

        codex_chat = await db.create_chat(
            title="Codex Continue",
            kind="chat",
            access_mode="read_only",
            model="codex:gpt-5.4-mini@low",
            owner_id="admin",
        )
        _, cx_atts = self._make_chat_png_attachments(codex_chat, ["codex_diag.png"])
        mock_codex = self.root / "mock_codex_v184.py"
        mock_codex.write_text(MOCK_CODEX_CLI_SCRIPT, encoding="utf-8")

        orig_build_items = codex._build_turn_input_items
        seen_early: list[tuple[str, list[str]]] = []

        def _spy_early(prompt_text: str, atts_in: Any):
            seen_early.append((prompt_text, [a.get("name") for a in (atts_in or [])]))
            return orig_build_items(prompt_text, atts_in)

        early_codex_prompt = agy._build_continue_turn_prompt(
            "",
            was_cancelled=True,
            original_user_prompt="Проверь схему подключения на codex_diag.png",
            has_tool_progress=False,
        )
        with (
            patch.dict(os.environ, {"HUB_CODEX_BIN": str(mock_codex)}),
            patch.object(codex, "_build_turn_input_items", side_effect=_spy_early),
        ):
            _ = [
                e
                async for e in codex.stream_codex_turn(
                    chat_id=codex_chat["id"],
                    kind="chat",
                    project_name="",
                    model="codex:gpt-5.4-mini@low",
                    access_mode="read_only",
                    prompt=early_codex_prompt,
                    attachments=cx_atts,
                    user=self.admin,
                    codex_thread_id="thr_existing_early",
                    codex_account_id=first_cg["id"],
                    history_messages=[],
                    initial_content="",
                    initial_tool_calls=[],
                    is_continue_turn=True,
                )
            ]
        # Early STOP (`initial_content=""`, `initial_tool_calls=[]`): attachments MUST be sent!
        self.assertGreaterEqual(len(seen_early), 1)
        self.assertEqual(seen_early[0][1], ["codex_diag.png"])
        self.assertIn("Проверь схему подключения на codex_diag.png", seen_early[0][0])
        self.assertIn(cx_atts[0]["disk_path"], seen_early[0][0])

        # Mid-response STOP (`initial_content="partial"`): resumed thread skips duplicate localImage,
        # failover fresh thread on Account #2 re-attaches it!
        seen_partial: list[list[str]] = []

        def _spy_partial(prompt_text: str, atts_in: Any):
            seen_partial.append([a.get("name") for a in (atts_in or [])])
            return orig_build_items(prompt_text, atts_in)

        with (
            patch.dict(
                os.environ,
                {
                    "HUB_CODEX_BIN": str(mock_codex),
                    "MOCK_EXHAUSTED_ACC_ID": "cg1@example.test",
                },
            ),
            patch.object(codex, "_build_turn_input_items", side_effect=_spy_partial),
        ):
            _ = [
                e
                async for e in codex.stream_codex_turn(
                    chat_id=codex_chat["id"],
                    kind="chat",
                    project_name="",
                    model="codex:gpt-5.4-mini@low",
                    access_mode="read_only",
                    prompt="Продолжай",
                    attachments=cx_atts,
                    user=self.admin,
                    codex_thread_id="thr_existing_partial",
                    codex_account_id=first_cg["id"],
                    history_messages=[],
                    initial_content="partial",
                    initial_tool_calls=[],
                    is_continue_turn=True,
                )
            ]
        self.assertEqual(seen_partial, [[], ["codex_diag.png"]])

        # --- C. OpenRouter `build_openrouter_messages` ---
        or_chat = await db.create_chat(
            title="OpenRouter Continue",
            kind="chat",
            access_mode="read_only",
            model="openrouter:openai/gpt-4o-mini",
            owner_id="admin",
        )
        _, or_atts = self._make_chat_png_attachments(or_chat, ["or_a.png", "or_b.png"])

        hist_early_stop = [
            {"id": 1, "role": "user", "content": "Ход 1 OR", "status": "done"},
            {"id": 2, "role": "assistant", "content": "Ответ 1 OR", "status": "done"},
            {
                "id": 3,
                "role": "user",
                "content": "Разбери эти 2 скриншота OpenRouter",
                "status": "done",
            },
            {
                "id": 4,
                "role": "assistant",
                "content": "*(Генерация остановлена пользователем)*",
                "status": "cancelled",
            },
        ]
        or_early_prompt = agy._build_continue_turn_prompt(
            "",
            was_cancelled=True,
            original_user_prompt="Разбери эти 2 скриншота OpenRouter",
            has_tool_progress=False,
        )
        msgs_or_early, has_img_early = openrouter_engine.build_openrouter_messages(
            system_prompt="SYS",
            history_messages=hist_early_stop,
            compacted_up_to_msg_id=0,
            current_prompt=or_early_prompt,
            attachments=or_atts,
            is_continue_turn=True,
            initial_content="",
        )
        self.assertTrue(has_img_early)
        # Roles MUST alternate cleanly: system -> user(1) -> assistant(2) -> user(3 multimodal)
        self.assertEqual(
            [m["role"] for m in msgs_or_early],
            ["system", "user", "assistant", "user"],
        )
        last_u = msgs_or_early[-1]["content"]
        self.assertIsInstance(last_u, list)
        img_parts_early = [p for p in last_u if isinstance(p, dict) and p.get("type") == "image_url"]
        txt_parts_early = [p.get("text", "") for p in last_u if isinstance(p, dict) and p.get("type") == "text"]
        self.assertEqual(len(img_parts_early), 2)
        self.assertIn("Разбери эти 2 скриншота OpenRouter", "\n".join(txt_parts_early))
        self.assertNotIn("Генерация остановлена", json.dumps(msgs_or_early, ensure_ascii=False))

        # Mid-response STOP in OpenRouter: images attached to `orig_user_msg`, clean partial assistant
        # message in the middle, final continue instruction is plain text (no duplicate base64!)
        hist_partial_stop = [
            {"id": 1, "role": "user", "content": "Ход 1 OR", "status": "done"},
            {"id": 2, "role": "assistant", "content": "Ответ 1 OR", "status": "done"},
            {
                "id": 3,
                "role": "user",
                "content": "Разбери эти 2 скриншота OpenRouter",
                "status": "done",
            },
            {
                "id": 4,
                "role": "assistant",
                "content": "На первом скриншоте видно...\n\n*(Генерация остановлена пользователем)*",
                "status": "cancelled",
            },
        ]
        or_partial_prompt = agy._build_continue_turn_prompt(
            "На первом скриншоте видно...",
            was_cancelled=True,
            original_user_prompt="Разбери эти 2 скриншота OpenRouter",
            has_tool_progress=False,
        )
        msgs_or_partial, has_img_partial = openrouter_engine.build_openrouter_messages(
            system_prompt="SYS",
            history_messages=hist_partial_stop,
            compacted_up_to_msg_id=0,
            current_prompt=or_partial_prompt,
            attachments=or_atts,
            is_continue_turn=True,
            initial_content="На первом скриншоте видно...",
        )
        self.assertTrue(has_img_partial)
        self.assertEqual(
            [m["role"] for m in msgs_or_partial],
            ["system", "user", "assistant", "user", "assistant", "user"],
        )
        orig_u_content = msgs_or_partial[3]["content"]
        self.assertIsInstance(orig_u_content, list)
        orig_u_imgs = [p for p in orig_u_content if isinstance(p, dict) and p.get("type") == "image_url"]
        self.assertEqual(len(orig_u_imgs), 2)
        self.assertEqual(msgs_or_partial[4]["content"], "На первом скриншоте видно...")
        # Final continue instruction must be plain text string with ZERO duplicate base64!
        self.assertIsInstance(msgs_or_partial[5]["content"], str)
        self.assertIn("СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА", msgs_or_partial[5]["content"])
        self.assertNotIn("data:image/", msgs_or_partial[5]["content"])
        # Total image_url entries across all messages == 2 (never duplicated!)
        total_img_parts = sum(
            len([p for p in m["content"] if isinstance(p, dict) and p.get("type") == "image_url"])
            for m in msgs_or_partial
            if isinstance(m.get("content"), list)
        )
        self.assertEqual(total_img_parts, 2)


if __name__ == "__main__":
    unittest.main()
