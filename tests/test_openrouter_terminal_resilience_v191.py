"""
Isolated automated regression tests for ZeroHub v=191:
Resilient Windows PowerShell 5.1 host terminal execution for OpenRouter agents
(PATH `.venv`, `&&`/`||` translation, `python3` WindowsApps guard, UTF-8/CP866/CP1251 decoding,
honest `exit_code` step status), resynced `system_prompt` + project `tools_unavailable` step,
multi-round DeepSeek `reasoning_content`/`reasoning_details` preservation,
collision-safe streaming `tool_calls` assembly, resilient Windows-path & concatenated JSON parsing,
DSML / `<tool_call>` fallback interception, and direct command counting in HQ return reports.

Runs 100% inside `tempfile.TemporaryDirectory()` — NEVER touches live `data/hub.db`.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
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
    agy_engine,
    config,
    database,
    main as hub_main,
    openrouter_engine,
    openrouter_service,
    proxy_router,
)


def _run(coro):
    return asyncio.run(coro)


class TestOpenRouterTerminalResilienceV191(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hub_v191_")
        self.tmp_root = Path(self._tmp.name)
        self.test_db = self.tmp_root / "hub_test_v191.db"
        self.users_dir = self.tmp_root / "users"
        self.projects_root = self.tmp_root / "projects"
        self.shared_dir = self.tmp_root / "shared_projects"
        self.cli_homes = self.tmp_root / "cli_homes"
        for d in (self.users_dir, self.projects_root, self.shared_dir, self.cli_homes):
            d.mkdir(parents=True, exist_ok=True)

        self._orig_db = database.DB_PATH
        self._orig_cfg_db = config.DB_PATH
        self._orig_users = config.USERS_DIR
        self._orig_proj = config.PROJECTS_ROOT
        self._orig_shared = config.SHARED_PROJECTS_DIR
        self._orig_cli_homes = config.CLI_HOMES_DIR
        self._orig_cache = {
            "fetched_at": openrouter_service._MODELS_CACHE["fetched_at"],
            "items": list(openrouter_service._MODELS_CACHE["items"]),
            "by_id": dict(openrouter_service._MODELS_CACHE["by_id"]),
        }

        database.DB_PATH = self.test_db
        config.DB_PATH = self.test_db
        config.USERS_DIR = self.users_dir
        config.PROJECTS_ROOT = self.projects_root
        config.SHARED_PROJECTS_DIR = self.shared_dir
        config.CLI_HOMES_DIR = self.cli_homes

        _run(database.init_db())
        self.admin_user = _run(database.get_user_by_id("admin"))
        assert self.admin_user is not None

        _run(
            database.upsert_user_openrouter_config(
                "admin",
                new_api_key="dummy-openrouter-test-key-v191-01",
                is_enabled=True,
                cached_status={"credits_remaining": 10.0, "limit_remaining": 50.0},
            )
        )

    def tearDown(self) -> None:
        agy_engine.ACTIVE_RUNS.clear()
        openrouter_service._MODELS_CACHE["fetched_at"] = self._orig_cache["fetched_at"]
        openrouter_service._MODELS_CACHE["items"] = self._orig_cache["items"]
        openrouter_service._MODELS_CACHE["by_id"] = self._orig_cache["by_id"]
        database.DB_PATH = self._orig_db
        config.DB_PATH = self._orig_cfg_db
        config.USERS_DIR = self._orig_users
        config.PROJECTS_ROOT = self._orig_proj
        config.SHARED_PROJECTS_DIR = self._orig_shared
        config.CLI_HOMES_DIR = self._orig_cli_homes
        self._tmp.cleanup()

    def _seed_catalog(self, raw_models: list[dict[str, Any]]) -> list[dict[str, Any]]:
        norm = [openrouter_service._normalize_catalog_model(r) for r in raw_models]
        items = [x for x in norm if x is not None]
        openrouter_service._MODELS_CACHE["items"] = items
        openrouter_service._MODELS_CACHE["by_id"] = {x["id"].lower(): x for x in items}
        openrouter_service._MODELS_CACHE["fetched_at"] = 10**12
        return items

    def _make_project(self, name: str = "ResilienceProj") -> Path:
        proj_dir = self.projects_root / name
        proj_dir.mkdir(parents=True, exist_ok=True)
        return proj_dir

    # ------------------------------------------------------------------
    # Test 01: Windows PowerShell chains, .venv PATH, python3, encoding & honest exit_code status
    # ------------------------------------------------------------------
    def test_01_windows_powershell_chains_venv_python3_encoding_and_exit_status(self) -> None:
        proj_dir = self._make_project("WinShellProj")
        sub_dir = proj_dir / "sub"
        sub_dir.mkdir(parents=True, exist_ok=True)
        (sub_dir / "script.py").write_text(
            'import os, sys\nprint("SUB_PY3_OK", os.path.basename(os.getcwd()), "Привет мир!")\n',
            encoding="utf-8",
        )

        # Create a project `.venv/Scripts` (or `.venv/bin`) probe tool to confirm PATH priority
        venv_bin = proj_dir / ".venv" / ("Scripts" if os.name == "nt" else "bin")
        venv_bin.mkdir(parents=True, exist_ok=True)
        if os.name == "nt":
            probe_cmd = venv_bin / "hub_venv_probe.cmd"
            probe_cmd.write_text("@echo VENV_PATH_PROBE_OK\r\n", encoding="ascii")
        else:
            probe_cmd = venv_bin / "hub_venv_probe"
            probe_cmd.write_text("#!/bin/sh\necho VENV_PATH_PROBE_OK\n", encoding="utf-8")
            probe_cmd.chmod(0o755)

        # 1) Verify schema & system prompt explicitly mention shell details
        schema = openrouter_engine._build_run_command_openai_schema()
        fn_desc = schema["function"]["description"]
        cmd_desc = schema["function"]["parameters"]["properties"]["command"]["description"]
        if os.name == "nt":
            self.assertIn("Windows PowerShell 5.1", fn_desc)
            self.assertIn(".venv\\Scripts", fn_desc)
            self.assertIn("curl.exe", fn_desc)
            self.assertIn("Windows PowerShell 5.1", cmd_desc)
        else:
            self.assertIn("bash -lc", fn_desc)

        sys_prompt_on = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="project",
            access_mode="full_access",
            execution_contour="host",
            project_name="WinShellProj",
            project_dir=proj_dir,
            allowed_tool_names=["read_file", "run_command", "host_service_ctl"],
            tools_enabled=True,
        )
        if os.name == "nt":
            self.assertIn("Windows PowerShell 5.1", sys_prompt_on)
            self.assertIn("curl.exe", sys_prompt_on)

        # 2) Verify `_split_unquoted_shell_chain` quote/nesting/cmd-c safety
        self.assertEqual(
            openrouter_engine._split_unquoted_shell_chain('echo "a && b"'),
            [(None, 'echo "a && b"')],
        )
        self.assertEqual(
            openrouter_engine._split_unquoted_shell_chain("echo 'a || b'"),
            [(None, "echo 'a || b'")],
        )
        self.assertEqual(
            openrouter_engine._split_unquoted_shell_chain('cmd /c "echo a && echo b"'),
            [(None, 'cmd /c "echo a && echo b"')],
        )
        self.assertEqual(
            openrouter_engine._split_unquoted_shell_chain('cmd.exe /c "echo a && echo b" && echo c'),
            [(None, 'cmd.exe /c "echo a && echo b"'), ("&&", "echo c")],
        )
        self.assertEqual(
            openrouter_engine._split_unquoted_shell_chain("cd sub && python3 script.py || echo fail"),
            [(None, "cd sub"), ("&&", "python3 script.py"), ("||", "echo fail")],
        )

        # 3) Verify `_decode_console_bytes` across UTF-8 (with BOM), CP866 & CP1251 without replacement chars
        utf8_bom_sample = "\ufeffПривет, UTF-8 тест!".encode("utf-8")
        self.assertEqual(openrouter_engine._decode_console_bytes(utf8_bom_sample), "Привет, UTF-8 тест!")

        if os.name == "nt":
            cp866_sample = "Система не может найти указанный путь".encode("cp866")
            dec_866 = openrouter_engine._decode_console_bytes(cp866_sample)
            self.assertEqual(dec_866, "Система не может найти указанный путь")
            self.assertNotIn("\ufffd", dec_866)

            cp1251_sample = "Ошибка: файл не найден, проверьте путь".encode("cp1251")
            dec_1251 = openrouter_engine._decode_console_bytes(cp1251_sample)
            self.assertEqual(dec_1251, "Ошибка: файл не найден, проверьте путь")
            self.assertNotIn("\ufffd", dec_1251)
            self.assertFalse(any(0x2500 <= ord(c) <= 0x257F for c in dec_1251))

            cp1251_lower = "привет мир тест".encode("cp1251")
            self.assertEqual(openrouter_engine._decode_console_bytes(cp1251_lower), "привет мир тест")

        # 4) Execute real host commands via `_execute_host_run_command`
        dummy_state = SimpleNamespace(cancelled=False, process=None)

        # (a) `cd sub && python3 script.py`
        ok_chain, out_chain = _run(
            openrouter_engine._execute_host_run_command(
                command="cd sub && python3 script.py",
                workdir=".",
                timeout_sec=30,
                project_dir=proj_dir,
                extra_dirs=None,
                run_state=dummy_state,
            )
        )
        self.assertTrue(ok_chain, out_chain)
        self.assertIn("exit_code=0", out_chain)
        self.assertIn("SUB_PY3_OK sub Привет мир!", out_chain)
        self.assertNotIn("\ufffd", out_chain)

        # (b) Stopping second command on `exit 2 && ...` and non-zero Python exit
        ok_stop, out_stop = _run(
            openrouter_engine._execute_host_run_command(
                command="exit 2 && echo SHOULD_NOT_RUN",
                workdir=".",
                timeout_sec=30,
                project_dir=proj_dir,
                extra_dirs=None,
                run_state=dummy_state,
            )
        )
        self.assertFalse(ok_stop, out_stop)
        self.assertIn("exit_code=2", out_stop)
        self.assertNotIn("SHOULD_NOT_RUN", out_stop)

        # (c) `||` branch triggers on failure (both process exit code and cmdlet failure)
        ok_or, out_or = _run(
            openrouter_engine._execute_host_run_command(
                command='python -c "import sys; sys.exit(2)" || echo OR_FALLBACK_OK',
                workdir=".",
                timeout_sec=30,
                project_dir=proj_dir,
                extra_dirs=None,
                run_state=dummy_state,
            )
        )
        self.assertTrue(ok_or, out_or)
        self.assertIn("exit_code=0", out_or)
        self.assertIn("OR_FALLBACK_OK", out_or)

        ok_cd_or, out_cd_or = _run(
            openrouter_engine._execute_host_run_command(
                command="cd __missing_sub_dir_xyz__ || echo CD_FALLBACK_OK",
                workdir=".",
                timeout_sec=30,
                project_dir=proj_dir,
                extra_dirs=None,
                run_state=dummy_state,
            )
        )
        self.assertTrue(ok_cd_or, out_cd_or)
        self.assertIn("exit_code=0", out_cd_or)
        self.assertIn("CD_FALLBACK_OK", out_cd_or)

        # (d) `.venv/Scripts` prepended in PATH
        probe_exec = "hub_venv_probe.cmd" if os.name == "nt" else "hub_venv_probe"
        ok_venv, out_venv = _run(
            openrouter_engine._execute_host_run_command(
                command=probe_exec,
                workdir=".",
                timeout_sec=30,
                project_dir=proj_dir,
                extra_dirs=None,
                run_state=dummy_state,
            )
        )
        self.assertTrue(ok_venv, out_venv)
        self.assertIn("VENV_PATH_PROBE_OK", out_venv)

        # (e) Preserving `&&` inside quotes
        ok_quoted, out_quoted = _run(
            openrouter_engine._execute_host_run_command(
                command='echo "a && b"',
                workdir=".",
                timeout_sec=30,
                project_dir=proj_dir,
                extra_dirs=None,
                run_state=dummy_state,
            )
        )
        self.assertTrue(ok_quoted, out_quoted)
        self.assertIn("a && b", out_quoted)

        # (f) Honest step status inside `stream_openrouter_turn`: done for exit_code=0, error for exit_code!=0
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="WinShellProj",
                project_path=str(proj_dir),
                title="Exit Status Check",
                model="openrouter:qwen/qwen3-coder",
                access_mode="full_access",
            )
        )
        captured_round2_msgs: list[dict[str, Any]] = []
        r_num = 0

        async def mock_sse_exit_status(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal r_num
            r_num += 1
            if r_num == 1:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_ok",
                                            "type": "function",
                                            "function": {
                                                "name": "run_command",
                                                "arguments": json.dumps({"command": "echo STEP_OK"}),
                                            },
                                        },
                                        {
                                            "index": 1,
                                            "id": "tc_fail",
                                            "type": "function",
                                            "function": {
                                                "name": "run_command",
                                                "arguments": json.dumps(
                                                    {"command": 'python -c "import sys; print(\'FAIL_DIAG\'); sys.exit(3)"'}
                                                ),
                                            },
                                        },
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    },
                )
                yield ("eof", None)
            else:
                captured_round2_msgs.extend(payload.get("messages") or [])
                yield ("chunk", {"choices": [{"delta": {"content": "Проверено."}, "finish_reason": "stop"}]})
                yield ("eof", None)

        async def run_exit_turn():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_exit_status),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="WinShellProj",
                    model="openrouter:qwen/qwen3-coder",
                    access_mode="full_access",
                    prompt="Запусти две команды",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                    execution_mode="host",
                ):
                    evs.append(ev)
            return evs

        evs = _run(run_exit_turn())
        final_steps = [e["step"] for e in evs if e["type"] == "tool_step" and e["step"]["status"] != "running"]
        ok_step = next(s for s in final_steps if s["id"] == "tc_ok")
        fail_step = next(s for s in final_steps if s["id"] == "tc_fail")
        self.assertEqual(ok_step["status"], "done")
        self.assertEqual(fail_step["status"], "error")
        self.assertIn("exit_code=3", fail_step["result_preview"])

        # Model still received full failing tool output in `role: "tool"` for self-correction
        tool_msgs = [m for m in captured_round2_msgs if m.get("role") == "tool"]
        fail_tool_msg = next(m for m in tool_msgs if m.get("tool_call_id") == "tc_fail")
        self.assertIn("exit_code=3", fail_tool_msg["content"])
        self.assertIn("FAIL_DIAG", fail_tool_msg["content"])

    # ------------------------------------------------------------------
    # Test 02: Tools unsupported -> resyncs messages[0] and emits project diagnostic step
    # ------------------------------------------------------------------
    def test_02_tools_unsupported_resyncs_system_prompt_and_emits_project_step(self) -> None:
        proj_dir = self._make_project("NoToolsProj")
        self._seed_catalog(
            [
                {
                    "id": "vendor/no-tools-model",
                    "name": "Vendor: No Tools Model",
                    "created": 1770000000,
                    "context_length": 128000,
                    "pricing": {"prompt": "0.0000005", "completion": "0.000001"},
                    "top_provider": {"context_length": 128000, "max_completion_tokens": 8192, "is_moderated": False},
                    "supported_parameters": ["temperature"],
                },
                {
                    "id": "vendor/runtime-no-tools",
                    "name": "Vendor: Runtime No Tools",
                    "created": 1770000001,
                    "context_length": 128000,
                    "pricing": {"prompt": "0.0000005", "completion": "0.000001"},
                    "top_provider": {"context_length": 128000, "max_completion_tokens": 8192, "is_moderated": False},
                    "supported_parameters": ["tools", "tool_choice"],
                },
            ]
        )

        chat_proj = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="NoToolsProj",
                project_path=str(proj_dir),
                title="Project No Tools",
                model="openrouter:vendor/no-tools-model",
                access_mode="full_access",
            )
        )

        # (A) Catalog `supports_tools == False` in project `full_access`
        cat_payloads: list[dict[str, Any]] = []

        async def mock_sse_cat_notools(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            cat_payloads.append(dict(payload))
            yield ("chunk", {"choices": [{"delta": {"content": "Предупреждаю: терминал недоступен."}, "finish_reason": "stop"}]})
            yield ("eof", None)

        async def run_cat_notools():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_cat_notools),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat_proj["id"],
                    kind="project",
                    project_name="NoToolsProj",
                    model="openrouter:vendor/no-tools-model",
                    access_mode="full_access",
                    prompt="Запусти тесты",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                    execution_mode="host",
                ):
                    evs.append(ev)
            return evs

        evs_a = _run(run_cat_notools())
        self.assertEqual(len(cat_payloads), 1)
        self.assertNotIn("tools", cat_payloads[0])
        sys_a = cat_payloads[0]["messages"][0]["content"]
        self.assertNotIn("run_command", sys_a)
        self.assertNotIn("write_file", sys_a)
        self.assertIn("не поддерживает вызов инструментов", sys_a)

        unavail_steps_a = [e["step"] for e in evs_a if e["type"] == "tool_step" and e["step"]["name"] == "tools_unavailable"]
        self.assertEqual(len(unavail_steps_a), 1)
        self.assertEqual(unavail_steps_a[0]["status"], "error")
        self.assertEqual(unavail_steps_a[0]["title"], "Инструменты недоступны для модели")
        self.assertIn("vendor/no-tools-model", unavail_steps_a[0]["summary"])
        self.assertIn("🔧", unavail_steps_a[0]["error"])

        # (B) Runtime HTTP 404 "No endpoints found that support tool use" on round 0 in project `full_access`
        rt_payloads: list[dict[str, Any]] = []
        rt_attempt = 0

        async def mock_sse_rt_notools(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal rt_attempt
            rt_attempt += 1
            rt_payloads.append(dict(payload))
            if rt_attempt == 1:
                yield ("http_error", (404, {"error": {"message": "No endpoints found that support tool use"}}))
                return
            yield ("chunk", {"choices": [{"delta": {"content": "Ответ без инструментов."}, "finish_reason": "stop"}]})
            yield ("eof", None)

        async def run_rt_notools():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_rt_notools),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat_proj["id"],
                    kind="project",
                    project_name="NoToolsProj",
                    model="openrouter:vendor/runtime-no-tools",
                    access_mode="full_access",
                    prompt="Запусти тесты",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                    execution_mode="host",
                ):
                    evs.append(ev)
            return evs

        evs_b = _run(run_rt_notools())
        self.assertEqual(len(rt_payloads), 2)
        self.assertIn("tools", rt_payloads[0])
        self.assertIn("run_command", rt_payloads[0]["messages"][0]["content"])
        # Retry payload MUST have no tools AND resynced system prompt without `run_command` / `write_file`
        self.assertNotIn("tools", rt_payloads[1])
        sys_b_retry = rt_payloads[1]["messages"][0]["content"]
        self.assertNotIn("run_command", sys_b_retry)
        self.assertNotIn("write_file", sys_b_retry)
        self.assertIn("не поддерживает вызов инструментов", sys_b_retry)

        unavail_steps_b = [e["step"] for e in evs_b if e["type"] == "tool_step" and e["step"]["name"] == "tools_unavailable"]
        self.assertEqual(len(unavail_steps_b), 1)
        self.assertEqual(unavail_steps_b[0]["status"], "error")
        self.assertIn("vendor/runtime-no-tools", unavail_steps_b[0]["result_preview"])

        # (C) Plain chat (`kind="chat"`, `read_only`) -> silent fallback, NO `tools_unavailable` step
        chat_plain = _run(
            database.create_chat(
                owner_id="admin",
                kind="chat",
                title="Plain Silent Fallback",
                model="openrouter:vendor/runtime-no-tools",
            )
        )
        plain_attempt = 0

        async def mock_sse_plain_rt(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal plain_attempt
            plain_attempt += 1
            if plain_attempt == 1:
                yield ("http_error", (404, {"error": {"message": "No endpoints found that support tool use"}}))
                return
            yield ("chunk", {"choices": [{"delta": {"content": "Обычный чат ок."}, "finish_reason": "stop"}]})
            yield ("eof", None)

        async def run_plain_silent():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_plain_rt),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat_plain["id"],
                    kind="chat",
                    project_name="",
                    model="openrouter:vendor/runtime-no-tools",
                    access_mode="read_only",
                    prompt="Привет",
                    user=self.admin_user,
                ):
                    evs.append(ev)
            return evs

        evs_c = _run(run_plain_silent())
        self.assertEqual([e for e in evs_c if e["type"] == "tool_step"], [])
        done_c = next(e for e in evs_c if e["type"] == "done")
        self.assertEqual(done_c["tool_calls"], [])
        self.assertEqual(done_c["content"], "Обычный чат ок.")

    # ------------------------------------------------------------------
    # Test 03: DeepSeek multi-round `reasoning` + `reasoning_content` + `reasoning_details`
    # ------------------------------------------------------------------
    def test_03_deepseek_multi_round_reasoning_content_preserved(self) -> None:
        proj_dir = self._make_project("DeepSeekProj")
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="DeepSeekProj",
                project_path=str(proj_dir),
                title="DeepSeek Multi-Round",
                model="openrouter:deepseek/deepseek-v3.2@high",
                access_mode="full_access",
            )
        )
        captured_payloads: list[dict[str, Any]] = []
        round_no = 0

        async def mock_sse_deepseek(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal round_no
            round_no += 1
            captured_payloads.append(json.loads(json.dumps(payload)))
            if round_no == 1:
                yield (
                    "chunk",
                    {
                        "id": "gen-ds-1",
                        "model": "deepseek/deepseek-v3.2",
                        "choices": [
                            {
                                "delta": {
                                    "reasoning": "Проверю вывод Python в терминале. ",
                                    "reasoning_details": [
                                        {"type": "reasoning.text", "text": "Проверю вывод Python в терминале. "}
                                    ],
                                }
                            }
                        ],
                    },
                )
                yield (
                    "chunk",
                    {
                        "id": "gen-ds-1",
                        "choices": [
                            {
                                "delta": {
                                    "reasoning": "Запускаю run_command.",
                                    "reasoning_details": [
                                        {"type": "reasoning.encrypted", "data": "enc_sig_xyz"}
                                    ],
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_ds_cmd_1",
                                            "type": "function",
                                            "function": {
                                                "name": "run_command",
                                                "arguments": json.dumps({"command": "echo DS_MULTI_OK"}),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                    },
                )
                yield ("eof", None)
            else:
                yield (
                    "chunk",
                    {
                        "id": "gen-ds-2",
                        "choices": [
                            {"delta": {"content": "Команда завершилась успешно: DS_MULTI_OK"}, "finish_reason": "stop"}
                        ],
                    },
                )
                yield ("eof", None)

        async def run_ds():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_deepseek),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="DeepSeekProj",
                    model="openrouter:deepseek/deepseek-v3.2@high",
                    access_mode="full_access",
                    prompt="Проверь терминал",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                    execution_mode="host",
                ):
                    evs.append(ev)
            return evs

        evs = _run(run_ds())
        self.assertEqual(len(captured_payloads), 2)
        round2_msgs = captured_payloads[1]["messages"]
        asst_msg = next(m for m in round2_msgs if m.get("role") == "assistant")

        expected_reasoning = "Проверю вывод Python в терминале. Запускаю run_command."
        self.assertEqual(asst_msg.get("reasoning"), expected_reasoning)
        self.assertEqual(asst_msg.get("reasoning_content"), expected_reasoning)
        self.assertIsInstance(asst_msg.get("reasoning_details"), list)
        self.assertEqual(len(asst_msg["reasoning_details"]), 2)
        self.assertEqual(asst_msg["reasoning_details"][1]["data"], "enc_sig_xyz")

        # Verify no internal keys like `_provider_id` leak into `tool_calls`
        self.assertEqual(len(asst_msg["tool_calls"]), 1)
        tc0 = asst_msg["tool_calls"][0]
        self.assertEqual(set(tc0.keys()), {"id", "type", "function"})
        self.assertNotIn("_provider_id", tc0)
        self.assertEqual(tc0["id"], "call_ds_cmd_1")

        tool_msg = next(m for m in round2_msgs if m.get("role") == "tool")
        self.assertEqual(tool_msg["tool_call_id"], "call_ds_cmd_1")
        self.assertIn("DS_MULTI_OK", tool_msg["content"])

        done_ev = next(e for e in evs if e["type"] == "done")
        self.assertIn("DS_MULTI_OK", done_ev["content"])

    # ------------------------------------------------------------------
    # Test 04: Slot collision, repeated name, Windows-path JSON, concatenated JSON & DSML/`<tool_call>` fallback
    # ------------------------------------------------------------------
    def test_04_tool_calls_slot_collision_backslash_json_concat_and_dsml_fallback(self) -> None:
        proj_dir = self._make_project("ParserProj")
        (proj_dir / "a.py").write_text("ALPHA = 111\n", encoding="utf-8")
        (proj_dir / "b.py").write_text("BETA = 222\n", encoding="utf-8")

        # Unit check on `_parse_tool_arguments_resilient`
        bs_objs, bs_err = openrouter_engine._parse_tool_arguments_resilient(
            r'{"command": "D:\Project\.venv\Scripts\python.exe -V"}'
        )
        self.assertEqual(bs_err, "")
        self.assertEqual(bs_objs, [{"command": r"D:\Project\.venv\Scripts\python.exe -V"}])

        concat_objs, concat_err = openrouter_engine._parse_tool_arguments_resilient(
            '{"path":"a.py"}{"path":"b.py"}'
        )
        self.assertEqual(concat_err, "")
        self.assertEqual(concat_objs, [{"path": "a.py"}, {"path": "b.py"}])

        fenced_objs, fenced_err = openrouter_engine._parse_tool_arguments_resilient(
            '```json\n{"path": "a.py",}\n```'
        )
        self.assertEqual(fenced_err, "")
        self.assertEqual(fenced_objs, [{"path": "a.py"}])

        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="ParserProj",
                project_path=str(proj_dir),
                title="Collision & Fallback",
                model="openrouter:deepseek/deepseek-chat-v3-0324",
                access_mode="full_access",
            )
        )

        # (A) Missing `index` collision + repeated `name` + unescaped Windows backslash + concatenated `{...}{...}`
        seen_r2_a: list[dict[str, Any]] = []
        r_a = 0

        async def mock_sse_collision_and_json(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal r_a
            r_a += 1
            if r_a == 1:
                # 1) read_file with missing `index` and repeated `name` + concatenated args `{"path":"a.py"}{"path":"b.py"}`
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "id": "call_read_multi",
                                            "type": "function",
                                            "function": {"name": "read_file", "arguments": '{"path":"a.py"}'},
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                )
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "id": "call_read_multi",
                                            "type": "function",
                                            "function": {"name": "read_file", "arguments": '{"path":"b.py"}'},
                                        }
                                    ]
                                }
                            }
                        ]
                    },
                )
                # 2) Second tool call ALSO missing `index` with a different `id` and unescaped Windows path backslashes
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "id": "call_cmd_win",
                                            "type": "function",
                                            "function": {
                                                "name": "run_command",
                                                "arguments": r'{"command": "echo D:\Project\.venv\Scripts\python.exe"}',
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ]
                    },
                )
                yield ("eof", None)
            else:
                seen_r2_a.extend(payload.get("messages") or [])
                yield ("chunk", {"choices": [{"delta": {"content": "Все 3 вызова выполнены."}, "finish_reason": "stop"}]})
                yield ("eof", None)

        async def run_a():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_collision_and_json),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="ParserProj",
                    model="openrouter:deepseek/deepseek-chat-v3-0324",
                    access_mode="full_access",
                    prompt="Прочитай a.py, b.py и выведи путь",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                    execution_mode="host",
                ):
                    evs.append(ev)
            return evs

        evs_a = _run(run_a())
        steps_a = [e["step"] for e in evs_a if e["type"] == "tool_step" and e["step"]["status"] != "running"]
        self.assertEqual([s["name"] for s in steps_a], ["read_file", "read_file", "run_command"])
        self.assertTrue(all(s["status"] == "done" for s in steps_a), steps_a)

        asst_a = next(m for m in seen_r2_a if m.get("role") == "assistant")
        tool_msgs_a = [m for m in seen_r2_a if m.get("role") == "tool"]
        self.assertEqual(len(asst_a["tool_calls"]), 3)
        self.assertEqual(len(tool_msgs_a), 3)
        self.assertEqual(
            [tc["id"] for tc in asst_a["tool_calls"]],
            [tm["tool_call_id"] for tm in tool_msgs_a],
        )
        self.assertEqual(len({tc["id"] for tc in asst_a["tool_calls"]}), 3)
        self.assertIn("ALPHA = 111", tool_msgs_a[0]["content"])
        self.assertIn("BETA = 222", tool_msgs_a[1]["content"])
        self.assertIn(r"D:\Project\.venv\Scripts\python.exe", tool_msgs_a[2]["content"])

        # (B) Textual DeepSeek `<｜DSML｜function_calls>` fallback intercepted & stripped from final content
        r_dsml = 0

        async def mock_sse_dsml(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal r_dsml
            r_dsml += 1
            if r_dsml == 1:
                dsml_text = (
                    'Проверяю проект:\n'
                    '<｜DSML｜function_calls>\n'
                    '<｜DSML｜invoke name="run_command">\n'
                    '<｜DSML｜parameter name="command" string="true">echo DSML_INTERCEPT_OK</｜DSML｜parameter>\n'
                    '</｜DSML｜invoke>\n'
                    '</｜DSML｜function_calls>'
                )
                yield ("chunk", {"choices": [{"delta": {"content": dsml_text}, "finish_reason": "stop"}]})
                yield ("eof", None)
            else:
                yield ("chunk", {"choices": [{"delta": {"content": "\nРезультат: DSML_INTERCEPT_OK"}, "finish_reason": "stop"}]})
                yield ("eof", None)

        async def run_dsml():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_dsml),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="ParserProj",
                    model="openrouter:deepseek/deepseek-chat-v3-0324",
                    access_mode="full_access",
                    prompt="Выполни эхо через DSML",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                    execution_mode="host",
                ):
                    evs.append(ev)
            return evs

        evs_dsml = _run(run_dsml())
        steps_dsml = [e["step"] for e in evs_dsml if e["type"] == "tool_step" and e["step"]["status"] != "running"]
        self.assertEqual(len(steps_dsml), 1)
        self.assertEqual(steps_dsml[0]["name"], "run_command")
        self.assertEqual(steps_dsml[0]["status"], "done")
        self.assertIn("DSML_INTERCEPT_OK", steps_dsml[0]["result_preview"])
        done_dsml = next(e for e in evs_dsml if e["type"] == "done")
        self.assertNotIn("DSML", done_dsml["content"].replace("DSML_INTERCEPT_OK", ""))
        self.assertNotIn("<｜DSML｜", done_dsml["content"])
        self.assertIn("Результат: DSML_INTERCEPT_OK", done_dsml["content"])

        # (C) Textual `<tool_call>{...}</tool_call>` fallback intercepted & disallowed tools rejected
        r_ttag = 0

        async def mock_sse_tool_call_tag(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal r_ttag
            r_ttag += 1
            if r_ttag == 1:
                tag_text = '<tool_call>{"name": "run_command", "arguments": {"command": "echo TTAG_INTERCEPT_OK"}}</tool_call>'
                yield ("chunk", {"choices": [{"delta": {"content": tag_text}, "finish_reason": "stop"}]})
                yield ("eof", None)
            else:
                yield ("chunk", {"choices": [{"delta": {"content": "Готово: TTAG_INTERCEPT_OK"}, "finish_reason": "stop"}]})
                yield ("eof", None)

        async def run_ttag():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_tool_call_tag),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="ParserProj",
                    model="openrouter:deepseek/deepseek-chat-v3-0324",
                    access_mode="full_access",
                    prompt="Выполни эхо через tool_call",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                    execution_mode="host",
                ):
                    evs.append(ev)
            return evs

        evs_ttag = _run(run_ttag())
        steps_ttag = [e["step"] for e in evs_ttag if e["type"] == "tool_step" and e["step"]["status"] != "running"]
        self.assertEqual(len(steps_ttag), 1)
        self.assertEqual(steps_ttag[0]["name"], "run_command")
        self.assertEqual(steps_ttag[0]["status"], "done")
        self.assertIn("TTAG_INTERCEPT_OK", steps_ttag[0]["result_preview"])
        done_ttag = next(e for e in evs_ttag if e["type"] == "done")
        self.assertNotIn("<tool_call>", done_ttag["content"])
        self.assertEqual(done_ttag["content"], "Готово: TTAG_INTERCEPT_OK")

        # Disallowed tool inside `<tool_call>` must be ignored and untouched
        dis_calls, dis_clean = openrouter_engine._extract_textual_tool_calls_fallback(
            '<tool_call>{"name": "forbidden_tool", "arguments": {"x": 1}}</tool_call>',
            {"read_file", "run_command"},
        )
        self.assertEqual(dis_calls, [])
        self.assertIn("<tool_call>", dis_clean)

    # ------------------------------------------------------------------
    # Test 05: `_count_executed_commands_in_msg` counts direct OpenRouter service & sandbox tools
    # ------------------------------------------------------------------
    def test_05_hq_return_counts_direct_openrouter_service_and_sandbox_tools(self) -> None:
        msg_direct = {
            "tool_calls": [
                {"name": "read_file", "parameters": {"path": "app/main.py"}},
                {"name": "edit_file", "parameters": {"path": "app/main.py"}},
                {"name": "tools_unavailable", "parameters": {"model": "vendor/m"}},
                {"name": "run_command", "parameters": {"command": "pytest -q"}},
                {"name": "host_service_ctl", "parameters": {"action": "status", "name": "api"}},
                {"name": "sandbox_exec", "parameters": {"command": "pytest -q"}},
                {"name": "sandbox_service_ctl", "parameters": {"action": "logs", "name": "bot"}},
                {"name": "sandbox_reset", "parameters": {}},
            ]
        }
        self.assertEqual(hub_main._count_executed_commands_in_msg(msg_direct), 5)

        # Preserve MCP-prefixed and `call_mcp_tool` counting
        msg_mcp = {
            "tool_calls": [
                {"name": "mcp__hub_host__host_service_ctl", "parameters": {"action": "start"}},
                {"name": "mcp__hub_sandbox__sandbox_exec", "parameters": {"command": "ls"}},
                {"name": "call_mcp_tool", "parameters": {"ServerName": "hub_host", "ToolName": "host_service_ctl"}},
                {"name": "call_mcp_tool", "parameters": {"ServerName": "hub_sandbox", "ToolName": "sandbox_exec"}},
                {"name": "export_document", "parameters": {"filename": "out.docx"}},
            ]
        }
        self.assertEqual(hub_main._count_executed_commands_in_msg(msg_mcp), 4)


if __name__ == "__main__":
    unittest.main()
