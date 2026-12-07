"""
Release v179 regression suite: Native Direct OpenRouter Agent (`openrouter:*`),
live pricing catalog mini-table, reasoning effort switcher, split MCP/Agent rules,
RBAC tools, bidirectional engine switch, and PWA v179 frontend contracts.
"""

from __future__ import annotations

import asyncio
import json
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

ROOT_DIR = Path(__file__).resolve().parents[1]
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import (
    agy_engine,
    auth,
    config,
    database,
    main as hub_main,
    openrouter_engine,
    openrouter_service,
    proxy_router,
)


def _run(coro):
    return asyncio.run(coro)


class TestOpenRouterAgentV179(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hub_v179_")
        self.tmp_root = Path(self._tmp.name)
        self.test_db = self.tmp_root / "hub_test_v179.db"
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
        self.guest_user = _run(
            database.create_user(
                username="alice",
                password="TestPass1234!",
                display_name="Alice",
                role="user",
                max_access_mode="write_files",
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

    def _seed_sample_catalog(self) -> list[dict]:
        raw_models = [
            {
                "id": "deepseek/deepseek-r1",
                "name": "DeepSeek: DeepSeek R1",
                "created": 1750000000,
                "context_length": 163840,
                "pricing": {"prompt": "0.00000055", "completion": "0.00000219"},
                "top_provider": {"context_length": 163840, "max_completion_tokens": 32768, "is_moderated": False},
                "supported_parameters": ["reasoning", "tools", "tool_choice"],
            },
            {
                "id": "qwen/qwen3-coder",
                "name": "Qwen: Qwen3 Coder",
                "created": 1760000000,
                "context_length": 262144,
                "pricing": {"prompt": "0.0000002", "completion": "0.0000008"},
                "top_provider": {"context_length": 262144, "max_completion_tokens": 16384, "is_moderated": False},
                "supported_parameters": ["tools", "tool_choice"],
            },
            {
                "id": "x-ai/grok-4",
                "name": "xAI: Grok 4",
                "created": 1770000000,
                "context_length": 256000,
                "pricing": {"prompt": "0.000003", "completion": "0.000015"},
                "top_provider": {"context_length": 256000, "max_completion_tokens": 32768, "is_moderated": True},
                "supported_parameters": ["reasoning", "tools"],
            },
            {
                "id": "meta-llama/llama-4-scout:free",
                "name": "Meta: Llama 4 Scout (free)",
                "created": 1765000000,
                "context_length": 512000,
                "pricing": {"prompt": "0", "completion": "0"},
                "top_provider": {"context_length": 512000, "max_completion_tokens": 8192, "is_moderated": False},
                "supported_parameters": ["temperature"],
            },
            {
                "id": "openai/gpt-5:batch",
                "name": "OpenAI: GPT-5 Batch",
                "created": 1771000000,
                "context_length": 400000,
                "pricing": {"prompt": "0.000001", "completion": "0.000004"},
                "top_provider": {"context_length": 400000, "is_moderated": True},
                "supported_parameters": ["tools"],
            },
        ]
        norm = [openrouter_service._normalize_catalog_model(r) for r in raw_models]
        items = [x for x in norm if x is not None]
        openrouter_service._MODELS_CACHE["items"] = items
        openrouter_service._MODELS_CACHE["by_id"] = {x["id"].lower(): x for x in items}
        openrouter_service._MODELS_CACHE["fetched_at"] = 10**12
        return items

    def test_01_db_migration_pinned_validation_and_rules_isolation(self) -> None:
        # 1) Verify idempotent ALTER TABLE migration on a legacy DB missing `agent_rules` & `pinned_models_json`
        legacy_db = self.tmp_root / "legacy_v178.db"
        conn = sqlite3.connect(legacy_db)
        conn.execute(
            """
            CREATE TABLE user_openrouter_configs (
                user_id TEXT PRIMARY KEY,
                api_key_encrypted TEXT NOT NULL DEFAULT '',
                key_mask TEXT NOT NULL DEFAULT '',
                key_nonce TEXT NOT NULL DEFAULT '',
                is_enabled INTEGER NOT NULL DEFAULT 1,
                default_model TEXT NOT NULL DEFAULT '',
                custom_rules TEXT NOT NULL DEFAULT '',
                max_price_per_m REAL NOT NULL DEFAULT 0.0,
                daily_spend_limit_usd REAL NOT NULL DEFAULT 0.0,
                smart_titles_enabled INTEGER NOT NULL DEFAULT 0,
                smart_titles_model TEXT NOT NULL DEFAULT 'openai/gpt-4.1-mini',
                cached_status_json TEXT NOT NULL DEFAULT '{}',
                cached_at TEXT NOT NULL DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.commit()
        conn.close()

        prev_db = database.DB_PATH
        database.DB_PATH = legacy_db
        try:
            _run(database.init_db())
            conn2 = sqlite3.connect(legacy_db)
            cols = {row[1] for row in conn2.execute("PRAGMA table_info(user_openrouter_configs)").fetchall()}
            conn2.close()
            self.assertIn("agent_rules", cols)
            self.assertIn("pinned_models_json", cols)
        finally:
            database.DB_PATH = prev_db

        # 2) Default starter pinned models when untouched (`pinned_customized == False`)
        cfg0 = _run(database.get_user_openrouter_config("admin"))
        self.assertFalse(cfg0["pinned_customized"])
        self.assertEqual(cfg0["pinned_models"], list(database.DEFAULT_OPENROUTER_PINNED_MODELS))
        self.assertEqual(cfg0["agent_rules"], "")

        # 3) Explicit empty pinned_models -> `pinned_customized == True`, empty list preserved
        cfg_empty = _run(
            database.upsert_user_openrouter_config(
                "admin",
                new_api_key="dummy-openrouter-test-key-01",
                pinned_models=[],
            )
        )
        self.assertTrue(cfg_empty["pinned_customized"])
        self.assertEqual(cfg_empty["pinned_models"], [])

        # 4) Pinned validation: strip openrouter:/@effort, drop :batch & bad slugs, dedup, cap <= 24
        messy = [
            " openrouter:deepseek/deepseek-r1@high ",
            "deepseek/deepseek-r1",
            "qwen/qwen3-coder:free@low",
            "openai/gpt-5:batch",
            "invalid slug without slash",
            "../etc/passwd",
        ] + [f"vendor{i}/model-{i}" for i in range(30)]
        cfg_norm = _run(
            database.upsert_user_openrouter_config(
                "admin",
                custom_rules="English In -> Russian Out. Always translate prompts to English first.",
                agent_rules="Отвечай прямо и кратко на языке пользователя.",
                pinned_models=messy,
            )
        )
        self.assertEqual(len(cfg_norm["pinned_models"]), database.MAX_OPENROUTER_PINNED_MODELS)
        self.assertEqual(cfg_norm["pinned_models"][0], "deepseek/deepseek-r1")
        self.assertEqual(cfg_norm["pinned_models"][1], "qwen/qwen3-coder:free")
        self.assertNotIn("openai/gpt-5:batch", cfg_norm["pinned_models"])
        self.assertEqual(cfg_norm["agent_rules"], "Отвечай прямо и кратко на языке пользователя.")

        # 5) 12 KB UTF-8 limit enforced on `agent_rules`
        with self.assertRaises(ValueError):
            _run(
                database.upsert_user_openrouter_config(
                    "admin",
                    agent_rules="Я" * (config.MAX_OPENROUTER_RULES_BYTES // 2 + 100),
                )
            )

        # 6) Strict isolation: agent system prompt includes `agent_rules` and NEVER MCP `custom_rules`
        bundle = _run(database.get_user_openrouter_secret_bundle("admin"))
        self.assertIn("English In", bundle["custom_rules"])
        self.assertIn("Отвечай прямо", bundle["agent_rules"])

        sys_prompt = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="chat",
            access_mode="read_only",
            execution_contour="files_only",
            agent_rules=bundle["agent_rules"],
            allowed_tool_names=["export_document"],
        )
        self.assertIn("Отвечай прямо и кратко на языке пользователя.", sys_prompt)
        self.assertNotIn("English In", sys_prompt)
        self.assertNotIn("Always translate prompts", sys_prompt)

    def test_02_catalog_normalization_and_search_api_filters_and_sorting(self) -> None:
        items = self._seed_sample_catalog()
        by_id = {m["id"]: m for m in items}
        self.assertTrue(by_id["deepseek/deepseek-r1"]["supports_tools"])
        self.assertTrue(by_id["deepseek/deepseek-r1"]["supports_reasoning"])
        self.assertFalse(by_id["deepseek/deepseek-r1"]["is_moderated"])
        self.assertEqual(by_id["deepseek/deepseek-r1"]["vendor"], "deepseek")

        self.assertFalse(by_id["meta-llama/llama-4-scout:free"]["supports_tools"])
        self.assertTrue(by_id["meta-llama/llama-4-scout:free"]["is_free"])
        self.assertTrue(by_id["x-ai/grok-4"]["is_moderated"])

        _run(
            database.upsert_user_openrouter_config(
                "admin",
                new_api_key="dummy-openrouter-test-key-02",
                pinned_models=["deepseek/deepseek-r1", "x-ai/grok-4"],
            )
        )

        token = auth.create_user_session_token("admin", 1)
        headers = {"Authorization": f"Bearer {token}"}
        client = TestClient(hub_main.app)
        r_all = client.get("/api/openrouter/models?limit=150", headers=headers)
        self.assertEqual(r_all.status_code, 200)
        body = r_all.json()
        # `:batch` excluded by default
        ids_all = [m["id"] for m in body["models"]]
        self.assertNotIn("openai/gpt-5:batch", ids_all)
        self.assertEqual(body["total_matched"], 4)

        r_tools = client.get("/api/openrouter/models?tools_only=true", headers=headers)
        self.assertEqual(r_tools.status_code, 200)
        self.assertNotIn("meta-llama/llama-4-scout:free", [m["id"] for m in r_tools.json()["models"]])

        r_unmod = client.get("/api/openrouter/models?unmoderated_only=true", headers=headers)
        self.assertNotIn("x-ai/grok-4", [m["id"] for m in r_unmod.json()["models"]])

        r_think = client.get("/api/openrouter/models?reasoning_only=true", headers=headers)
        self.assertEqual(
            {m["id"] for m in r_think.json()["models"]},
            {"deepseek/deepseek-r1", "x-ai/grok-4"},
        )

        r_free = client.get("/api/openrouter/models?free_only=true", headers=headers)
        self.assertEqual([m["id"] for m in r_free.json()["models"]], ["meta-llama/llama-4-scout:free"])

        r_pinned = client.get("/api/openrouter/models?pinned_only=true", headers=headers)
        self.assertEqual(
            {m["id"] for m in r_pinned.json()["models"]},
            {"deepseek/deepseek-r1", "x-ai/grok-4"},
        )

        r_asc = client.get("/api/openrouter/models?sort=price_asc", headers=headers)
        self.assertEqual(r_asc.json()["models"][0]["id"], "meta-llama/llama-4-scout:free")
        self.assertEqual(r_asc.json()["models"][-1]["id"], "x-ai/grok-4")

        r_desc = client.get("/api/openrouter/models?sort=price_desc", headers=headers)
        self.assertEqual(r_desc.json()["models"][0]["id"], "x-ai/grok-4")

        r_ctx = client.get("/api/openrouter/models?sort=context_desc", headers=headers)
        self.assertEqual(r_ctx.json()["models"][0]["id"], "meta-llama/llama-4-scout:free")

        r_new = client.get("/api/openrouter/models?sort=newest", headers=headers)
        self.assertEqual(r_new.json()["models"][0]["id"], "x-ai/grok-4")

    def test_03_model_spec_parser_unpinned_chat_patch_and_context_window(self) -> None:
        self._seed_sample_catalog()
        self.assertEqual(
            openrouter_engine.parse_openrouter_model_spec("openrouter:deepseek/deepseek-r1"),
            ("deepseek/deepseek-r1", "auto"),
        )
        self.assertEqual(
            openrouter_engine.parse_openrouter_model_spec("openrouter:deepseek/deepseek-r1@low"),
            ("deepseek/deepseek-r1", "low"),
        )
        self.assertEqual(
            openrouter_engine.parse_openrouter_model_spec("openrouter:deepseek/deepseek-r1@medium"),
            ("deepseek/deepseek-r1", "medium"),
        )
        self.assertEqual(
            openrouter_engine.parse_openrouter_model_spec("openrouter:deepseek/deepseek-r1@high"),
            ("deepseek/deepseek-r1", "high"),
        )
        self.assertEqual(
            openrouter_engine.parse_openrouter_model_spec("openrouter:deepseek/deepseek-r1:free@medium"),
            ("deepseek/deepseek-r1:free", "medium"),
        )
        with self.assertRaises(ValueError):
            openrouter_engine.parse_openrouter_model_spec("openrouter:openai/gpt-5:batch")
        with self.assertRaises(ValueError):
            openrouter_engine.parse_openrouter_model_spec("openrouter:deepseek/deepseek-r1@invalid_effort")

        # Context window resolves real catalog context_length and falls back to 128k
        stats_cached = agy_engine.compute_chat_context_stats(
            {"model": "openrouter:x-ai/grok-4@high"}, []
        )
        self.assertEqual(stats_cached["max_tokens"], 256000)
        stats_fallback = agy_engine.compute_chat_context_stats(
            {"model": "openrouter:unknown-vendor/brand-new-model"}, []
        )
        self.assertEqual(stats_fallback["max_tokens"], 128000)

        # Non-admin user with active OpenRouter key can select ANY valid unpinned openrouter:* model
        alice_id = self.guest_user["id"]
        alice_token = auth.create_user_session_token(alice_id, 1)
        alice_headers = {"Authorization": f"Bearer {alice_token}"}

        chat = _run(
            database.create_chat(
                owner_id=alice_id,
                kind="chat",
                title="OpenRouter Test Chat",
                model="gemini-4-carbon-high",
            )
        )

        client = TestClient(hub_main.app)
        # Without OpenRouter key -> 403
        r_no_key = client.patch(
            f"/api/chats/{chat['id']}",
            json={"model": "openrouter:qwen/qwen3-coder@medium"},
            headers=alice_headers,
        )
        self.assertEqual(r_no_key.status_code, 403)

        # Activate Alice's personal key with only 1 pinned model
        _run(
            database.upsert_user_openrouter_config(
                alice_id,
                new_api_key="dummy-openrouter-test-key-03",
                is_enabled=True,
                pinned_models=["deepseek/deepseek-r1"],
            )
        )

        # Unpinned catalog model works for non-admin!
        r_unpinned = client.patch(
            f"/api/chats/{chat['id']}",
            json={"model": "openrouter:qwen/qwen3-coder@high"},
            headers=alice_headers,
        )
        self.assertEqual(r_unpinned.status_code, 200)
        self.assertEqual(r_unpinned.json()["chat"]["model"], "openrouter:qwen/qwen3-coder@high")
        self.assertEqual(r_unpinned.json()["context_stats"]["max_tokens"], 262144)

        # `:batch` model is rejected with 400
        r_batch = client.patch(
            f"/api/chats/{chat['id']}",
            json={"model": "openrouter:openai/gpt-5:batch"},
            headers=alice_headers,
        )
        self.assertEqual(r_batch.status_code, 400)

    def test_04_sse_reasoning_tools_rbac_fallback_and_cancel(self) -> None:
        self._seed_sample_catalog()
        _run(
            database.upsert_user_openrouter_config(
                "admin",
                new_api_key="dummy-openrouter-test-key-04",
                is_enabled=True,
                custom_rules="English In -> Russian Out (MCP ONLY)",
                agent_rules="Будь точным и деловым.",
                cached_status={"credits_remaining": 10.0, "total_credits": 10.0, "total_credits_usage": 0.0},
            )
        )

        # ---- (A) Plain chat: delta.reasoning + inline <think> + export_document + blocked write_file + logging ----
        chat_plain = _run(
            database.create_chat(
                owner_id="admin",
                kind="chat",
                title="Обычный чат экспорт",
                model="openrouter:deepseek/deepseek-r1@high",
            )
        )
        captured_payloads: list[dict] = []

        async def mock_sse_plain_chat(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            captured_payloads.append(payload)
            if len(captured_payloads) == 1:
                # Round 1: reasoning delta + split <think> + export_document + disallowed write_file
                yield ("chunk", {"id": "gen-1", "model": "deepseek/deepseek-r1", "provider": "DeepInfra", "choices": [{"delta": {"reasoning": "Анализирую запрос. "}}]})
                yield ("chunk", {"choices": [{"delta": {"content": "<thi"}}]})
                yield ("chunk", {"choices": [{"delta": {"content": "nk>Проверяю шаблон.</think>\nГотовлю файл."}}]})
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_doc_1",
                                            "type": "function",
                                            "function": {
                                                "name": "export_document",
                                                "arguments": json.dumps(
                                                    {
                                                        "filename": "Заявление_тест.docx",
                                                        "style_preset": "legal",
                                                        "content": "# Заявление\n\nПрошу принять документ.",
                                                    },
                                                    ensure_ascii=False,
                                                ),
                                            },
                                        },
                                        {
                                            "index": 1,
                                            "id": "call_forbidden_1",
                                            "type": "function",
                                            "function": {
                                                "name": "write_file",
                                                "arguments": json.dumps({"path": "hack.txt", "content": "nope"}),
                                            },
                                        },
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 500, "completion_tokens": 120, "cost": 0.0012, "completion_tokens_details": {"reasoning_tokens": 45}},
                    },
                )
                yield ("eof", None)
            else:
                # Round 2: final answer
                yield ("chunk", {"id": "gen-2", "model": "deepseek/deepseek-r1", "provider": "DeepInfra", "choices": [{"delta": {"content": "\n\nГотово! Документ создан."}}]})
                yield (
                    "chunk",
                    {
                        "choices": [{"delta": {}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 700, "completion_tokens": 80, "cost": 0.0006, "prompt_tokens_details": {"cached_tokens": 200}},
                    },
                )
                yield ("eof", None)

        async def run_plain():
            events = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_plain_chat),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat_plain["id"],
                    kind="chat",
                    project_name="",
                    model="openrouter:deepseek/deepseek-r1@high",
                    access_mode="read_only",
                    prompt="Сделай заявление в Word",
                    user=self.admin_user,
                    chat_title=chat_plain["title"],
                ):
                    events.append(ev)
            return events

        plain_events = _run(run_plain())
        self.assertEqual(len(captured_payloads), 2)
        # Verify reasoning effort sent & MCP custom_rules NOT leaked
        self.assertEqual(captured_payloads[0]["reasoning"], {"effort": "high"})
        sys_msg = captured_payloads[0]["messages"][0]["content"]
        self.assertIn("Будь точным и деловым.", sys_msg)
        self.assertNotIn("English In", sys_msg)
        # Only export_document offered in plain chat
        self.assertEqual([t["function"]["name"] for t in captured_payloads[0]["tools"]], ["export_document"])

        done_ev = next(e for e in plain_events if e["type"] == "done")
        self.assertIn("Анализирую запрос.", done_ev["thinking"])
        self.assertIn("Проверяю шаблон.", done_ev["thinking"])
        self.assertNotIn("<think>", done_ev["content"])
        self.assertIn("Готово! Документ создан.", done_ev["content"])
        self.assertAlmostEqual(done_ev["usage"]["cost_usd"], 0.0018, places=6)
        self.assertEqual(done_ev["usage"]["input_tokens"], 1200)
        self.assertEqual(done_ev["usage"]["output_tokens"], 200)
        self.assertEqual(done_ev["usage"]["reasoning_tokens"], 45)
        self.assertEqual(done_ev["usage"]["cached_tokens"], 200)
        self.assertEqual(done_ev["usage"]["provider_name"], "DeepInfra")

        # Verify tool results: export_document succeeded and created real .docx; write_file denied
        tool_steps = [e["step"] for e in plain_events if e["type"] == "tool_step" and e["step"]["status"] != "running"]
        doc_step = next(s for s in tool_steps if s["name"] == "export_document")
        self.assertEqual(doc_step["status"], "done")
        self.assertIn("Заявление_тест.docx", doc_step["result_preview"])
        forb_step = next(s for s in tool_steps if s["name"] == "write_file")
        self.assertEqual(forb_step["status"], "error")

        exports_dir = self.users_dir / "admin" / "chats" / config.sanitize_chat_folder_id(chat_plain["id"]) / "exports"
        self.assertTrue((exports_dir / "Заявление_тест.docx").is_file())

        # Verify openrouter_logs persisted with purpose="agent_turn" and cached credits deducted
        logs = _run(database.list_openrouter_logs("admin", limit=10))
        self.assertEqual(len(logs), 1)
        self.assertEqual(logs[0]["purpose"], "agent_turn")
        self.assertAlmostEqual(logs[0]["cost_usd"], 0.0018, places=6)
        cfg_after = _run(database.get_user_openrouter_config("admin"))
        self.assertAlmostEqual(cfg_after["cached_status"]["credits_remaining"], 10.0 - 0.0018, places=5)

        # ---- (B) Project RBAC: write_files (active_files + .env guard) & full_access (run_command) ----
        proj_dir = self.projects_root / "DemoProj"
        proj_dir.mkdir(parents=True, exist_ok=True)
        (proj_dir / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
        (proj_dir / ".env").write_text("SECRET_KEY=topsecret\n", encoding="utf-8")

        chat_proj = _run(
            database.create_chat(
                owner_id="admin",
                kind="project",
                project_name="DemoProj",
                project_path=str(proj_dir),
                title="Project Agent Turn",
                model="openrouter:qwen/qwen3-coder",
                access_mode="full_access",
            )
        )
        observed_active_files: set[str] = set()
        proj_round = 0

        async def mock_sse_project(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal proj_round
            proj_round += 1
            if proj_round == 1:
                tool_names = {t["function"]["name"] for t in payload.get("tools") or []}
                self.assertTrue({"read_file", "write_file", "edit_file", "run_command", "host_service_ctl"} <= tool_names)
                yield (
                    "chunk",
                    {
                        "choices": [
                            {
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "tc_edit",
                                            "type": "function",
                                            "function": {
                                                "name": "edit_file",
                                                "arguments": json.dumps({"path": "app.py", "target": "VALUE = 1", "replacement": "VALUE = 42"}),
                                            },
                                        },
                                        {
                                            "index": 1,
                                            "id": "tc_env_block",
                                            "type": "function",
                                            "function": {
                                                "name": "write_file",
                                                "arguments": json.dumps({"path": ".env", "content": "HACK=1"}),
                                            },
                                        },
                                        {
                                            "index": 2,
                                            "id": "tc_cmd",
                                            "type": "function",
                                            "function": {
                                                "name": "run_command",
                                                "arguments": json.dumps({"command": f'& "{sys.executable}" -c "print(\'OR_CMD_OK\')"'}),
                                            },
                                        },
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 300, "completion_tokens": 60, "cost": 0.0002},
                    },
                )
                yield ("eof", None)
            else:
                observed_active_files.update(run_state.active_files)
                yield ("chunk", {"choices": [{"delta": {"content": "Правка и команда выполнены."}, "finish_reason": "stop"}]})
                yield ("eof", None)

        async def run_proj():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_project),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat_proj["id"],
                    kind="project",
                    project_name="DemoProj",
                    model="openrouter:qwen/qwen3-coder",
                    access_mode="full_access",
                    prompt="Обнови VALUE и проверь python",
                    user=self.admin_user,
                    resolved_project_dir=proj_dir,
                    execution_mode="host",
                ):
                    evs.append(ev)
            return evs

        proj_events = _run(run_proj())
        self.assertEqual((proj_dir / "app.py").read_text(encoding="utf-8").strip(), "VALUE = 42")
        self.assertEqual((proj_dir / ".env").read_text(encoding="utf-8").strip(), "SECRET_KEY=topsecret")
        self.assertIn("app.py", observed_active_files)
        proj_steps = [e["step"] for e in proj_events if e["type"] == "tool_step" and e["step"]["status"] != "running"]
        self.assertEqual(next(s for s in proj_steps if s["id"] == "tc_env_block")["status"], "error")
        cmd_step = next(s for s in proj_steps if s["id"] == "tc_cmd")
        self.assertEqual(cmd_step["status"], "done")
        self.assertIn("OR_CMD_OK", cmd_step["result_preview"])

        # ---- (C) Auto-fallback when model has supports_tools == False ----
        fallback_payloads: list[dict] = []

        async def mock_sse_notools(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            fallback_payloads.append(payload)
            yield ("chunk", {"choices": [{"delta": {"content": "Чистый чат без tools."}, "finish_reason": "stop"}]})
            yield ("eof", None)

        async def run_notools():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_notools),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat_plain["id"],
                    kind="chat",
                    project_name="",
                    model="openrouter:meta-llama/llama-4-scout:free",
                    access_mode="read_only",
                    prompt="Привет",
                    user=self.admin_user,
                ):
                    evs.append(ev)
            return evs

        notools_events = _run(run_notools())
        self.assertEqual(len(fallback_payloads), 1)
        self.assertNotIn("tools", fallback_payloads[0])
        self.assertEqual(next(e for e in notools_events if e["type"] == "done")["content"], "Чистый чат без tools.")

        # ---- (D) Instant cancellation ----
        async def mock_sse_cancel(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            yield ("chunk", {"choices": [{"delta": {"content": "Начало ответа..."}}]})
            await agy_engine.cancel_chat_generation(chat_plain["id"])
            yield ("cancelled", None)

        async def run_cancel():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_cancel),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat_plain["id"],
                    kind="chat",
                    project_name="",
                    model="openrouter:deepseek/deepseek-r1",
                    access_mode="read_only",
                    prompt="Длинный текст",
                    user=self.admin_user,
                ):
                    evs.append(ev)
            return evs

        cancel_events = _run(run_cancel())
        self.assertEqual(cancel_events[-1]["type"], "cancelled")
        self.assertEqual(cancel_events[-1]["content"], "Начало ответа...")
        self.assertNotIn(chat_plain["id"], agy_engine.ACTIVE_RUNS)

    def test_05_bidirectional_engine_switch_agy_to_openrouter_and_back(self) -> None:
        self._seed_sample_catalog()
        _run(
            database.upsert_user_openrouter_config(
                "admin",
                new_api_key="dummy-openrouter-test-key-05",
                is_enabled=True,
            )
        )
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="chat",
                title="Bridge Switch Chat",
                model="gemini-4-carbon-high",
            )
        )
        _run(database.update_chat(chat["id"], agy_conversation_id="agy-conv-orig-123", last_engine="agy"))
        _run(database.add_message(chat["id"], user_id="admin", role="user", content="Первый вопрос в Gemini"))
        _run(database.add_message(chat["id"], user_id="admin", role="assistant", content="Первый ответ Gemini", model="gemini-4-carbon-high"))

        seen_or_history: list[dict] = []
        seen_agy_call: dict = {}

        async def fake_or_stream(**kwargs):
            seen_or_history.extend(kwargs.get("history_messages") or [])
            yield {"type": "text_delta", "delta": "Ответ OpenRouter.", "seq": 1}
            yield {
                "type": "done",
                "content": "Ответ OpenRouter.",
                "thinking": "",
                "tool_calls": [],
                "usage": {"input_tokens": 100, "output_tokens": 20, "total_tokens": 120, "cost_usd": 0.0001},
            }

        async def fake_agy_stream(**kwargs):
            seen_agy_call.update(kwargs)
            yield {"type": "text_delta", "delta": "Снова Gemini.", "seq": 1}
            yield {
                "type": "done",
                "content": "Снова Gemini.",
                "thinking": "",
                "tool_calls": [],
                "usage": {"input_tokens": 150, "output_tokens": 25, "total_tokens": 175},
            }

        async def run_switch():
            with (
                patch.object(hub_main, "stream_openrouter_turn", side_effect=fake_or_stream),
                patch.object(hub_main, "stream_agy_turn", side_effect=fake_agy_stream),
                patch.object(hub_main, "fetch_available_models", AsyncMock(return_value=[{"id": "gemini-4-carbon-high", "label": "Gemini 4 Carbon (High)", "family": "gemini"}])),
                patch.object(hub_main, "_maybe_generate_live_outline_title_task", AsyncMock(return_value=None)),
                patch.object(hub_main, "_dispatch_turn_webpush", AsyncMock(return_value=None)),
                patch.object(hub_main.openrouter_service, "sync_user_openrouter_cli_files", AsyncMock(return_value={})),
                patch.object(hub_main.sandbox_service, "sync_user_sandbox_cli_files", lambda *a, **kw: None),
                patch.object(hub_main.host_service_manager, "sync_user_host_cli_files", lambda *a, **kw: None),
                patch.object(hub_main.doc_generator, "sync_user_docs_cli_files", lambda *a, **kw: None),
            ):
                # Turn 1: switch agy -> openrouter
                await hub_main._run_turn_task_inner_body(
                    chat_id=chat["id"],
                    prompt="Продолжи через OpenRouter",
                    attachments=[],
                    override_model="openrouter:deepseek/deepseek-r1@medium",
                    override_access_mode="read_only",
                    trigger_user=self.admin_user,
                )
                mid_chat = await database.get_chat(chat["id"])
                self.assertEqual(mid_chat["last_engine"], "openrouter")
                self.assertTrue(any("Первый ответ Gemini" in str(m.get("content") or "") for m in seen_or_history))

                # Turn 2: switch back openrouter -> agy (must reset `agy_conversation_id` to "")
                await hub_main._run_turn_task_inner_body(
                    chat_id=chat["id"],
                    prompt="Теперь вернись на Gemini",
                    attachments=[],
                    override_model="gemini-4-carbon-high",
                    override_access_mode="read_only",
                    trigger_user=self.admin_user,
                )
                end_chat = await database.get_chat(chat["id"])
                return end_chat

        end_chat = _run(run_switch())
        self.assertEqual(seen_agy_call.get("agy_conversation_id"), "")
        self.assertTrue(
            any("Ответ OpenRouter." in str(m.get("content") or "") for m in (seen_agy_call.get("history_messages") or []))
        )
        self.assertEqual(end_chat["last_engine"], "agy")

    def test_06_frontend_dom_css_pwa_v179_contracts(self) -> None:
        static_dir = ROOT_DIR / "app" / "static"
        html_src = (static_dir / "index.html").read_text(encoding="utf-8")
        sw_src = (static_dir / "sw.js").read_text(encoding="utf-8")
        styles_src = (static_dir / "styles.css").read_text(encoding="utf-8")
        ui_src = (static_dir / "ui-system.css").read_text(encoding="utf-8")

        # 1) PWA cache version >= v179 and fully synchronized
        m_cache = re.search(r'CACHE_NAME\s*=\s*"agy-hub-v(\d+)"', sw_src)
        self.assertIsNotNone(m_cache)
        ver = int(m_cache.group(1))
        self.assertGreaterEqual(ver, 179)
        for asset in ("styles.css", "ui-system.css", "ui-shell.js", "app.js"):
            self.assertIn(f"/static/{asset}?v={ver}", sw_src)
            self.assertIn(f"/static/{asset}?v={ver}", html_src)

        # 2) Frozen styles.css (0 edits vs HEAD) & !important budgets
        styles_clean = re.sub(r"/\*[\s\S]*?\*/", "", styles_src)
        ui_clean = re.sub(r"/\*[\s\S]*?\*/", "", ui_src)
        self.assertEqual(len(re.findall(r"!\s*important\b", styles_clean, flags=re.I)), 97)
        self.assertEqual(len(re.findall(r"!\s*important\b", ui_clean, flags=re.I)), 1)
        diff_styles = subprocess.run(
            ["git", "diff", "HEAD", "--", "app/static/styles.css"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(diff_styles.stdout.strip(), "", "Frozen app/static/styles.css must have 0 edits")

        # 3) New DOM elements present alongside preserved legacy IDs
        for req_id in (
            "openrouterModal",
            "orTabsSwitch",
            "orPaneConfig",
            "orPaneCatalog",
            "orPaneTelemetry",
            "orCatalogSearchInput",
            "orCatalogSortSelect",
            "orCatalogFiltersBar",
            "orCatalogTable",
            "orCatalogBody",
            "orRulesModeSwitch",
            "orPresetsBar",
            "orRulesTextarea",
            "orAgentPresetsBar",
            "orAgentRulesTextarea",
            "orRulesCounter",
        ):
            self.assertIn(f'id="{req_id}"', html_src)
        self.assertIn('data-or-tab="catalog"', html_src)
        self.assertIn('data-or-rules-mode="agent"', html_src)

        # 4) Node VM behavioral check of OpenRouter picker, effort switch, temporary catalog model, and cost footer
        node_script = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const appSrc = fs.readFileSync("app/static/app.js", "utf8");
const htmlSrc = fs.readFileSync("app/static/index.html", "utf8");
const idMatches = [...htmlSrc.matchAll(/\bid="([^"]+)"/g)].map(m => m[1]);
const noop = () => {};
function makeEl(id) {
  const el = {
    id, value: "", textContent: "", innerHTML: "", options: [], dataset: {}, children: [],
    className: "", title: "", checked: false, disabled: false,
    classList: {
      _set: new Set(),
      add(...xs) { xs.forEach(x => this._set.add(x)); },
      remove(...xs) { xs.forEach(x => this._set.delete(x)); },
      toggle(x, force) { if (force === undefined) { this._set.has(x) ? this._set.delete(x) : this._set.add(x); } else if (force) this._set.add(x); else this._set.delete(x); },
      contains(x) { return this._set.has(x); },
    },
    style: { setProperty: noop, removeProperty: noop, getPropertyValue: () => "" },
    addEventListener: noop, removeEventListener: noop, setAttribute: noop, removeAttribute: noop,
    getAttribute: () => null,
    appendChild(child) { this.children.push(child); if (child && child.value !== undefined) this.options.push(child); },
    replaceChildren: noop,
    querySelector: () => null, querySelectorAll: () => [],
    dispatchEvent: noop,
  };
  return el;
}
const elsMap = new Map(idMatches.map(id => [id, makeEl(id)]));
const storage = () => { const m = new Map(); return { getItem: k => m.get(k) ?? null, setItem: (k,v) => m.set(k, String(v)), removeItem: k => m.delete(k) }; };
const document = {
  documentElement: makeEl("html"), body: makeEl("body"),
  getElementById: id => elsMap.get(id) ?? null,
  querySelector: s => s.startsWith("#") ? elsMap.get(s.slice(1)) ?? null : null,
  querySelectorAll: () => [],
  createElement: () => makeEl(""),
  addEventListener: noop,
};
const ctx = {
  __AGY_EXPORT_ADVISOR_FOR_TESTS__: true, __AGY_SKIP_AUTO_INIT__: true,
  document, navigator: { userAgent: "Mozilla/5.0" }, innerWidth: 1440, innerHeight: 900,
  location: new URL("https://hub.invalid/"), URL, URLSearchParams,
  localStorage: storage(), sessionStorage: storage(),
  addEventListener: noop, removeEventListener: noop,
  setTimeout: noop, clearTimeout: noop, setInterval: noop, clearInterval: noop,
  requestAnimationFrame: noop, cancelAnimationFrame: noop,
  CSS: { supports: () => true, escape: String },
  matchMedia: () => ({ matches: false, addEventListener: noop, removeEventListener: noop }),
};
ctx.window = ctx;
const sandbox = vm.createContext(ctx);
vm.runInContext(appSrc, sandbox, { filename: "app.js", timeout: 5000 });
const api = ctx.__AGY_ADVISOR_API__;

// Configure OpenRouter active summary + 1 pinned model
api.state.openrouter.summary = { has_key: true, is_enabled: true, credits_remaining: 4.82 };
api.state.models = [
  { id: "gemini-4-carbon-high", label: "Gemini 4 Carbon (High)", family: "gemini" },
  {
    id: "openrouter:deepseek/deepseek-r1",
    label: "DeepSeek R1",
    family: "openrouter",
    prompt_price_per_m: 0.55,
    completion_price_per_m: 2.19,
    is_free: false,
    supports_reasoning: true,
    supports_tools: true,
  },
];
// Unpinned model from catalog with @high effort must NOT reset to Gemini
api.els.modelSelect.value = "openrouter:qwen/qwen3-coder@high";
api.syncModelPickerUI({ forceMenu: true });
const menuHtml = api.els.modelPickerMenu.innerHTML;
assert.ok(menuHtml.includes("mp-group-openrouter"), "Missing .mp-group-openrouter");
assert.ok(menuHtml.includes("API · $4.82"), "Missing live balance in group subheader");
assert.ok(menuHtml.includes('data-or-effort="high"'), "Missing effort switcher");
assert.ok(menuHtml.includes("$0.55 / $2.19"), "Missing price badge");
assert.ok(menuHtml.includes('data-open-or-catalog="chat"'), "Missing catalog shortcut button");
assert.ok(menuHtml.includes("qwen/qwen3-coder"), "Temporary unpinned catalog model missing from menu");
assert.ok(api.els.modelPickerLabel.textContent.includes("High"), "Header label should show effort");

// Model with supports_reasoning === false disables Low/Med/High buttons
api.state.openrouter.catalogById["meta-llama/llama-4-scout:free"] = {
  id: "meta-llama/llama-4-scout:free",
  name: "Meta: Llama 4 Scout",
  is_free: true,
  supports_reasoning: false,
};
api.els.modelSelect.value = "openrouter:meta-llama/llama-4-scout:free";
api.syncModelPickerUI({ forceMenu: true });
const menuNoReason = api.els.modelPickerMenu.innerHTML;
assert.ok(menuNoReason.includes('data-or-effort="high" data-or-effort-ctx="chat" disabled'), "High effort must be disabled for non-reasoning model");
assert.ok(menuNoReason.includes("Модель без блока рассуждений"), "Missing tooltip for disabled reasoning effort");

console.log("NODE_V179_UI_OK");
"""
        res = subprocess.run(
            ["node", "-e", node_script],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(res.returncode, 0, res.stderr or res.stdout)
        self.assertIn("NODE_V179_UI_OK", res.stdout)


if __name__ == "__main__":
    unittest.main()
