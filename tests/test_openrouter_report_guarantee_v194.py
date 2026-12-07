"""
Isolated automated regression tests for ZeroHub v=194:
Guaranteed visible Markdown report delivery for direct OpenRouter agents (`openrouter:*`):
  1. Separate tool-round budgets (`60 / 5` for `read_only`, `35 / 3` for `write_files`/`full_access`),
     `MAX_AGENT_AUTO_NUDGES == 4`, and accurate budget reflection in `build_openrouter_agent_system_prompt()`.
  2. Protection against false `done` on disallowed or raw/truncated tool markup:
     - `capture_disallowed_known_tools=True` intercepts `<function_calls><invoke name="run_command">`
       in `read_only`, strips XML from visible text, returns RBAC refusal via `_execute_agent_tool()`,
       and allows the model to recover with allowed tools and a clean Markdown report.
     - Truncated `<｜tool▁calls▁begin｜>...` / `<tool_call>{...` after tool calls is stripped in ALL rounds,
       caught by `detect_unfinished_openrouter_turn()`, auto-nudged (and switched to `synthesis_mode`
       on `auto_nudges_used >= 2`), and NEVER produces a false `done` with empty or raw XML content.
  3. In-turn read-only tool caching (`read_file` / `grep_search`):
     - Identical calls reuse cached preview without hitting disk,
     - `_STATE_MUTATING_TOOLS` (`edit_file`, `write_file`, etc.) clear the cache,
     - 3 consecutive all-cached rounds in `read_only` trigger early `synthesis_mode` with final report.
  4. Stepped `reasoning.effort` reduction (`high -> medium -> low -> None`) and recovery from
     unclosed `<think>` (`_InlineThinkParser.ended_in_unclosed_think` -> `reason="unclosed_think"`
     -> clean visible Markdown report in `done`).

Runs 100% inside `tempfile.TemporaryDirectory()` — NEVER touches live `data/hub.db`, network, or GPU.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import tempfile
import unittest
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
    agy_engine,
    config,
    database,
    openrouter_engine,
    openrouter_service,
    proxy_router,
    workspace_mcp,
)


def _run(coro):
    return asyncio.run(coro)


class TestOpenRouterReportGuaranteeV194(unittest.TestCase):
    def setUp(self) -> None:
        self._live_db = ROOT_DIR / "data" / "hub.db"
        self._live_stat_before = (
            (self._live_db.stat().st_mtime_ns, self._live_db.stat().st_size)
            if self._live_db.exists()
            else None
        )

        self._tmp = tempfile.TemporaryDirectory(prefix="hub_v194_")
        self.tmp_root = Path(self._tmp.name)
        self.test_db = self.tmp_root / "hub_test_v194.db"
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
                new_api_key="dummy-openrouter-test-key-v194-01",
                is_enabled=True,
                cached_status={"credits_remaining": 20.0, "limit_remaining": 100.0},
            )
        )

        self._seed_catalog(
            [
                {
                    "id": "deepseek/deepseek-v4.1-flash-1017",
                    "name": "DeepSeek: V4.1 Flash",
                    "created": 1776000000,
                    "context_length": 163840,
                    "pricing": {"prompt": "0.0000003", "completion": "0.0000012"},
                    "top_provider": {
                        "context_length": 163840,
                        "max_completion_tokens": 32768,
                        "is_moderated": False,
                    },
                    "supported_parameters": ["reasoning", "tools", "tool_choice"],
                },
            ]
        )

    def tearDown(self) -> None:
        agy_engine.ACTIVE_RUNS.clear()
        database.close_db_pool_sync()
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

        if self._live_stat_before is not None:
            live_after = (self._live_db.stat().st_mtime_ns, self._live_db.stat().st_size)
            self.assertEqual(
                live_after,
                self._live_stat_before,
                "Live data/hub.db must NEVER be modified by tests",
            )

    def _seed_catalog(self, raw_models: list[dict[str, Any]]) -> list[dict[str, Any]]:
        norm = [openrouter_service._normalize_catalog_model(r) for r in raw_models]
        items = [x for x in norm if x is not None]
        openrouter_service._MODELS_CACHE["items"] = items
        openrouter_service._MODELS_CACHE["by_id"] = {x["id"].lower(): x for x in items}
        openrouter_service._MODELS_CACHE["fetched_at"] = 10**12
        return items

    def _make_project(self, name: str = "ZeroCastAudit") -> Path:
        proj_dir = self.projects_root / name
        proj_dir.mkdir(parents=True, exist_ok=True)
        return proj_dir

    # ------------------------------------------------------------------
    # Test 01: Separate round budgets (read_only 60/5 vs write/full 35/3) & system prompt
    # ------------------------------------------------------------------
    def test_01_readonly_vs_write_round_budget_and_system_prompt(self) -> None:
        self.assertEqual(openrouter_engine.MAX_AGENT_TOOL_ROUNDS, 35)
        self.assertEqual(openrouter_engine.AGENT_TOOL_ROUND_WARN_REMAINING, 3)
        self.assertEqual(openrouter_engine.MAX_READONLY_AGENT_TOOL_ROUNDS, 60)
        self.assertEqual(openrouter_engine.READONLY_TOOL_ROUND_WARN_REMAINING, 5)
        self.assertEqual(openrouter_engine.MAX_AGENT_AUTO_NUDGES, 4)

        self.assertEqual(openrouter_engine.resolve_openrouter_tool_round_budget("read_only"), (60, 5))
        self.assertEqual(openrouter_engine.resolve_openrouter_tool_round_budget("READ_ONLY"), (60, 5))
        self.assertEqual(openrouter_engine.resolve_openrouter_tool_round_budget("write_files"), (35, 3))
        self.assertEqual(openrouter_engine.resolve_openrouter_tool_round_budget("full_access"), (35, 3))
        self.assertEqual(openrouter_engine.resolve_openrouter_tool_round_budget(""), (35, 3))

        proj_dir = self._make_project("BudgetPromptProj")
        _run(
            database.upsert_user_openrouter_config(
                "admin",
                custom_rules="MCP_ONLY_CUSTOM_RULE_MUST_NOT_LEAK",
                agent_rules="DIRECT_AGENT_RULE_OK",
            )
        )
        bundle = _run(database.get_user_openrouter_secret_bundle("admin"))
        assert bundle is not None

        sys_ro = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="project",
            access_mode="read_only",
            execution_contour="files_only",
            project_name="BudgetPromptProj",
            project_dir=proj_dir,
            agent_rules=str(bundle["agent_rules"]),
            allowed_tool_names=["read_file", "grep_search", "list_dir", "find_by_name"],
            tools_enabled=True,
        )
        self.assertIn("60 инструментальных раундов", sys_ro)
        self.assertNotIn("35 инструментальных раундов", sys_ro)
        self.assertIn("DIRECT_AGENT_RULE_OK", sys_ro)
        self.assertNotIn("MCP_ONLY_CUSTOM_RULE_MUST_NOT_LEAK", sys_ro)
        self.assertLessEqual(len(sys_ro), 48_000)

        sys_wr = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="project",
            access_mode="write_files",
            execution_contour="files_only",
            project_name="BudgetPromptProj",
            project_dir=proj_dir,
            allowed_tool_names=["read_file", "write_file", "edit_file"],
            tools_enabled=True,
        )
        self.assertIn("35 инструментальных раундов", sys_wr)
        self.assertNotIn("60 инструментальных раундов", sys_wr)

        sys_full = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="project",
            access_mode="full_access",
            execution_contour="host",
            project_name="BudgetPromptProj",
            project_dir=proj_dir,
            allowed_tool_names=["read_file", "run_command"],
            tools_enabled=True,
        )
        self.assertIn("35 инструментальных раундов", sys_full)
        self.assertLessEqual(len(sys_full), 48_000)

        # Oversized cap check
        sys_big = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="project",
            access_mode="read_only",
            execution_contour="files_only",
            project_name="BudgetPromptProj",
            project_dir=proj_dir,
            project_hub_rules="A" * 55_000,
            allowed_tool_names=["read_file"],
            tools_enabled=True,
        )
        self.assertLessEqual(len(sys_big), 48_000)

        # Verify `stream_openrouter_turn` honors read_only budget (6 / 5) and warns at remaining=5..1
        for i in range(1, 7):
            (proj_dir / f"f{i}.txt").write_text(f"VAL={i}\n", encoding="utf-8")
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="BudgetPromptProj",
                project_path=str(proj_dir),
                title="ReadOnly Budget 6/5",
                model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                access_mode="read_only",
            )
        )
        payloads: list[dict[str, Any]] = []

        async def mock_sse_6_rounds(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            payloads.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(payloads)
            if r <= 6:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": f"call_ro_{r}",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": json.dumps({"path": f"f{r}.txt"}),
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
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {"content": "## Отчёт\nПрочитаны файлы f1..f6."},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)

        async def run_6():
            evs = []
            with (
                patch.object(openrouter_engine, "MAX_READONLY_AGENT_TOOL_ROUNDS", 6),
                patch.object(openrouter_engine, "READONLY_TOOL_ROUND_WARN_REMAINING", 5),
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(
                    openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_6_rounds
                ),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="BudgetPromptProj",
                    model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                    access_mode="read_only",
                    prompt="Прочитай f1..f6",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                ):
                    evs.append(ev)
            return evs

        evs = _run(run_6())
        self.assertEqual(len(payloads), 7)
        # Warnings at remaining = 5, 4, 3, 2, 1 (after rounds 1..5 -> visible in payloads[1..5])
        for rem, p_idx in ((5, 1), (4, 2), (3, 3), (2, 4), (1, 5)):
            last_tool = [m for m in payloads[p_idx]["messages"] if m.get("role") == "tool"][-1]
            self.assertIn(f"осталось {rem} инструментальных раундов из 6", last_tool["content"])
        # Round 7 synthesis payload omits tools and lowers reasoning effort `high -> medium`
        self.assertNotIn("tools", payloads[6])
        self.assertNotIn("tool_choice", payloads[6])
        self.assertEqual(payloads[6].get("reasoning"), {"effort": "medium"})
        self.assertIn("6 инструментальных раундов", payloads[6]["messages"][-1]["content"])
        self.assertEqual(evs[-1]["type"], "done")

    # ------------------------------------------------------------------
    # Test 02: Disallowed textual `<function_calls><invoke name="run_command">` in read_only -> RBAC -> clean report
    # ------------------------------------------------------------------
    def test_02_disallowed_textual_tool_call_intercepted_with_rbac_and_recovers(self) -> None:
        allowed_ro = {"read_file", "grep_search", "list_dir", "find_by_name"}
        xml_run_cmd = (
            "Проверим git-историю:\n"
            "<function_calls>\n"
            '<invoke name="run_command">\n'
            '<parameter name="command">git log -n 5</parameter>\n'
            "</invoke>\n"
            "</function_calls>"
        )

        # Default flag keeps backward compatibility (`capture_disallowed_known_tools=False`)
        calls_default, clean_default = openrouter_engine._extract_textual_tool_calls_fallback(
            xml_run_cmd, allowed_ro
        )
        self.assertEqual(calls_default, [])
        self.assertIn("<function_calls>", clean_default)

        # With `capture_disallowed_known_tools=True`, known disallowed tool is intercepted & XML stripped
        calls_cap, clean_cap = openrouter_engine._extract_textual_tool_calls_fallback(
            xml_run_cmd, allowed_ro, capture_disallowed_known_tools=True
        )
        self.assertEqual(len(calls_cap), 1)
        self.assertEqual(calls_cap[0]["function"]["name"], "run_command")
        self.assertEqual(json.loads(calls_cap[0]["function"]["arguments"]), {"command": "git log -n 5"})
        self.assertEqual(clean_cap, "Проверим git-историю:")
        self.assertNotIn("<function_calls>", clean_cap)

        # Also works for `<tool_call>` shell alias (`bash`) and DeepSeek native `<｜tool▁call▁begin｜>` (`write_file`)
        calls_bash, clean_bash = openrouter_engine._extract_textual_tool_calls_fallback(
            '<tool_call>{"name": "bash", "arguments": {"command": "ls"}}</tool_call>',
            allowed_ro,
            capture_disallowed_known_tools=True,
        )
        self.assertEqual([c["function"]["name"] for c in calls_bash], ["bash"])
        self.assertEqual(clean_bash, "")

        calls_ds_wr, clean_ds_wr = openrouter_engine._extract_textual_tool_calls_fallback(
            '<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>write_file\n{"path": "x.txt", "content": "1"}<｜tool▁call▁end｜><｜tool▁calls▁end｜>',
            allowed_ro,
            capture_disallowed_known_tools=True,
        )
        self.assertEqual([c["function"]["name"] for c in calls_ds_wr], ["write_file"])
        self.assertEqual(clean_ds_wr, "")

        # Completely unknown invented name is still NOT intercepted as a tool call
        calls_unk, _ = openrouter_engine._extract_textual_tool_calls_fallback(
            '<tool_call>{"name": "totally_invented_unknown_tool", "arguments": {}}</tool_call>',
            allowed_ro,
            capture_disallowed_known_tools=True,
        )
        self.assertEqual(calls_unk, [])

        # Full streaming E2E in `read_only`: model tries `<function_calls><invoke name="run_command">`
        # -> XML stripped -> `_execute_agent_tool()` returns RBAC error -> model uses `read_file` -> clean report
        proj_dir = self._make_project("DisallowedXmlProj")
        (proj_dir / "core.py").write_text("PIPELINE = 'HDMI_NVENC'\n", encoding="utf-8")
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="DisallowedXmlProj",
                project_path=str(proj_dir),
                title="RBAC Textual Intercept",
                model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                access_mode="read_only",
            )
        )

        payloads: list[dict[str, Any]] = []

        async def mock_sse_rbac_recovery(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            payloads.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(payloads)
            if r == 1:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {"content": xml_run_cmd},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)
            elif r == 2:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_read_core",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": '{"path": "core.py"}',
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
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "content": "## Итоговый отчёт\nКонвейер в `core.py`: `PIPELINE = 'HDMI_NVENC'`."
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)

        async def run_rbac():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(
                    openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_rbac_recovery
                ),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="DisallowedXmlProj",
                    model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                    access_mode="read_only",
                    prompt="Проведи аудит core.py",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                ):
                    evs.append(ev)
            return evs

        evs = _run(run_rbac())
        self.assertEqual(len(payloads), 3)
        # Round 2 received RBAC error in `role: "tool"` for `run_command`
        r2_tool_msgs = [m for m in payloads[1]["messages"] if m.get("role") == "tool"]
        self.assertEqual(len(r2_tool_msgs), 1)
        self.assertEqual(r2_tool_msgs[0]["name"], "run_command")
        self.assertIn("Ошибка прав доступа", r2_tool_msgs[0]["content"])

        done_ev = evs[-1]
        self.assertEqual(done_ev["type"], "done")
        self.assertIn("PIPELINE = 'HDMI_NVENC'", done_ev["content"])
        self.assertNotIn("<function_calls>", done_ev["content"])
        self.assertNotIn("<invoke", done_ev["content"])
        self.assertEqual([tc["name"] for tc in done_ev["tool_calls"]], ["run_command", "read_file"])
        self.assertEqual(done_ev["tool_calls"][0]["status"], "error")
        self.assertEqual(done_ev["tool_calls"][1]["status"], "done")

    # ------------------------------------------------------------------
    # Test 03: Truncated raw tool markup stripped in all rounds + Auto-Nudge -> clean Markdown report
    # ------------------------------------------------------------------
    def test_03_truncated_raw_tool_markup_stripped_and_auto_nudged_never_false_done(self) -> None:
        # Unit checks on `_strip_any_raw_tool_markup` & `detect_unfinished_openrouter_turn`
        self.assertEqual(
            openrouter_engine._strip_any_raw_tool_markup('<tool_call>{"name": "read_file", "arg'),
            "",
        )
        self.assertEqual(
            openrouter_engine._strip_any_raw_tool_markup(
                "Отчёт готов.\n</function_calls></tool_call><｜tool▁call▁end｜>"
            ),
            "Отчёт готов.",
        )
        self.assertEqual(
            openrouter_engine._strip_any_raw_tool_markup(
                "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>read_file\n{\"path\":"
            ),
            "",
        )
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>read_file",
                post_tool_text="<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>read_file",
                had_tool_calls_in_turn=True,
            ),
            (True, "empty_after_work"),
        )
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                "Начинаю аудит проекта.",
                post_tool_text='<tool_call>{"name": "grep_search"',
                had_tool_calls_in_turn=True,
            ),
            (True, "no_post_tool_report"),
        )
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                '<function_calls><invoke name="run_command"></invoke></function_calls>',
                had_tool_calls_in_turn=False,
            ),
            (True, "empty_after_work"),
        )

        # Streaming E2E: after a tool call, Round 2 emits truncated DeepSeek `<｜tool▁calls▁begin｜>...`,
        # Round 3 emits truncated `<tool_call>{...` -> Auto-Nudge #2 auto-switches to `synthesis_mode`
        # (disabling tools in Round 4) -> Round 4 delivers a clean Markdown report.
        proj_dir = self._make_project("TruncatedMarkupProj")
        (proj_dir / "metrics.txt").write_text("LATENCY_MS=3.2\n", encoding="utf-8")
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="TruncatedMarkupProj",
                project_path=str(proj_dir),
                title="Truncated Markup Guard",
                model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                access_mode="read_only",
            )
        )

        payloads: list[dict[str, Any]] = []

        async def mock_sse_truncated_markup(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            payloads.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(payloads)
            if r == 1:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_read_m",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": '{"path": "metrics.txt"}',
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
            elif r == 2:
                # Truncated DeepSeek native tool markup (no closing tag!) -> must NOT produce false `done`
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "content": "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>read_file\n{\"path\": \"broken"
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)
            elif r == 3:
                # Truncated `<tool_call>` -> triggers Auto-Nudge #2 and auto-switches `synthesis_mode = True`
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {"content": '<tool_call>{"name": "grep_search", "arguments": {'},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)
            else:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "content": "## Итоговый отчёт\nЗадержка из `metrics.txt`: `LATENCY_MS = 3.2`."
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)

        async def run_trunc():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(
                    openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_truncated_markup
                ),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="TruncatedMarkupProj",
                    model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                    access_mode="read_only",
                    prompt="Проверь метрики и выдай отчёт",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                ):
                    evs.append(ev)
            return evs

        evs = _run(run_trunc())
        self.assertEqual(len(payloads), 4)
        # Round 3 (nudge #1): still had tools, effort stepped down high -> medium
        self.assertIn("tools", payloads[2])
        self.assertEqual(payloads[2].get("reasoning"), {"effort": "medium"})
        # Round 4 (nudge #2 in read_only after tools): auto-switched to synthesis_mode (NO tools) & effort -> low
        self.assertNotIn("tools", payloads[3])
        self.assertNotIn("tool_choice", payloads[3])
        self.assertEqual(payloads[3].get("reasoning"), {"effort": "low"})

        done_ev = evs[-1]
        self.assertEqual(done_ev["type"], "done")
        self.assertIn("LATENCY_MS = 3.2", done_ev["content"])
        self.assertNotIn("<tool_call>", done_ev["content"])
        self.assertNotIn("tool▁calls▁begin", done_ev["content"])

    # ------------------------------------------------------------------
    # Test 04: In-turn read-only caching, mutating invalidation & early synthesis on 3 cached rounds
    # ------------------------------------------------------------------
    def test_04_in_turn_readonly_cache_invalidation_and_early_synthesis_on_loop(self) -> None:
        # Part A: `write_files` mode — cache hit avoids disk read, `edit_file` / `write_file` clear cache
        proj_dir = self._make_project("CacheProj")
        (proj_dir / "app.py").write_text("VERSION = 1\n", encoding="utf-8")
        chat_wr = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="CacheProj",
                project_path=str(proj_dir),
                title="Cache Invalidation",
                model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                access_mode="write_files",
            )
        )

        read_disk_calls = 0
        grep_disk_calls = 0
        orig_read = workspace_mcp._sync_read_file
        orig_grep = workspace_mcp._sync_grep_search

        def counting_read(*args, **kwargs):
            nonlocal read_disk_calls
            read_disk_calls += 1
            return orig_read(*args, **kwargs)

        def counting_grep(*args, **kwargs):
            nonlocal grep_disk_calls
            grep_disk_calls += 1
            return orig_grep(*args, **kwargs)

        wr_payloads: list[dict[str, Any]] = []

        async def mock_sse_cache_invalidation(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            wr_payloads.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(wr_payloads)
            if r == 1:
                tcs = [
                    ("call_c1_r", "read_file", {"path": "app.py"}),
                    ("call_c1_g", "grep_search", {"query": "VERSION"}),
                ]
            elif r == 2:
                # Exact duplicates -> MUST hit cache (0 disk reads!)
                tcs = [
                    ("call_c2_r", "read_file", {"path": "app.py"}),
                    ("call_c2_g", "grep_search", {"query": "VERSION"}),
                ]
            elif r == 3:
                # Mutating `edit_file` -> MUST clear `readonly_tool_cache`
                tcs = [
                    (
                        "call_c3_e",
                        "edit_file",
                        {"path": "app.py", "target": "VERSION = 1", "replacement": "VERSION = 2"},
                    )
                ]
            elif r == 4:
                # Same `read_file("app.py")` -> MUST read updated file from disk (`VERSION = 2`)
                tcs = [("call_c4_r", "read_file", {"path": "app.py"})]
            elif r == 5:
                # Mutating `write_file` -> MUST clear `readonly_tool_cache`
                tcs = [("call_c5_w", "write_file", {"path": "note.txt", "content": "OK_V2\n"})]
            elif r == 6:
                # Same `read_file("app.py")` -> MUST hit disk again after `write_file`
                tcs = [("call_c6_r", "read_file", {"path": "app.py"})]
            else:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {"content": "Обновление завершено: `VERSION = 2` и создан `note.txt`."},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)
                return

            yield (
                "chunk",
                {
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": idx,
                                        "id": cid,
                                        "type": "function",
                                        "function": {
                                            "name": cname,
                                            "arguments": json.dumps(cargs, ensure_ascii=False),
                                        },
                                    }
                                    for idx, (cid, cname, cargs) in enumerate(tcs)
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ]
                },
            )
            yield ("eof", None)

        async def run_wr_cache():
            evs = []
            with (
                patch.object(workspace_mcp, "_sync_read_file", side_effect=counting_read),
                patch.object(workspace_mcp, "_sync_grep_search", side_effect=counting_grep),
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(
                    openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_cache_invalidation
                ),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat_wr["id"],
                    kind="project",
                    project_name="CacheProj",
                    model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                    access_mode="write_files",
                    prompt="Проверь и обнови app.py",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                ):
                    evs.append(ev)
            return evs

        evs_wr = _run(run_wr_cache())
        self.assertEqual(evs_wr[-1]["type"], "done")
        # 4 read_file calls total: r1 (disk #1), r2 (CACHED!), r4 after edit_file (disk #2), r6 after write_file (disk #3)
        self.assertEqual(read_disk_calls, 3)
        # 2 grep_search calls total: r1 (disk #1), r2 (CACHED!)
        self.assertEqual(grep_disk_calls, 1)

        # Verify Round 3 saw the compact cache-hit reminder from Round 2
        r3_tool_msgs = [m for m in wr_payloads[2]["messages"] if m.get("role") == "tool"]
        c2_read_msg = next(m for m in r3_tool_msgs if m.get("tool_call_id") == "call_c2_r")
        c2_grep_msg = next(m for m in r3_tool_msgs if m.get("tool_call_id") == "call_c2_g")
        self.assertIn("ПОВТОРНЫЙ ВЫЗОВ В ЭТОМ ЖЕ ХОДЕ", c2_read_msg["content"])
        self.assertIn("VERSION = 1", c2_read_msg["content"])
        self.assertIn("ПОВТОРНЫЙ ВЫЗОВ В ЭТОМ ЖЕ ХОДЕ", c2_grep_msg["content"])

        # Verify Round 5 saw fresh `VERSION = 2` (NOT stale cached `VERSION = 1`!)
        r5_tool_msgs = [m for m in wr_payloads[4]["messages"] if m.get("role") == "tool"]
        c4_read_msg = next(m for m in r5_tool_msgs if m.get("tool_call_id") == "call_c4_r")
        self.assertNotIn("ПОВТОРНЫЙ ВЫЗОВ В ЭТОМ ЖЕ ХОДЕ", c4_read_msg["content"])
        self.assertIn("VERSION = 2", c4_read_msg["content"])

        # Part B: `read_only` mode — 3 consecutive all-cached rounds trigger early `synthesis_mode`
        (proj_dir / "arch.md").write_text("# ZeroCast Arch\nNVENC_BITRATE=25Mbps\n", encoding="utf-8")
        (proj_dir / "other.md").write_text("# Other\nAUDIO_HZ=48000\n", encoding="utf-8")
        chat_ro = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="CacheProj",
                project_path=str(proj_dir),
                title="Early Synthesis Loop Guard",
                model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                access_mode="read_only",
            )
        )
        read_disk_calls = 0
        ro_payloads: list[dict[str, Any]] = []

        async def mock_sse_loop_guard(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            ro_payloads.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(ro_payloads)
            # r1: read arch.md (miss, streak=0)
            # r2: read arch.md (hit, streak=1)
            # r3: read arch.md (hit, streak=2)
            # r4: read other.md (miss -> RESETS streak=0!)
            # r5: read arch.md (hit, streak=1)
            # r6: read other.md (hit, streak=2)
            # r7: read arch.md (hit, streak=3 -> early synthesis_mode=True!)
            # r8: synthesis round (no tools!) -> final report
            if r <= 7:
                path_target = "other.md" if r in (4, 6) else "arch.md"
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": f"call_loop_{r}",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": json.dumps({"path": path_target}),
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
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "content": "## Итоговый отчёт\nБитрейт `25Mbps`, звук `48000` Гц."
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)

        async def run_ro_loop():
            evs = []
            with (
                patch.object(workspace_mcp, "_sync_read_file", side_effect=counting_read),
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(
                    openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_loop_guard
                ),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat_ro["id"],
                    kind="project",
                    project_name="CacheProj",
                    model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                    access_mode="read_only",
                    prompt="Изучи arch.md и other.md и дай отчёт",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                ):
                    evs.append(ev)
            return evs

        evs_ro = _run(run_ro_loop())
        self.assertEqual(len(ro_payloads), 8)
        # Only 2 real disk reads across 7 read_file calls (arch.md once, other.md once)!
        self.assertEqual(read_disk_calls, 2)
        # Rounds 1..7 had tools; Round 8 forced early synthesis_mode without tools and with medium effort
        for i in range(7):
            self.assertIn("tools", ro_payloads[i])
        self.assertNotIn("tools", ro_payloads[7])
        self.assertNotIn("tool_choice", ro_payloads[7])
        self.assertEqual(ro_payloads[7].get("reasoning"), {"effort": "medium"})
        self.assertIn("ФИНАЛЬНОГО СИНТЕЗА", ro_payloads[7]["messages"][-1]["content"])
        self.assertEqual(evs_ro[-1]["type"], "done")
        self.assertIn("25Mbps", evs_ro[-1]["content"])
        self.assertIn("48000", evs_ro[-1]["content"])

    # ------------------------------------------------------------------
    # Test 05: Reasoning effort step-down & unclosed `<think>` detection + Auto-Nudge recovery
    # ------------------------------------------------------------------
    def test_05_reasoning_effort_step_down_and_unclosed_think_recovery(self) -> None:
        # 1) Pure helper truth table for `_resolve_openrouter_round_reasoning_effort`
        fn = openrouter_engine._resolve_openrouter_round_reasoning_effort
        self.assertIsNone(fn("high", use_reasoning=False, synthesis_mode=False, auto_nudges_used=0))
        self.assertIsNone(fn("auto", use_reasoning=True, synthesis_mode=False, auto_nudges_used=0))
        self.assertEqual(fn("high", use_reasoning=True, synthesis_mode=False, auto_nudges_used=0), "high")
        self.assertEqual(fn("xhigh", use_reasoning=True, synthesis_mode=False, auto_nudges_used=0), "xhigh")
        self.assertEqual(fn("medium", use_reasoning=True, synthesis_mode=False, auto_nudges_used=0), "medium")
        self.assertEqual(fn("low", use_reasoning=True, synthesis_mode=False, auto_nudges_used=0), "low")
        # synthesis_mode with nudges=0
        self.assertEqual(fn("high", use_reasoning=True, synthesis_mode=True, auto_nudges_used=0), "medium")
        self.assertEqual(fn("xhigh", use_reasoning=True, synthesis_mode=True, auto_nudges_used=0), "medium")
        self.assertEqual(fn("medium", use_reasoning=True, synthesis_mode=True, auto_nudges_used=0), "medium")
        self.assertEqual(fn("low", use_reasoning=True, synthesis_mode=True, auto_nudges_used=0), "low")
        # nudges=1
        self.assertEqual(fn("high", use_reasoning=True, synthesis_mode=False, auto_nudges_used=1), "medium")
        self.assertEqual(fn("xhigh", use_reasoning=True, synthesis_mode=False, auto_nudges_used=1), "medium")
        self.assertEqual(fn("medium", use_reasoning=True, synthesis_mode=False, auto_nudges_used=1), "medium")
        self.assertEqual(fn("high", use_reasoning=True, synthesis_mode=True, auto_nudges_used=1), "low")
        self.assertEqual(fn("medium", use_reasoning=True, synthesis_mode=True, auto_nudges_used=1), "low")
        # nudges=2
        self.assertEqual(fn("high", use_reasoning=True, synthesis_mode=False, auto_nudges_used=2), "low")
        self.assertEqual(fn("medium", use_reasoning=True, synthesis_mode=True, auto_nudges_used=2), "low")
        # nudges>=3 -> None (omit `reasoning` field completely)
        self.assertIsNone(fn("high", use_reasoning=True, synthesis_mode=False, auto_nudges_used=3))
        self.assertIsNone(fn("high", use_reasoning=True, synthesis_mode=True, auto_nudges_used=3))
        self.assertIsNone(fn("low", use_reasoning=True, synthesis_mode=True, auto_nudges_used=4))

        # 2) `_InlineThinkParser.ended_in_unclosed_think` unit checks (including empty `_buf` after `<think>`)
        p_long = openrouter_engine._InlineThinkParser()
        t1, v1 = p_long.feed("<think>" + ("размышление " * 10))
        self.assertTrue(bool(t1))
        self.assertEqual(v1, "")
        self.assertFalse(p_long.ended_in_unclosed_think)
        t_tail, v_tail = p_long.flush()
        self.assertTrue(bool(t_tail))
        self.assertEqual(v_tail, "")
        self.assertTrue(p_long.ended_in_unclosed_think)

        p_empty_buf = openrouter_engine._InlineThinkParser()
        t_eb, v_eb = p_empty_buf.feed("<think>")
        self.assertEqual((t_eb, v_eb), ("", ""))
        self.assertEqual(p_empty_buf.flush(), ("", ""))
        self.assertTrue(p_empty_buf.ended_in_unclosed_think)

        p_closed = openrouter_engine._InlineThinkParser()
        p_closed.feed("<think>Короткая мысль</think>Чистый ответ")
        p_closed.flush()
        self.assertFalse(p_closed.ended_in_unclosed_think)

        # 3) `detect_unfinished_openrouter_turn` + `_build_openrouter_auto_nudge_prompt` for `unclosed_think`
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                "", ended_in_unclosed_think=True, had_thinking_in_turn=True
            ),
            (True, "unclosed_think"),
        )
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                "Предварительный статус.",
                post_tool_text="",
                had_tool_calls_in_turn=True,
                ended_in_unclosed_think=True,
            ),
            (True, "unclosed_think"),
        )
        nudge_txt = openrouter_engine._build_openrouter_auto_nudge_prompt(
            "", reason="unclosed_think", tools_enabled=False
        )
        self.assertIn("<think>", nudge_txt)
        self.assertIn("Markdown", nudge_txt)

        # 4) Full E2E: tool call -> 3 rounds of unclosed `<think>` -> effort steps `high -> medium -> low -> None`
        #    and `synthesis_mode` engages on nudge #2 -> Round 5 emits clean Markdown report (`done`)
        proj_dir = self._make_project("ThinkRecoveryProj")
        (proj_dir / "spec.md").write_text("SECTIONS=7\nSTATUS=READY\n", encoding="utf-8")
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="ThinkRecoveryProj",
                project_path=str(proj_dir),
                title="Unclosed Think Recovery",
                model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                access_mode="read_only",
            )
        )

        payloads: list[dict[str, Any]] = []

        async def mock_sse_unclosed_think_ladder(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            payloads.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(payloads)
            if r == 1:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_spec",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": '{"path": "spec.md"}',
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
            elif r in (2, 3, 4):
                # Stream unclosed `<think>` across 2 chunks (burning buffer without `</think>`)
                yield (
                    "chunk",
                    {"choices": [{"delta": {"content": f"<think>Попытка #{r}: глубокий разбор "}}]},
                )
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {"content": "всех 7 разделов спецификации без закрытия тега..."},
                                "finish_reason": "length",
                            }
                        ]
                    },
                )
                yield ("eof", None)
            else:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "content": "## Итоговый отчёт ZeroCast\nВсе 7 разделов спецификации проверены (`STATUS=READY`)."
                                },
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)

        async def run_think_ladder():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(
                    openrouter_engine,
                    "_iter_openrouter_sse_round",
                    side_effect=mock_sse_unclosed_think_ladder,
                ),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="ThinkRecoveryProj",
                    model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                    access_mode="read_only",
                    prompt="Изучи spec.md и выдай 7-секционный отчёт",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                ):
                    evs.append(ev)
            return evs

        evs = _run(run_think_ladder())
        self.assertEqual(len(payloads), 5)

        # Verify exact stepped reasoning.effort & synthesis_mode progression across rounds 1..5
        self.assertEqual(payloads[0].get("reasoning"), {"effort": "high"})
        self.assertIn("tools", payloads[0])

        self.assertEqual(payloads[1].get("reasoning"), {"effort": "high"})
        self.assertIn("tools", payloads[1])

        # Nudge #1 -> medium, prompt forbids `<think>`
        self.assertEqual(payloads[2].get("reasoning"), {"effort": "medium"})
        self.assertIn("tools", payloads[2])
        self.assertIn("СТРОГО БЕЗ тегов `<think>`", payloads[2]["messages"][-1]["content"])

        # Nudge #2 -> low + auto-switched to `synthesis_mode` (tools disabled!)
        self.assertEqual(payloads[3].get("reasoning"), {"effort": "low"})
        self.assertNotIn("tools", payloads[3])
        self.assertNotIn("tool_choice", payloads[3])

        # Nudge #3 -> `reasoning` field completely omitted (100% output tokens for visible Markdown report)
        self.assertNotIn("reasoning", payloads[4])
        self.assertNotIn("tools", payloads[4])
        self.assertNotIn("tool_choice", payloads[4])

        done_ev = evs[-1]
        self.assertEqual(done_ev["type"], "done")
        self.assertIn("Итоговый отчёт ZeroCast", done_ev["content"])
        self.assertIn("STATUS=READY", done_ev["content"])
        self.assertNotIn("<think>", done_ev["content"])
        self.assertNotIn("</think>", done_ev["content"])
        self.assertIn("Попытка #2", done_ev["thinking"])


if __name__ == "__main__":
    unittest.main()
