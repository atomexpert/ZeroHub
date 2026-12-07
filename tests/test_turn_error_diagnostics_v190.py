"""
Isolated automated regression tests for ZeroHub v=190:
Clear Russian OpenRouter error diagnostics with wallet balance & model tariff,
preservation of transparent auto-fallbacks (tools / reasoning / images),
accurate `_is_auth_missing_error` detection, and strict per-engine error hint isolation.

Runs 100% inside `tempfile.TemporaryDirectory()` — NEVER touches live `data/hub.db`.
"""

from __future__ import annotations

import asyncio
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
    openrouter_engine,
    openrouter_service,
    proxy_router,
)


def _run(coro):
    return asyncio.run(coro)


class TestTurnErrorDiagnosticsV190(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hub_v190_")
        self.tmp_root = Path(self._tmp.name)
        self.test_db = self.tmp_root / "hub_test_v190.db"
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
        self._orig_refresh_mono = dict(openrouter_service._LAST_LIVE_REFRESH_MONO)
        self._orig_recent_resp = dict(openrouter_service._RECENT_OR_RESPONSES)

        database.DB_PATH = self.test_db
        config.DB_PATH = self.test_db
        config.USERS_DIR = self.users_dir
        config.PROJECTS_ROOT = self.projects_root
        config.SHARED_PROJECTS_DIR = self.shared_dir
        config.CLI_HOMES_DIR = self.cli_homes

        openrouter_service._LAST_LIVE_REFRESH_MONO.clear()
        openrouter_service._RECENT_OR_RESPONSES.clear()

        _run(database.init_db())
        self.admin_user = _run(database.get_user_by_id("admin"))
        assert self.admin_user is not None

    def tearDown(self) -> None:
        agy_engine.ACTIVE_RUNS.clear()
        openrouter_service._MODELS_CACHE["fetched_at"] = self._orig_cache["fetched_at"]
        openrouter_service._MODELS_CACHE["items"] = self._orig_cache["items"]
        openrouter_service._MODELS_CACHE["by_id"] = self._orig_cache["by_id"]
        openrouter_service._LAST_LIVE_REFRESH_MONO.clear()
        openrouter_service._LAST_LIVE_REFRESH_MONO.update(self._orig_refresh_mono)
        openrouter_service._RECENT_OR_RESPONSES.clear()
        openrouter_service._RECENT_OR_RESPONSES.update(self._orig_recent_resp)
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

    def test_01_e2e_claude_fable_402_reserve_diagnostics_and_isolation(self) -> None:
        """E2E repro of anthropic/claude-fable-5.2 HTTP 402 at $3.13 balance via `_run_turn_task_inner`."""
        self._seed_catalog(
            [
                {
                    "id": "anthropic/claude-fable-5.2",
                    "name": "Anthropic: Claude Fable 5.2",
                    "created": 1775000000,
                    "context_length": 200000,
                    "pricing": {"prompt": "0.000015", "completion": "0.000075"},
                    "top_provider": {
                        "context_length": 200000,
                        "max_completion_tokens": 64000,
                        "is_moderated": True,
                    },
                    "supported_parameters": ["reasoning", "tools", "tool_choice"],
                }
            ]
        )
        _run(
            database.upsert_user_openrouter_config(
                "admin",
                new_api_key="dummy-openrouter-test-key-v190-01",
                is_enabled=True,
                cached_status={
                    "credits_remaining": 3.13,
                    "limit_remaining": 85.52,
                    "total_credits": 20.0,
                    "total_credits_usage": 16.87,
                },
            )
        )
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="chat",
                title="Claude Fable 402 Repro",
                model="openrouter:anthropic/claude-fable-5.2",
            )
        )

        captured_payloads: list[dict[str, Any]] = []

        async def mock_sse_402(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            captured_payloads.append(dict(payload))
            yield (
                "http_error",
                (
                    402,
                    {
                        "error": {
                            "message": (
                                "This request's maximum cost exceeds your available credits. "
                                "Add credits, or lower max_tokens or prompt size."
                            )
                        }
                    },
                ),
            )

        sync_mock = AsyncMock(return_value={"ok": True})
        quotas_mock = AsyncMock(return_value=None)
        refresh_mock = MagicMock(return_value=True)

        async def run_e2e():
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_402),
                patch.object(openrouter_service, "schedule_openrouter_live_refresh", refresh_mock),
                patch.object(hub_main, "_perform_account_sync", sync_mock),
                patch.object(hub_main, "_refresh_and_broadcast_quotas", quotas_mock),
                patch.object(hub_main, "_maybe_generate_live_outline_title_task", AsyncMock(return_value=None)),
                patch.object(hub_main, "_dispatch_turn_webpush", AsyncMock(return_value=None)),
                patch.object(hub_main.openrouter_service, "sync_user_openrouter_cli_files", AsyncMock(return_value={})),
                patch.object(hub_main.sandbox_service, "sync_user_sandbox_cli_files", lambda *a, **kw: None),
                patch.object(hub_main.host_service_manager, "sync_user_host_cli_files", lambda *a, **kw: None),
                patch.object(hub_main.doc_generator, "sync_user_docs_cli_files", lambda *a, **kw: None),
            ):
                await hub_main._run_turn_task_inner(
                    chat_id=chat["id"],
                    prompt="Подготовь подробный архитектурный разбор",
                    attachments=[],
                    override_model="openrouter:anthropic/claude-fable-5.2",
                    override_access_mode="read_only",
                    trigger_user=self.admin_user,
                )
            return await database.get_messages(chat["id"])

        msgs = _run(run_e2e())
        self.assertEqual(len(captured_payloads), 1)
        self.assertNotIn("max_tokens", captured_payloads[0], "OpenRouter turn must not silently cap max_tokens")

        assistant_msgs = [m for m in msgs if m.get("role") == "assistant"]
        self.assertEqual(len(assistant_msgs), 1)
        err_msg = assistant_msgs[0]
        self.assertEqual(err_msg["status"], "error")
        content = str(err_msg["content"] or "")

        # Clear Russian diagnostic with balance, tariff, max response cap & targeted OpenRouter hint
        self.assertIn("Недостаточно средств на балансе OpenRouter", content)
        self.assertIn("anthropic/claude-fable-5.2", content)
        self.assertIn("резервирует стоимость максимально возможного ответа", content)
        self.assertIn("$3.13", content)
        self.assertIn("$15/1M", content)
        self.assertIn("$75/1M", content)
        self.assertIn("64k", content)
        self.assertIn("OpenRouter", content)
        self.assertIn("▶ Продолжить с места остановки", content)

        # Must NEVER leak Antigravity CLI hints or raw English 402 phrase
        self.assertNotIn("Аккаунт Antigravity", content)
        self.assertNotIn("Обновить сессию", content)
        self.assertNotIn("This request's maximum cost exceeds", content)

        # No Antigravity account sync / quota refresh; OpenRouter live refresh triggered
        sync_mock.assert_not_called()
        quotas_mock.assert_not_called()
        refresh_mock.assert_called_once_with("admin", force=True, max_age_sec=15.0)

    def test_02_format_openrouter_human_error_categories_and_mcp_chat(self) -> None:
        """All OpenRouter error categories (402 key limit, 401, 403, 404, 429, 400 context, 503) & MCP path."""
        f = openrouter_service.format_openrouter_human_error

        # 402 API key spending limit (explicit message + numeric detection)
        msg_key_lim = f(
            402,
            "Key limit exceeded.",
            model_slug="openai/gpt-5",
            cached_status={"credits_remaining": 15.0, "limit_remaining": 0.0},
        )
        self.assertIn("исчерпан установленный лимит расходов API-ключа OpenRouter", msg_key_lim)
        self.assertIn("$0.00", msg_key_lim)
        self.assertIn("$15.00", msg_key_lim)

        msg_key_lim_num = f(
            402,
            "Insufficient credits",
            model_slug="openai/gpt-5",
            cached_status={"credits_remaining": 12.5, "limit_remaining": 0.0005},
        )
        self.assertIn("исчерпан установленный лимит расходов API-ключа OpenRouter", msg_key_lim_num)

        # 402 fallback extracting `up to N tokens` & `can only afford M` when catalog_info is None
        msg_402_parsed = f(
            402,
            "This request requires more credits, or fewer max_tokens. You requested up to 128000 tokens, but can only afford 4123.",
            model_slug="anthropic/claude-opus-4.6",
            cached_status={"limit_remaining": 1.25},
            catalog_info=None,
        )
        self.assertIn("Недостаточно средств на балансе OpenRouter", msg_402_parsed)
        self.assertIn("остаток лимита ключа: $1.25", msg_402_parsed)
        self.assertIn("128k", msg_402_parsed)
        self.assertIn("4123", msg_402_parsed)

        # 401 rejected API key
        msg_401 = f(401, "No auth credentials found", model_slug="deepseek/deepseek-r1")
        self.assertIn("Ключ OpenRouter отклонён шлюзом (HTTP 401)", msg_401)
        self.assertIn("deepseek/deepseek-r1", msg_401)

        # 403 data policy
        msg_403_dp = f(403, "No endpoints found matching your data policy (Free model publication)", model_slug="meta-llama/llama-4:free")
        self.assertIn("настройками приватности данных", msg_403_dp)
        self.assertIn("HTTP 403", msg_403_dp)

        # 403 moderation
        msg_403_mod = f(403, "Your input was flagged by moderation", model_slug="openai/gpt-5")
        self.assertIn("контент-фильтром (модерацией)", msg_403_mod)

        # 403 generic provider restriction
        msg_403_gen = f(403, "Region blocked", model_slug="openai/gpt-5")
        self.assertIn("ограничен провайдером OpenRouter (HTTP 403: Region blocked)", msg_403_gen)

        # 404 with max_price_limit vs without
        msg_404_price = f(404, "No allowed providers are available", model_slug="anthropic/claude-sonnet-4", max_price_limit=2.5)
        self.assertIn("потолка цены ($2.5/1M)", msg_404_price)
        self.assertIn("HTTP 404", msg_404_price)

        msg_404_plain = f(404, "No endpoints found for model", model_slug="vendor/missing-model", max_price_limit=0.0)
        self.assertIn("сейчас недоступна в OpenRouter", msg_404_plain)
        self.assertNotIn("потолка цены", msg_404_plain)

        # 429 rate limit
        msg_429 = f(429, "Rate limit exceeded for free-models-per-min", model_slug="qwen/qwen3:free")
        self.assertIn("Превышен лимит частоты запросов (Rate Limit, HTTP 429)", msg_429)

        # 400 context length overflow
        msg_400_ctx = f(400, "This model's maximum context length is 128000 tokens (context_length_exceeded)", model_slug="openai/gpt-5")
        self.assertIn("превысил максимальное окно контекста", msg_400_ctx)
        self.assertIn("HTTP 400", msg_400_ctx)

        # 503 upstream provider overload
        msg_503 = f(503, "Provider returned error: upstream overloaded", model_slug="google/gemini-3-pro")
        self.assertIn("временно перегружен или вернул сбой (HTTP 503", msg_503)

        # MCP `execute_openrouter_chat` returns formatted Russian error + triggers live refresh
        self._seed_catalog(
            [
                {
                    "id": "anthropic/claude-fable-5.2",
                    "name": "Anthropic: Claude Fable 5.2",
                    "created": 1775000000,
                    "context_length": 200000,
                    "pricing": {"prompt": "0.000015", "completion": "0.000075"},
                    "top_provider": {"context_length": 200000, "max_completion_tokens": 64000},
                    "supported_parameters": ["tools"],
                }
            ]
        )
        _run(
            database.upsert_user_openrouter_config(
                "admin",
                new_api_key="dummy-openrouter-test-key-v190-02",
                is_enabled=True,
                cached_status={"credits_remaining": 3.13, "limit_remaining": 50.0},
            )
        )
        bundle = _run(database.get_user_openrouter_secret_bundle("admin"))
        assert bundle is not None

        refresh_mcp_mock = MagicMock(return_value=True)
        with (
            patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
            patch.object(
                openrouter_service,
                "_openrouter_http_sync",
                return_value=(402, {"error": {"message": "This request's maximum cost exceeds your available credits."}}),
            ),
            patch.object(openrouter_service, "schedule_openrouter_live_refresh", refresh_mcp_mock),
        ):
            res = _run(
                openrouter_service.execute_openrouter_chat(
                    bundle,
                    model="anthropic/claude-fable-5.2",
                    prompt="Проверь гипотезу",
                    explicit_user_choice=True,
                )
            )
        self.assertFalse(res["ok"])
        self.assertIn("Недостаточно средств на балансе OpenRouter", res["error"])
        self.assertIn("$3.13", res["error"])
        self.assertIn("$15/1M", res["error"])
        self.assertIn("$75/1M", res["error"])
        self.assertIn("64k", res["error"])
        refresh_mcp_mock.assert_called_once()

    def test_03_cold_catalog_lookup_on_402_and_stream_error_formatting(self) -> None:
        """When in-memory catalog cache is cold, HTTP 402 loads catalog tariff via `lookup_catalog_model`; `stream_error` formats cleanly."""
        openrouter_service._MODELS_CACHE["items"] = []
        openrouter_service._MODELS_CACHE["by_id"] = {}
        openrouter_service._MODELS_CACHE["fetched_at"] = 0.0

        _run(
            database.upsert_user_openrouter_config(
                "admin",
                new_api_key="dummy-openrouter-test-key-v190-03",
                is_enabled=True,
                cached_status={"credits_remaining": 2.40},
            )
        )
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="chat",
                title="Cold Catalog 402",
                model="openrouter:anthropic/claude-fable-5.2",
            )
        )
        cold_entry = {
            "id": "anthropic/claude-fable-5.2",
            "prompt_price_per_m": 15.0,
            "completion_price_per_m": 75.0,
            "max_completion_tokens": 64000,
            "is_dynamic_pricing": False,
            "supports_tools": True,
        }

        async def mock_sse_402(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            yield ("http_error", (402, {"error": {"message": "Insufficient credits"}}))

        async def mock_sse_stream_err(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            yield ("stream_error", {"error": {"code": 503, "message": "Provider returned error: overloaded"}})

        lookup_mock = AsyncMock(return_value=cold_entry)

        async def collect(mock_fn):
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_fn),
                patch.object(openrouter_service, "lookup_catalog_model", lookup_mock),
                patch.object(openrouter_service, "schedule_openrouter_live_refresh", MagicMock(return_value=True)),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="chat",
                    project_name="",
                    model="openrouter:anthropic/claude-fable-5.2",
                    access_mode="read_only",
                    prompt="Тест",
                    user=self.admin_user,
                ):
                    evs.append(ev)
            return evs

        evs_402 = _run(collect(mock_sse_402))
        lookup_mock.assert_awaited_once_with("anthropic/claude-fable-5.2")
        err_402 = next(e for e in evs_402 if e["type"] == "error")["error"]
        self.assertIn("$2.40", err_402)
        self.assertIn("$15/1M", err_402)
        self.assertIn("$75/1M", err_402)
        self.assertIn("64k", err_402)

        evs_stream = _run(collect(mock_sse_stream_err))
        err_stream = next(e for e in evs_stream if e["type"] == "error")["error"]
        self.assertIn("временно перегружен или вернул сбой (HTTP 503", err_stream)

    def test_04_transparent_auto_fallbacks_preserved(self) -> None:
        """Auto-fallbacks for unsupported tools / reasoning / images still analyze raw OpenRouter errors and recover transparently."""
        self._seed_catalog(
            [
                {
                    "id": "vendor/strict-model",
                    "name": "Vendor: Strict Model",
                    "created": 1775000000,
                    "context_length": 128000,
                    "pricing": {"prompt": "0.000001", "completion": "0.000002"},
                    "top_provider": {"context_length": 128000, "max_completion_tokens": 16384},
                    "supported_parameters": ["tools", "reasoning"],
                }
            ]
        )
        _run(
            database.upsert_user_openrouter_config(
                "admin",
                new_api_key="dummy-openrouter-test-key-v190-04",
                is_enabled=True,
            )
        )
        chat = _run(
            database.create_chat(
                owner_id="admin",
                kind="chat",
                title="Fallback Preservation",
                model="openrouter:vendor/strict-model@high",
            )
        )

        # Tools -> reasoning -> image_url unsupported on round 0 -> retries transparently and succeeds
        tiny_png = self.tmp_root / "tiny.png"
        tiny_png.write_bytes(
            b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
            b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
            b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
        )
        seen_payloads: list[dict[str, Any]] = []
        attempt = 0

        async def mock_sse_tools_fallback(*, api_key, payload, proxy_url, run_state, timeout=180.0):
            nonlocal attempt
            attempt += 1
            seen_payloads.append(dict(payload))
            if attempt == 1:
                yield ("http_error", (404, {"error": {"message": "No endpoints found that support tool use"}}))
                return
            if attempt == 2:
                yield ("http_error", (400, {"error": {"message": "reasoning effort parameter is not supported"}}))
                return
            if attempt == 3:
                yield ("http_error", (400, {"error": {"message": "image_url input is not supported by this model"}}))
                return
            yield ("chunk", {"choices": [{"delta": {"content": "Готово после авто-фолбэка."}, "finish_reason": "stop"}]})
            yield ("eof", None)

        async def run_fallbacks():
            evs = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_tools_fallback),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="chat",
                    project_name="",
                    model="openrouter:vendor/strict-model@high",
                    access_mode="read_only",
                    prompt="Ответь коротко",
                    attachments=[{"name": "tiny.png", "path": str(tiny_png), "mime": "image/png"}],
                    user=self.admin_user,
                ):
                    evs.append(ev)
            return evs

        evs = _run(run_fallbacks())
        self.assertEqual(len(seen_payloads), 4)
        self.assertIn("tools", seen_payloads[0])
        self.assertIn("reasoning", seen_payloads[0])
        self.assertIsInstance(seen_payloads[0]["messages"][-1]["content"], list)
        self.assertNotIn("tools", seen_payloads[1])
        self.assertIn("reasoning", seen_payloads[1])
        self.assertNotIn("tools", seen_payloads[2])
        self.assertNotIn("reasoning", seen_payloads[2])
        self.assertIsInstance(seen_payloads[2]["messages"][-1]["content"], list)
        self.assertIsInstance(seen_payloads[3]["messages"][-1]["content"], str)

        done_ev = next((e for e in evs if e["type"] == "done"), None)
        self.assertIsNotNone(done_ev)
        self.assertEqual(done_ev["content"], "Готово после авто-фолбэка.")

    def test_05_is_auth_missing_error_precision_and_engine_hint_isolation(self) -> None:
        """`_is_auth_missing_error` rejects token/billing phrases; `build_turn_error_extra_hint` strictly isolates all 4 engines."""
        # False positives that MUST return False
        for benign in (
            "This request's maximum cost exceeds your available credits. Add credits, or lower max_tokens or prompt size.",
            "prompt_tokens exceeded maximum limit",
            "completion_tokens cap reached",
            "token limit exceeded for this request",
            "context tokens overflow",
            "Unknown author in metadata",
            "Upstream status 4012 temporary hiccup",
            "",
        ):
            with self.subTest(benign=benign):
                self.assertFalse(hub_main._is_auth_missing_error(benign))

        # True auth-missing errors that MUST return True
        for genuine in (
            "Error: not logged in. Run agy login.",
            "Please log in to continue",
            "Login required to access API",
            "Session logged out",
            "Please sign in again",
            "signin required",
            "UNAUTHENTICATED: invalid session",
            "401 Unauthorized",
            "Request failed with HTTP 401",
            "status 401 from backend",
            "Invalid credential provided",
            "Missing credential file",
            "OAuth credentials expired",
            "expired token",
            "invalid token",
            "token expired",
            "missing auth token",
            "oauth token revoked",
            "access token invalid",
            "refresh token expired",
            "Authentication failed",
            "Please re-authenticate your account",
        ):
            with self.subTest(genuine=genuine):
                self.assertTrue(hub_main._is_auth_missing_error(genuine))

        # --- Engine isolation: OpenRouter ---
        or_cases = [
            (
                "Недостаточно средств на балансе OpenRouter для запуска «anthropic/claude-fable-5.2».",
                ("карточке «OpenRouter»", "▶ Продолжить с места остановки"),
            ),
            (
                "Для модели «openai/gpt-5» исчерпан установленный лимит расходов API-ключа OpenRouter.",
                ("openrouter.ai/settings/keys", "карточке «OpenRouter»"),
            ),
            (
                "Ключ OpenRouter отклонён шлюзом (HTTP 401) при обращении к «deepseek/deepseek-r1».",
                ("карточку «OpenRouter»", "sk-or-v1-..."),
            ),
            (
                "Запрос к «meta/llama» заблокирован настройками приватности данных вашего аккаунта OpenRouter (HTTP 403).",
                ("openrouter.ai/settings/privacy",),
            ),
            (
                "Для модели «anthropic/claude-sonnet-4» в OpenRouter не найдено доступных провайдеров в рамках вашего потолка цены ($2/1M) (HTTP 404).",
                ("Макс. цена $/1M",),
            ),
            (
                "Превышен лимит частоты запросов (Rate Limit, HTTP 429) у провайдера модели «qwen/qwen3» в OpenRouter.",
                ("30–60 секунд", "▶ Продолжить с места остановки"),
            ),
            (
                "Провайдер модели «x-ai/grok-4» на стороне OpenRouter временно перегружен или вернул сбой (HTTP 503).",
                ("30–60 секунд", "▶ Продолжить с места остановки"),
            ),
            (
                "Объём запроса превысил максимальное окно контекста модели «openai/gpt-5» у провайдера OpenRouter (HTTP 400).",
                ("Сжать контекст",),
            ),
        ]
        for err_txt, expected_parts in or_cases:
            with self.subTest(engine="openrouter", err_txt=err_txt[:48]):
                hint = hub_main.build_turn_error_extra_hint(err_txt, is_admin=True, engine="openrouter")
                for part in expected_parts:
                    self.assertIn(part, hint)
                self.assertNotIn("Аккаунт Antigravity", hint)
                self.assertNotIn("Обновить сессию", hint)
                self.assertNotIn("Google Gemini", hint)

        # Even raw agy/Google strings under engine="openrouter" must never emit Antigravity/Google hints
        for cross_err in (
            "UNAUTHENTICATED: not logged in",
            "User location is not supported for the API use",
            "MODEL_CAPACITY_EXHAUSTED",
        ):
            hint = hub_main.build_turn_error_extra_hint(cross_err, is_admin=True, engine="openrouter")
            self.assertNotIn("Аккаунт Antigravity", hint)
            self.assertNotIn("Обновить сессию", hint)
            self.assertNotIn("Google Gemini", hint)

        # --- Engine isolation: Claude & Codex ---
        cl_auth_hint = hub_main.build_turn_error_extra_hint("HTTP 401 Unauthorized", is_admin=True, engine="claude")
        self.assertIn("«Claude Code»", cl_auth_hint)
        self.assertNotIn("Аккаунт Antigravity", cl_auth_hint)
        self.assertNotIn("Обновить сессию", cl_auth_hint)

        cx_auth_hint = hub_main.build_turn_error_extra_hint("not logged in", is_admin=True, engine="codex")
        self.assertIn("«ChatGPT · Plus»", cx_auth_hint)
        self.assertNotIn("Аккаунт Antigravity", cx_auth_hint)
        self.assertNotIn("Обновить сессию", cx_auth_hint)

        # Already-hinted Claude/Codex errors must not get duplicate hints
        self.assertEqual(
            hub_main.build_turn_error_extra_hint(
                "HTTP 401 Unauthorized. Подсказка: переподключите аккаунт.",
                is_admin=True,
                engine="claude",
            ),
            "",
        )
        self.assertEqual(
            hub_main.build_turn_error_extra_hint(
                "not logged in. Откройте карточку вручную.",
                is_admin=True,
                engine="codex",
            ),
            "",
        )

        # Transient stream hint works for Claude/Codex without leaking Google hints
        for eng in ("claude", "codex"):
            stream_hint = hub_main.build_turn_error_extra_hint(
                "stream idle timeout", is_admin=True, engine=eng
            )
            self.assertIn("сожмите его", stream_hint)
            self.assertNotIn("Аккаунт Antigravity", stream_hint)
            self.assertNotIn("Google", stream_hint)
            loc_hint = hub_main.build_turn_error_extra_hint(
                "User location is not supported for the API use", is_admin=True, engine=eng
            )
            self.assertEqual(loc_hint, "")

        # --- Engine isolation: AGY (default) ---
        agy_auth_admin = hub_main.build_turn_error_extra_hint("not logged in", is_admin=True, engine="agy")
        self.assertIn("Аккаунт Antigravity", agy_auth_admin)
        self.assertIn("Обновить сессию", agy_auth_admin)

        agy_auth_user = hub_main.build_turn_error_extra_hint("not logged in", is_admin=False, engine="agy")
        self.assertEqual(agy_auth_user, "")

        # AGY must NOT trigger auth hint on max_tokens message
        agy_max_tok = hub_main.build_turn_error_extra_hint(
            "Add credits, or lower max_tokens or prompt size.", is_admin=True, engine="agy"
        )
        self.assertEqual(agy_max_tok, "")

        agy_loc = hub_main.build_turn_error_extra_hint(
            "User location is not supported for the API use", is_admin=True, engine="agy"
        )
        self.assertIn("Google Gemini API", agy_loc)


if __name__ == "__main__":
    unittest.main()
