"""
Isolated automated regression tests for ZeroHub v=193:
Autonomous turn completion for direct OpenRouter agents (`openrouter:*`):
  1. Read-only round-limit budget warnings + forced tool-free final synthesis pass + raw markup cleanup.
  2. Write/full-access round-limit managed pause (`paused_by_round_limit=True`, no false `done`,
     no health penalty in `model_advisor_service`, `continue_turn` eligibility & E2E resume with tool digest).
  3. Cross-turn & `continue_turn` `tool_calls` digest preservation, Hub banner stripping on `error`/`cancelled`
     history messages, and 100% backward compatibility with `v=184` early/partial STOP contracts.
  4. `Auto-Nudge` recovery for empty post-tool/thinking rounds, promissory status replies (with `\\n\\n`
     stitching), `finish_reason="length"` / unclosed code-fence seamless continuation, honest Russian
     `type="error"` when nudges are exhausted, and zero false positives on normal answers/`?`/`</TASK_PROFILE>`.
  5. DeepSeek native `<｜tool▁calls▁begin｜>` / `<|tool_calls_begin|>` fallback interception (3 formats + RBAC)
     and unclosed `<think>` tail tool-call extraction with thinking cleanup.
  6. System prompt round-budget & anti-promise discipline, MCP `custom_rules` isolation, section ordering,
     and strict `<= 48_000` char cap preservation.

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
from unittest.mock import AsyncMock, MagicMock, patch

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
    model_advisor_service,
    openrouter_engine,
    openrouter_service,
    proxy_router,
)

# Minimal valid 1x1 PNG bytes for multimodal attachment fixtures
_PNG_1X1_BYTES = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _run(coro):
    return asyncio.run(coro)


class TestOpenRouterAutonomyAndContinuityV193(unittest.TestCase):
    def setUp(self) -> None:
        self._live_db = ROOT_DIR / "data" / "hub.db"
        self._live_stat_before = (
            (self._live_db.stat().st_mtime_ns, self._live_db.stat().st_size)
            if self._live_db.exists()
            else None
        )

        self._tmp = tempfile.TemporaryDirectory(prefix="hub_v193_")
        self.tmp_root = Path(self._tmp.name)
        self.test_db = self.tmp_root / "hub_test_v193.db"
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
                new_api_key="dummy-openrouter-test-key-v193-01",
                is_enabled=True,
                cached_status={"credits_remaining": 15.0, "limit_remaining": 100.0},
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
                {
                    "id": "deepseek/deepseek-chat-v3-0324",
                    "name": "DeepSeek: Chat V3",
                    "created": 1765000000,
                    "context_length": 163840,
                    "pricing": {"prompt": "0.0000003", "completion": "0.0000009"},
                    "top_provider": {
                        "context_length": 163840,
                        "max_completion_tokens": 16384,
                        "is_moderated": False,
                    },
                    "supported_parameters": ["tools", "tool_choice"],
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

    def _make_project(self, name: str = "ZeroCast") -> Path:
        proj_dir = self.projects_root / name
        proj_dir.mkdir(parents=True, exist_ok=True)
        return proj_dir

    # ------------------------------------------------------------------
    # Test 01: Read-only round limit -> budget warnings -> forced synthesis pass -> clean `done`
    # ------------------------------------------------------------------
    def test_01_read_only_round_limit_triggers_final_synthesis_report(self) -> None:
        proj_dir = self._make_project("ZeroCast")
        src_dir = proj_dir / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        (src_dir / "a.ts").write_text("export const CAPTURE_FPS = 60;\n", encoding="utf-8")
        (src_dir / "b.ts").write_text("export const NVENC_CODEC = 'h265';\n", encoding="utf-8")
        (src_dir / "c.ts").write_text("export const HUD_MODE = 'overlay';\n", encoding="utf-8")

        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="ZeroCast",
                project_path=str(proj_dir),
                title="План архитектуры ZeroCast",
                model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                access_mode="read_only",
            )
        )

        captured_payloads: list[dict[str, Any]] = []
        round_calls = [
            ("read_file", {"path": "src/a.ts"}),
            ("read_file", {"path": "src/b.ts"}),
            ("grep_search", {"query": "HUD_MODE"}),
            ("read_file", {"path": "src/c.ts"}),
        ]

        async def mock_sse_zerocast(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            # Snapshot deep copy of messages & top-level keys for assertions
            captured_payloads.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r_num = len(captured_payloads)
            if r_num <= 4:
                t_name, t_args = round_calls[r_num - 1]
                yield (
                    "chunk",
                    {
                        "id": f"gen-zc-{r_num}",
                        "model": "deepseek/deepseek-v4.1-flash-1017",
                        "provider": "DeepSeek",
                        "choices": [
                            {
                                "delta": {
                                    "reasoning": f"Изучаю шаг {r_num}: {t_name}.",
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": f"call_zc_{r_num}",
                                            "type": "function",
                                            "function": {
                                                "name": t_name,
                                                "arguments": json.dumps(t_args, ensure_ascii=False),
                                            },
                                        }
                                    ],
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 400 * r_num,
                            "completion_tokens": 50,
                            "cost": 0.0005,
                            "completion_tokens_details": {"reasoning_tokens": 30},
                        },
                    },
                )
                yield ("eof", None)
            else:
                # 5th round: synthesis round (even if model leaks trailing raw DeepSeek markup, it MUST be stripped)
                synth_text = (
                    "## Итоговый архитектурный отчёт ZeroCast\n\n"
                    "- Захват: `CAPTURE_FPS = 60` (`src/a.ts`)\n"
                    "- Кодирование: `NVENC_CODEC = 'h265'` (`src/b.ts`)\n"
                    "- HUD: `HUD_MODE = 'overlay'` (`src/c.ts`)\n"
                    "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>read_file\n"
                    '{"path": "src/extra.ts"}<｜tool▁call▁end｜><｜tool▁calls▁end｜>'
                )
                yield (
                    "chunk",
                    {
                        "id": "gen-zc-synth",
                        "model": "deepseek/deepseek-v4.1-flash-1017",
                        "provider": "DeepSeek",
                        "choices": [
                            {
                                "delta": {"content": synth_text},
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {
                            "prompt_tokens": 2200,
                            "completion_tokens": 180,
                            "cost": 0.0011,
                        },
                    },
                )
                yield ("eof", None)

        async def run_turn():
            evs = []
            with (
                patch.object(openrouter_engine, "MAX_READONLY_AGENT_TOOL_ROUNDS", 4),
                patch.object(openrouter_engine, "READONLY_TOOL_ROUND_WARN_REMAINING", 3),
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(
                    openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_zerocast
                ),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="ZeroCast",
                    model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                    access_mode="read_only",
                    prompt="Проанализируй архитектуру ZeroCast и выдай полный отчёт.",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                    chat_title=chat["title"],
                ):
                    evs.append(ev)
            return evs

        events = _run(run_turn())

        # Exactly 5 API rounds: 4 tool rounds + 1 forced tool-free synthesis round
        self.assertEqual(len(captured_payloads), 5)
        for i in range(4):
            self.assertIn("tools", captured_payloads[i])
            self.assertEqual(captured_payloads[i].get("tool_choice"), "auto")

        # Verify budget remaining warnings injected into the last `tool` messages before rounds 2, 3, 4
        r2_last_tool = [m for m in captured_payloads[1]["messages"] if m.get("role") == "tool"][-1]
        r3_last_tool = [m for m in captured_payloads[2]["messages"] if m.get("role") == "tool"][-1]
        r4_last_tool = [m for m in captured_payloads[3]["messages"] if m.get("role") == "tool"][-1]
        self.assertIn("осталось 3", r2_last_tool["content"])
        self.assertIn("осталось 2", r3_last_tool["content"])
        self.assertIn("осталось 1", r4_last_tool["content"])

        # Round 5 synthesis payload MUST omit `tools` and `tool_choice` and end with synthesis user directive
        synth_payload = captured_payloads[4]
        self.assertNotIn("tools", synth_payload)
        self.assertNotIn("tool_choice", synth_payload)
        self.assertEqual(synth_payload["messages"][-1]["role"], "user")
        self.assertIn("ФИНАЛЬНОГО СИНТЕЗА", synth_payload["messages"][-1]["content"])

        # Final event MUST be `done` with clean report (no raw markup), all 4 tool_calls, and summed usage
        self.assertEqual(events[-1]["type"], "done")
        done_ev = events[-1]
        self.assertIn("Итоговый архитектурный отчёт ZeroCast", done_ev["content"])
        self.assertIn("CAPTURE_FPS = 60", done_ev["content"])
        self.assertIn("NVENC_CODEC = 'h265'", done_ev["content"])
        self.assertIn("HUD_MODE = 'overlay'", done_ev["content"])
        self.assertNotIn("tool▁calls▁begin", done_ev["content"])
        self.assertNotIn("tool▁call▁begin", done_ev["content"])
        self.assertEqual(len(done_ev["tool_calls"]), 4)
        self.assertTrue(all(tc["status"] == "done" for tc in done_ev["tool_calls"]))
        self.assertEqual(done_ev["usage"]["input_tokens"], 400 + 800 + 1200 + 1600 + 2200)
        self.assertEqual(done_ev["usage"]["output_tokens"], 50 * 4 + 180)
        self.assertEqual(done_ev["usage"]["reasoning_tokens"], 120)
        self.assertEqual(done_ev["usage"]["rounds"], 5)
        self.assertAlmostEqual(done_ev["usage"]["cost_usd"], 0.0031, places=6)

    # ------------------------------------------------------------------
    # Test 02: Full-access round limit pauses cleanly (no false done, no health penalty) + E2E continue_turn
    # ------------------------------------------------------------------
    def test_02_write_mode_round_limit_pauses_with_resumable_error_and_continues(self) -> None:
        proj_dir = self._make_project("WritePauseProj")
        (proj_dir / "module.py").write_text("STAGE = 0\n", encoding="utf-8")

        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="WritePauseProj",
                project_path=str(proj_dir),
                title="Write Round Limit Pause",
                model="openrouter:deepseek/deepseek-chat-v3-0324",
                access_mode="full_access",
            )
        )

        # Unit check for `build_turn_error_extra_hint` on managed pause & unfinished report
        pause_err_sample = (
            "Достигнут защитный лимит инструментальных раундов за один ход (35 раундов). "
            "Все выполненные шаги сохранены — нажмите «▶ Продолжить с места остановки», "
            "чтобы агент продолжил работу с текущего места."
        )
        hint_pause = hub_main.build_turn_error_extra_hint(
            pause_err_sample, is_admin=True, engine="openrouter"
        )
        self.assertIn("💡 *Подсказка:", hint_pause)
        self.assertIn("переключить модель", hint_pause)
        self.assertNotIn("▶ Продолжить с места остановки", hint_pause)

        unfin_no_btn = "Модель OpenRouter завершила ход без полного итогового отчёта."
        hint_unfin = hub_main.build_turn_error_extra_hint(
            unfin_no_btn, is_admin=True, engine="openrouter"
        )
        self.assertIn("▶ Продолжить с места остановки", hint_unfin)
        # Never duplicate hint if already embedded
        self.assertEqual(
            hub_main.build_turn_error_extra_hint(
                pause_err_sample + hint_pause, is_admin=True, engine="openrouter"
            ),
            "",
        )

        turn1_payloads: list[dict[str, Any]] = []

        async def mock_sse_turn1(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            turn1_payloads.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(turn1_payloads)
            if r == 1:
                tc_name, tc_args = "read_file", {"path": "module.py"}
            elif r == 2:
                tc_name, tc_args = "edit_file", {
                    "path": "module.py",
                    "target": "STAGE = 0",
                    "replacement": "STAGE = 1",
                }
            else:
                tc_name, tc_args = "read_file", {"path": "module.py"}
            yield (
                "chunk",
                {
                    "id": f"gen-p1-{r}",
                    "choices": [
                        {
                            "delta": {
                                "tool_calls": [
                                    {
                                        "index": 0,
                                        "id": f"call_p1_{r}",
                                        "type": "function",
                                        "function": {
                                            "name": tc_name,
                                            "arguments": json.dumps(tc_args, ensure_ascii=False),
                                        },
                                    }
                                ]
                            },
                            "finish_reason": "tool_calls",
                        }
                    ],
                    "usage": {"prompt_tokens": 200, "completion_tokens": 30, "cost": 0.0001},
                },
            )
            yield ("eof", None)

        turn2_payloads: list[dict[str, Any]] = []

        async def mock_sse_turn2_resume(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            turn2_payloads.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(turn2_payloads)
            if r == 1:
                yield (
                    "chunk",
                    {
                        "id": "gen-p2-1",
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_p2_edit",
                                            "type": "function",
                                            "function": {
                                                "name": "edit_file",
                                                "arguments": json.dumps(
                                                    {
                                                        "path": "module.py",
                                                        "target": "STAGE = 1",
                                                        "replacement": "STAGE = 2",
                                                    },
                                                    ensure_ascii=False,
                                                ),
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 350, "completion_tokens": 40, "cost": 0.0002},
                    },
                )
                yield ("eof", None)
            else:
                yield (
                    "chunk",
                    {
                        "id": "gen-p2-2",
                        "choices": [
                            {
                                "delta": {
                                    "content": "Продолжение завершено: `module.py` обновлён с STAGE = 1 до STAGE = 2."
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 420, "completion_tokens": 60, "cost": 0.0002},
                    },
                )
                yield ("eof", None)

        health_spy = MagicMock()

        async def run_e2e_pause_and_resume():
            try:
                with (
                    patch.object(openrouter_engine, "MAX_AGENT_TOOL_ROUNDS", 3),
                    patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                    patch.object(
                        hub_main,
                        "fetch_available_models",
                        AsyncMock(return_value=[]),
                    ),
                    patch.object(
                        hub_main, "_maybe_generate_live_outline_title_task", AsyncMock(return_value=None)
                    ),
                    patch.object(hub_main, "_dispatch_turn_webpush", AsyncMock(return_value=None)),
                    patch.object(
                        model_advisor_service, "record_model_turn_health", side_effect=health_spy
                    ),
                    patch.object(
                        openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_turn1
                    ),
                ):
                    # 1) First turn hits round limit in `full_access` -> managed pause (`status="error"`)
                    await hub_main._run_turn_task_inner_body(
                        chat_id=chat["id"],
                        prompt="Обнови module.py поэтапно до STAGE = 2",
                        attachments=[],
                        override_model="openrouter:deepseek/deepseek-chat-v3-0324",
                        override_access_mode="full_access",
                        trigger_user=self.admin_user,
                    )

                # Verify no health penalty was recorded for managed pause
                self.assertEqual(health_spy.call_count, 0)

                # Verify DB message saved with status="error", 3 tool_calls, and eligible for `continue_turn`
                target_msg, orig_u_msg = await database.get_continue_turn_messages(chat["id"])
                self.assertIsNotNone(target_msg)
                self.assertIsNotNone(orig_u_msg)
                assert target_msg is not None and orig_u_msg is not None
                self.assertEqual(target_msg["status"], "error")
                self.assertIn("Достигнут защитный лимит инструментальных раундов", target_msg["content"])
                self.assertIn("▶ Продолжить с места остановки", target_msg["content"])
                self.assertEqual(len(target_msg["tool_calls"]), 3)
                self.assertEqual((proj_dir / "module.py").read_text(encoding="utf-8").strip(), "STAGE = 1")

                # Verify OpenRouter log persisted with status="ok" and finish_reason="max_tool_rounds_paused"
                logs1 = await database.list_openrouter_logs("admin", limit=5)
                self.assertEqual(len(logs1), 1)
                self.assertEqual(logs1[0]["status"], "ok")
                self.assertEqual(logs1[0]["finish_reason"], "max_tool_rounds_paused")

                # 2) Resume via `resume_message_id` -> receives digest of all 3 prior steps -> completes to `done`
                with (
                    patch.object(openrouter_engine, "MAX_AGENT_TOOL_ROUNDS", 3),
                    patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                    patch.object(hub_main, "fetch_available_models", AsyncMock(return_value=[])),
                    patch.object(
                        hub_main, "_maybe_generate_live_outline_title_task", AsyncMock(return_value=None)
                    ),
                    patch.object(hub_main, "_dispatch_turn_webpush", AsyncMock(return_value=None)),
                    patch.object(
                        model_advisor_service, "record_model_turn_health", side_effect=health_spy
                    ),
                    patch.object(
                        openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_turn2_resume
                    ),
                ):
                    await hub_main._run_turn_task_inner_body(
                        chat_id=chat["id"],
                        prompt="",
                        attachments=[],
                        override_model="openrouter:deepseek/deepseek-chat-v3-0324",
                        override_access_mode="full_access",
                        trigger_user=self.admin_user,
                        resume_message_id=int(target_msg["id"]),
                    )

                final_msg = await database.get_message_by_id(
                    chat["id"], int(target_msg["id"]), include_thinking=True
                )
                return final_msg
            finally:
                await asyncio.sleep(0)
                await database.close_db_pool()

        final_msg = _run(run_e2e_pause_and_resume())
        self.assertIsNotNone(final_msg)
        assert final_msg is not None
        self.assertEqual(final_msg["status"], "done")
        self.assertIn("STAGE = 2", final_msg["content"])
        self.assertEqual(len(final_msg["tool_calls"]), 4)
        self.assertEqual((proj_dir / "module.py").read_text(encoding="utf-8").strip(), "STAGE = 2")

        # Verify resumed request sent assistant digest with all 3 prior steps
        self.assertGreaterEqual(len(turn2_payloads), 1)
        resume_msgs = turn2_payloads[0]["messages"]
        asst_msgs = [m for m in resume_msgs if m.get("role") == "assistant"]
        self.assertEqual(len(asst_msgs), 1)
        self.assertIn("[Сводка выполненных инструментов в этом ходе (всего 3 шаг.):", asst_msgs[0]["content"])
        self.assertIn("module.py", asst_msgs[0]["content"])
        self.assertIn("edit_file", asst_msgs[0]["content"])
        # Model advisor got ok=True once on final completion, never ok=False
        health_spy.assert_called_once_with("openrouter:deepseek/deepseek-chat-v3-0324", ok=True)

    # ------------------------------------------------------------------
    # Test 03: History & continue_turn tool_calls digest + Hub banner strip + v184 backward compatibility
    # ------------------------------------------------------------------
    def test_03_history_and_continue_turn_preserve_tool_calls_digest_without_breaking_v184(
        self,
    ) -> None:
        # 1) Previous assistant turn had banner-only error + 10 executed tool_calls (+ synthetic tools_unavailable ignored)
        ten_tools = [
            {
                "step": i,
                "name": "read_file" if i % 2 else "grep_search",
                "summary": f"src/file_{i}.ts" if i % 2 else f"pattern_{i}",
                "parameters": {"path": f"src/file_{i}.ts"} if i % 2 else {"query": f"pattern_{i}"},
                "status": "done" if i != 7 else "error",
                "result_preview": f"Найдены данные #{i} в файле src/file_{i}.ts",
                "error": "Файл не найден" if i == 7 else "",
            }
            for i in range(1, 11)
        ] + [
            {
                "step": 11,
                "name": "tools_unavailable",
                "summary": "synthetic ignored",
                "status": "error",
                "result_preview": "must not appear",
            }
        ]

        hist_with_empty_and_banner = [
            {"id": 1, "role": "user", "content": "Изучи весь проект ZeroCast", "status": "done"},
            {
                "id": 2,
                "role": "assistant",
                "content": "⚠️ **Ошибка:** Достигнут защитный лимит инструментальных раундов",
                "status": "error",
                "tool_calls": ten_tools,
            },
            {"id": 3, "role": "user", "content": "А проверь ещё пустой сбой", "status": "done"},
            {
                "id": 4,
                "role": "assistant",
                "content": "",
                "status": "done",
                "tool_calls": [
                    {
                        "step": 1,
                        "tool": "read_file",
                        "parameters": {"path": "docs/arch.md"},
                        "status": "done",
                        "result_preview": "Архитектура HDMI capture + NVENC pipeline",
                    }
                ],
            },
        ]

        msgs_followup, _ = openrouter_engine.build_openrouter_messages(
            system_prompt="SYS",
            history_messages=hist_with_empty_and_banner,
            compacted_up_to_msg_id=0,
            current_prompt="продолжи и верни отчёт в конце",
            is_continue_turn=False,
        )
        self.assertEqual(
            [m["role"] for m in msgs_followup],
            ["system", "user", "assistant", "user", "assistant", "user"],
        )
        # Assistant #1 (was error banner + 10 tools): banner stripped, digest preserved, tools_unavailable omitted
        asst1 = msgs_followup[2]["content"]
        self.assertNotIn("⚠️ **Ошибка:**", asst1)
        self.assertIn("[Сводка выполненных инструментов в этом ходе (всего 10 шаг.):", asst1)
        self.assertIn("src/file_1.ts", asst1)
        self.assertIn("src/file_9.ts", asst1)
        self.assertIn("Найдены данные #1", asst1)
        self.assertIn("[ERROR]: Файл не найден", asst1)
        self.assertNotIn("tools_unavailable", asst1)
        # Assistant #2 (was content == "" + 1 tool): NOT dropped!
        asst2 = msgs_followup[4]["content"]
        self.assertIn("docs/arch.md", asst2)
        self.assertIn("Архитектура HDMI capture", asst2)

        # Partial text BEFORE Hub divider banner is preserved; `status="done"` text is untouched
        self.assertEqual(
            openrouter_engine._strip_hub_interrupt_banner_for_history(
                "Реальный частичный текст.\n\n---\n⚠️ **Ошибка:** таймаут"
            ),
            "Реальный частичный текст.",
        )
        self.assertEqual(
            openrouter_engine._strip_hub_interrupt_banner_for_history(
                "Частичный текст.\n\n*(Генерация остановлена пользователем)*"
            ),
            "Частичный текст.",
        )

        # Head(5) + omitted + tail(max_items-5) compaction for >25 steps
        many_tools = [
            {
                "step": i,
                "name": "read_file",
                "parameters": {"path": f"pkg/f_{i:02d}.py"},
                "status": "done",
                "result_preview": f"line_{i}",
            }
            for i in range(1, 31)
        ]
        big_digest = openrouter_engine._format_openrouter_tool_calls_digest(
            many_tools, max_items=25, max_chars=5000
        )
        self.assertIn("всего 30 шаг.", big_digest)
        self.assertIn("ещё 5 выполненных шагов опущено", big_digest)
        self.assertIn("pkg/f_05.py", big_digest)
        self.assertNotIn("pkg/f_06.py", big_digest)
        self.assertIn("pkg/f_11.py", big_digest)
        self.assertIn("pkg/f_30.py", big_digest)
        self.assertLessEqual(len(big_digest), 5000)

        # 2) `is_continue_turn=True` with `initial_content=""` + non-empty `initial_tool_calls` + 2 PNG images:
        #    digest appears in assistant message and images are NOT duplicated!
        img_a = self.tmp_root / "shot_a.png"
        img_b = self.tmp_root / "shot_b.png"
        img_a.write_bytes(_PNG_1X1_BYTES)
        img_b.write_bytes(_PNG_1X1_BYTES)
        atts = [
            {"name": "shot_a.png", "disk_path": str(img_a), "mime": "image/png"},
            {"name": "shot_b.png", "disk_path": str(img_b), "mime": "image/png"},
        ]

        hist_cont_tools = [
            {"id": 1, "role": "user", "content": "Сравни 2 скриншота и код", "status": "done"},
            {
                "id": 2,
                "role": "assistant",
                "content": "⚠️ **Ошибка:** пауза по лимиту",
                "status": "error",
                "tool_calls": ten_tools[:4],
            },
        ]
        msgs_ct_tools, has_img_ct = openrouter_engine.build_openrouter_messages(
            system_prompt="SYS",
            history_messages=hist_cont_tools,
            compacted_up_to_msg_id=0,
            current_prompt="[СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА] Продолжи анализ.",
            attachments=atts,
            is_continue_turn=True,
            initial_content="",
            initial_tool_calls=ten_tools[:4],
        )
        self.assertTrue(has_img_ct)
        self.assertEqual(
            [m["role"] for m in msgs_ct_tools],
            ["system", "user", "assistant", "user"],
        )
        self.assertIsInstance(msgs_ct_tools[1]["content"], list)
        self.assertIn("[Сводка выполненных инструментов в этом ходе (всего 4 шаг.):", msgs_ct_tools[2]["content"])
        self.assertIn("src/file_1.ts", msgs_ct_tools[2]["content"])
        self.assertIsInstance(msgs_ct_tools[3]["content"], str)
        self.assertNotIn("data:image/", msgs_ct_tools[3]["content"])
        total_imgs_ct = sum(
            len([p for p in m["content"] if isinstance(p, dict) and p.get("type") == "image_url"])
            for m in msgs_ct_tools
            if isinstance(m.get("content"), list)
        )
        self.assertEqual(total_imgs_ct, 2)

        # 3) v=184 regression guard: empty `initial_tool_calls` preserves exact early STOP & partial STOP contracts
        hist_v184_early = [
            {"id": 1, "role": "user", "content": "Ход 1", "status": "done"},
            {"id": 2, "role": "assistant", "content": "Ответ 1", "status": "done"},
            {"id": 3, "role": "user", "content": "Разбери скрины", "status": "done"},
            {
                "id": 4,
                "role": "assistant",
                "content": "*(Генерация остановлена пользователем)*",
                "status": "cancelled",
            },
        ]
        msgs_early, has_img_early = openrouter_engine.build_openrouter_messages(
            system_prompt="SYS",
            history_messages=hist_v184_early,
            compacted_up_to_msg_id=0,
            current_prompt="[СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА] Разбери скрины",
            attachments=atts,
            is_continue_turn=True,
            initial_content="",
            initial_tool_calls=[],
        )
        self.assertTrue(has_img_early)
        self.assertEqual([m["role"] for m in msgs_early], ["system", "user", "assistant", "user"])
        self.assertIsInstance(msgs_early[-1]["content"], list)

        msgs_partial, has_img_partial = openrouter_engine.build_openrouter_messages(
            system_prompt="SYS",
            history_messages=hist_v184_early,
            compacted_up_to_msg_id=0,
            current_prompt="[СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА]",
            attachments=atts,
            is_continue_turn=True,
            initial_content="На первом скриншоте видно...",
            initial_tool_calls=[],
        )
        self.assertTrue(has_img_partial)
        self.assertEqual(
            [m["role"] for m in msgs_partial],
            ["system", "user", "assistant", "user", "assistant", "user"],
        )
        self.assertEqual(msgs_partial[4]["content"], "На первом скриншоте видно...")

    # ------------------------------------------------------------------
    # Test 04: Auto-Nudge recovery (empty post-tool, promissory, length/syntax, exhausted error, zero FP)
    # ------------------------------------------------------------------
    def test_04_auto_nudge_recovers_empty_post_tool_promissory_and_length_truncation(self) -> None:
        proj_dir = self._make_project("NudgeProj")
        (proj_dir / "info.txt").write_text("KEY_METRIC=99.7\n", encoding="utf-8")

        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="NudgeProj",
                project_path=str(proj_dir),
                title="Auto-Nudge Suite",
                model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                access_mode="read_only",
            )
        )

        # (A) Empty content with thinking after tool call -> Auto-Nudge -> full report (`done`)
        payloads_a: list[dict[str, Any]] = []

        async def mock_sse_empty_post_tool(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            payloads_a.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(payloads_a)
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
                                            "id": "call_nudge_read",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": '{"path": "info.txt"}',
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
                # Model emits ONLY reasoning and empty content after tool call!
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {"reasoning": "Проанализировал info.txt, метрика 99.7."},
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
                                "delta": {"content": "Итоговый отчёт: `KEY_METRIC = 99.7`."},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)

        async def run_mock(mock_fn):
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_fn),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="NudgeProj",
                    model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                    access_mode="read_only",
                    prompt="Прочитай info.txt и верни отчёт.",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                ):
                    evs.append(ev)
            return evs

        evs_a = _run(run_mock(mock_sse_empty_post_tool))
        self.assertEqual(len(payloads_a), 3)
        # Round 3 payload must preserve DeepSeek `reasoning_content` and append nudge user prompt
        asst_r2 = payloads_a[2]["messages"][-2]
        self.assertEqual(asst_r2["role"], "assistant")
        self.assertIn("метрика 99.7", asst_r2.get("reasoning_content", ""))
        self.assertIn("СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА", payloads_a[2]["messages"][-1]["content"])
        self.assertEqual(evs_a[-1]["type"], "done")
        self.assertIn("KEY_METRIC = 99.7", evs_a[-1]["content"])

        # (B) Promissory status ("Сейчас изучу все файлы и вернусь с подробным отчётом.") -> Auto-Nudge
        #     -> real `read_file` tool call -> final report stitched with `\n\n`
        payloads_b: list[dict[str, Any]] = []

        async def mock_sse_promissory(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            payloads_b.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            r = len(payloads_b)
            if r == 1:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "content": "Сейчас изучу все файлы и вернусь с подробным отчётом."
                                },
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
                                            "id": "call_prom_read",
                                            "type": "function",
                                            "function": {
                                                "name": "read_file",
                                                "arguments": '{"path": "info.txt"}',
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
                                "delta": {"content": "Подробный отчёт: значение `KEY_METRIC=99.7`."},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)

        evs_b = _run(run_mock(mock_sse_promissory))
        self.assertEqual(len(payloads_b), 3)
        self.assertEqual(evs_b[-1]["type"], "done")
        self.assertEqual(
            evs_b[-1]["content"],
            "Сейчас изучу все файлы и вернусь с подробным отчётом.\n\n"
            "Подробный отчёт: значение `KEY_METRIC=99.7`.",
        )
        self.assertEqual(len(evs_b[-1]["tool_calls"]), 1)
        self.assertEqual(evs_b[-1]["tool_calls"][0]["name"], "read_file")

        # (C) `finish_reason == "length"` mid-word -> seamless continuation WITHOUT `\n\n`
        payloads_c: list[dict[str, Any]] = []

        async def mock_sse_length_trunc(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            payloads_c.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            if len(payloads_c) == 1:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {"content": "В модуле используется конве"},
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
                                "delta": {"content": "йер NVENC с задержкой 4 мс."},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)

        evs_c = _run(run_mock(mock_sse_length_trunc))
        self.assertEqual(len(payloads_c), 2)
        self.assertEqual(evs_c[-1]["type"], "done")
        self.assertEqual(
            evs_c[-1]["content"],
            "В модуле используется конвейер NVENC с задержкой 4 мс.",
        )

        # (D) Exhausting `MAX_AGENT_AUTO_NUDGES` on repeated empty output -> honest Russian `error`, NEVER `done`
        payloads_d: list[dict[str, Any]] = []

        async def mock_sse_always_empty_thinking(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            payloads_d.append(json.loads(json.dumps(payload, ensure_ascii=False)))
            yield (
                "chunk",
                {
                    "choices": [
                        {
                            "delta": {"reasoning": f"Думаю #{len(payloads_d)}..."},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 100, "completion_tokens": 20, "cost": 0.0001},
                },
            )
            yield ("eof", None)

        evs_d = _run(run_mock(mock_sse_always_empty_thinking))
        # 1 initial round + MAX_AGENT_AUTO_NUDGES retries
        self.assertEqual(len(payloads_d), 1 + openrouter_engine.MAX_AGENT_AUTO_NUDGES)
        self.assertEqual(evs_d[-1]["type"], "error")
        self.assertFalse(any(e["type"] == "done" for e in evs_d))
        self.assertIn("без полного итогового отчёта", evs_d[-1]["error"])
        self.assertIn("Думаю #1", evs_d[-1]["thinking"])
        self.assertEqual(
            evs_d[-1]["usage"]["input_tokens"],
            100 * (1 + openrouter_engine.MAX_AGENT_AUTO_NUDGES),
        )

        # (E) Zero false positives on short finished answers, `?` questions, `</TASK_PROFILE>`, and empty mocks
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                "Готово! Документ создан.", post_tool_text="Готово! Документ создан.", had_tool_calls_in_turn=True
            ),
            (False, ""),
        )
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                "Правка и команда выполнены.", post_tool_text="Правка и команда выполнены.", had_tool_calls_in_turn=True
            ),
            (False, ""),
        )
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn("Обычный чат ок."),
            (False, ""),
        )
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                "Сейчас изучу файлы. Уточните, «какую ветку проверить?»"
            ),
            (False, ""),
        )
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                "```json\n{\"a\": 1}\n<TASK_PROFILE>ok</TASK_PROFILE>"
            ),
            (False, ""),
        )
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn(
                "", had_tool_calls_in_turn=False, had_thinking_in_turn=False
            ),
            (False, ""),
        )
        # Positive check for unclosed code fence
        self.assertEqual(
            openrouter_engine.detect_unfinished_openrouter_turn("```python\ndef f():\n    return 1"),
            (True, "truncated_syntax"),
        )

    # ------------------------------------------------------------------
    # Test 05: DeepSeek native `<｜tool▁calls▁begin｜>` tokens (3 formats + RBAC) & unclosed `<think>` fallback
    # ------------------------------------------------------------------
    def test_05_deepseek_native_tool_calls_begin_tokens_and_unclosed_think_fallback(self) -> None:
        allowed_ro = {"read_file", "grep_search", "list_dir", "find_by_name"}

        # 1) Fullwidth `function<｜tool▁sep｜>read_file\n```json\n{...}\n````
        raw_fullwidth = (
            "Проверяю HUD:\n"
            "<｜tool▁calls▁begin｜>"
            "<｜tool▁call▁begin｜>function<｜tool▁sep｜>read_file\n"
            '```json\n{"path": "src/hud.ts"}\n```'
            "<｜tool▁call▁end｜>"
            "<｜tool▁calls▁end｜>"
        )
        calls_fw, clean_fw = openrouter_engine._extract_textual_tool_calls_fallback(
            raw_fullwidth, allowed_ro
        )
        self.assertEqual(len(calls_fw), 1)
        self.assertEqual(calls_fw[0]["function"]["name"], "read_file")
        self.assertEqual(json.loads(calls_fw[0]["function"]["arguments"]), {"path": "src/hud.ts"})
        self.assertEqual(clean_fw, "Проверяю HUD:")
        self.assertNotIn("tool▁calls▁begin", clean_fw)

        # 2) Compact variant without `function<｜tool▁sep｜>` AND pure JSON without `<sep>`
        raw_compact = (
            "<｜tool▁call▁begin｜>read_file<｜tool▁sep｜>"
            '{"path": "src/hud.ts"}<｜tool▁call▁end｜>\n'
            "<｜tool▁call▁begin｜>"
            '{"name": "grep_search", "arguments": {"query": "NVENC"}}'
            "<｜tool▁call▁end｜>"
        )
        calls_cmp, clean_cmp = openrouter_engine._extract_textual_tool_calls_fallback(
            raw_compact, allowed_ro
        )
        self.assertEqual([c["function"]["name"] for c in calls_cmp], ["read_file", "grep_search"])
        self.assertEqual(clean_cmp, "")

        # 3) ASCII variant `<|tool_calls_begin|>` + RBAC rejection of disallowed `write_file` in `read_only`
        raw_ascii_rbac = (
            "<|tool_calls_begin|>"
            '<|tool_call_begin|>function<|tool_sep|>grep_search\n{"query": "HUD_OK"}<|tool_call_end|>'
            '<|tool_call_begin|>function<|tool_sep|>write_file\n{"path": "pwn.txt", "content": "x"}<|tool_call_end|>'
            "<|tool_calls_end|>"
        )
        calls_ascii, clean_ascii = openrouter_engine._extract_textual_tool_calls_fallback(
            raw_ascii_rbac, allowed_ro
        )
        self.assertEqual(len(calls_ascii), 1)
        self.assertEqual(calls_ascii[0]["function"]["name"], "grep_search")
        self.assertEqual(clean_ascii, "")

        # Pure disallowed call must return empty list and NOT execute
        calls_denied, _ = openrouter_engine._extract_textual_tool_calls_fallback(
            '<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>write_file\n{"path": "a.txt", "content": "x"}<｜tool▁call▁end｜><｜tool▁calls▁end｜>',
            allowed_ro,
        )
        self.assertEqual(calls_denied, [])

        # 4) E2E unclosed `<think>` tail tool-call extraction inside `stream_openrouter_turn`
        proj_dir = self._make_project("DeepSeekNativeProj")
        (proj_dir / "src").mkdir(parents=True, exist_ok=True)
        (proj_dir / "src" / "hud.ts").write_text("export const HUD_FPS = 120;\n", encoding="utf-8")

        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="DeepSeekNativeProj",
                project_path=str(proj_dir),
                title="Unclosed Think Fallback",
                model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                access_mode="read_only",
            )
        )

        round_num = 0

        async def mock_sse_unclosed_think(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal round_num
            round_num += 1
            if round_num == 1:
                # Model opens `<think>` and emits DeepSeek native tool call WITHOUT closing `</think>`!
                unclosed = (
                    "<think>Нужно прочитать src/hud.ts чтобы узнать FPS.\n"
                    "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>read_file\n"
                    '```json\n{"path": "src/hud.ts"}\n```'
                    "<｜tool▁call▁end｜><｜tool▁calls▁end｜>"
                )
                yield ("chunk", {"choices": [{"delta": {"content": unclosed}, "finish_reason": "stop"}]})
                yield ("eof", None)
            else:
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {"content": "Частота HUD из `src/hud.ts`: `HUD_FPS = 120`."},
                                "finish_reason": "stop",
                            }
                        ]
                    },
                )
                yield ("eof", None)

        async def run_unclosed():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(
                    openrouter_engine,
                    "_iter_openrouter_sse_round",
                    side_effect=mock_sse_unclosed_think,
                ),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="DeepSeekNativeProj",
                    model="openrouter:deepseek/deepseek-v4.1-flash-1017@high",
                    access_mode="read_only",
                    prompt="Какой HUD_FPS в src/hud.ts?",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                ):
                    evs.append(ev)
            return evs

        evs_unclosed = _run(run_unclosed())
        self.assertEqual(round_num, 2)
        done_u = next(e for e in evs_unclosed if e["type"] == "done")
        self.assertIn("HUD_FPS = 120", done_u["content"])
        self.assertIn("Нужно прочитать src/hud.ts", done_u["thinking"])
        self.assertNotIn("tool▁calls▁begin", done_u["thinking"])
        self.assertNotIn("tool▁call▁begin", done_u["thinking"])
        self.assertEqual(len(done_u["tool_calls"]), 1)
        self.assertEqual(done_u["tool_calls"][0]["name"], "read_file")
        self.assertEqual(done_u["tool_calls"][0]["status"], "done")
        self.assertIn("HUD_FPS = 120", done_u["tool_calls"][0]["result_preview"])

    # ------------------------------------------------------------------
    # Test 06: System prompt budget discipline, anti-promise guard, isolation & <= 48_000 cap
    # ------------------------------------------------------------------
    def test_06_system_prompt_budget_discipline_and_48k_cap_preserved(self) -> None:
        self.assertEqual(openrouter_engine.MAX_AGENT_TOOL_ROUNDS, 35)
        self.assertEqual(openrouter_engine.AGENT_TOOL_ROUND_WARN_REMAINING, 3)
        self.assertEqual(openrouter_engine.MAX_READONLY_AGENT_TOOL_ROUNDS, 60)
        self.assertEqual(openrouter_engine.READONLY_TOOL_ROUND_WARN_REMAINING, 5)
        self.assertEqual(openrouter_engine.MAX_AGENT_AUTO_NUDGES, 4)

        proj_dir = self._make_project("PromptBudgetProj")

        # Seed MCP custom_rules alongside agent_rules to confirm strict isolation
        _run(
            database.upsert_user_openrouter_config(
                "admin",
                custom_rules="MCP_SECRET_RULE_ENGLISH_IN_RUSSIAN_OUT",
                agent_rules="DIRECT_AGENT_RULE_CONCISE",
            )
        )
        bundle = _run(database.get_user_openrouter_secret_bundle("admin"))
        assert bundle is not None

        prompt_with_tools = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="project",
            access_mode="read_only",
            execution_contour="files_only",
            project_name="PromptBudgetProj",
            project_dir=proj_dir,
            user_global_rules="GLOBAL_RULE_MARKER",
            project_hub_rules="PROJECT_HUB_MARKER",
            project_pulse_block="<PROJECT_PULSE>PULSE_MARKER</PROJECT_PULSE>",
            agent_rules=str(bundle["agent_rules"]),
            compacted_summary="SUMMARY_MARKER",
            referenced_chat_blocks=["REF_BLOCK_MARKER"],
            allowed_tool_names=["read_file", "grep_search", "list_dir", "find_by_name"],
            tools_enabled=True,
        )

        # Discipline rules present when `tools_enabled=True`
        self.assertIn("60 инструментальных раундов", prompt_with_tools)
        self.assertIn("grep_search", prompt_with_tools)
        self.assertIn("start_line", prompt_with_tools)
        self.assertIn("фоновых процессов", prompt_with_tools)
        self.assertIn("сейчас изучу файлы и вернусь с отчётом", prompt_with_tools)

        # Strict isolation from MCP `custom_rules`
        self.assertIn("DIRECT_AGENT_RULE_CONCISE", prompt_with_tools)
        self.assertNotIn("MCP_SECRET_RULE_ENGLISH_IN_RUSSIAN_OUT", prompt_with_tools)

        # Exact section order preserved
        markers = [
            "GLOBAL_RULE_MARKER",
            "PROJECT_HUB_MARKER",
            "PULSE_MARKER",
            "DIRECT_AGENT_RULE_CONCISE",
            "SUMMARY_MARKER",
            "REF_BLOCK_MARKER",
        ]
        positions = [prompt_with_tools.index(m) for m in markers]
        self.assertEqual(positions, sorted(positions))
        self.assertLessEqual(len(prompt_with_tools), 48_000)

        # No round-budget block when `tools_enabled=False`
        prompt_no_tools = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="project",
            access_mode="read_only",
            execution_contour="files_only",
            project_name="PromptBudgetProj",
            project_dir=proj_dir,
            allowed_tool_names=[],
            tools_enabled=False,
        )
        self.assertNotIn("60 инструментальных раундов", prompt_no_tools)

        # Strict <= 48_000 cap on oversized input
        oversized = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="project",
            access_mode="read_only",
            execution_contour="files_only",
            project_name="PromptBudgetProj",
            project_dir=proj_dir,
            project_hub_rules="X" * 60_000,
            allowed_tool_names=["read_file"],
            tools_enabled=True,
        )
        self.assertLessEqual(len(oversized), 48_000)


if __name__ == "__main__":
    unittest.main()
