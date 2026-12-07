"""Comprehensive tests for Context Agents (`hub_agents`, v=186):
presets, HTML/Markdown/OpenAPI chunking, FTS5 search/read, two-level inheritance,
4-engine zero-overhead isolation, loopback MCP gateway, RBAC, SSRF, and secret masking.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

LIVE_HUB_DB = ROOT_DIR / "data" / "hub.db"


def _stat_snapshot(p: Path) -> tuple[bool, int, int]:
    if not p.exists():
        return (False, 0, 0)
    st = p.stat()
    return (True, st.st_mtime_ns, st.st_size)


class _MiniAsgiResponse:
    def __init__(self, status_code: int, headers: dict[str, str], body: bytes) -> None:
        self.status_code = status_code
        self.headers = headers
        self.content = body

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> Any:
        return json.loads(self.text)


class _MiniAsgiClient:
    def __init__(self, app: Any, *, client: tuple[str, int] = ("127.0.0.1", 53860)) -> None:
        self._app = app
        self._client = client

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        client: tuple[str, int] | None = None,
    ) -> _MiniAsgiResponse:
        parsed_url = urllib.parse.urlsplit(path)
        raw_path = parsed_url.path or "/"
        qs = parsed_url.query

        payload = b""
        req_headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8080")]
        if json_body is not None:
            payload = json.dumps(json_body).encode("utf-8")
            req_headers.append((b"content-type", b"application/json"))
            req_headers.append((b"content-length", str(len(payload)).encode("ascii")))
        if headers:
            for k, v in headers.items():
                req_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": urllib.parse.unquote(raw_path),
            "raw_path": raw_path.encode("ascii", errors="ignore"),
            "query_string": qs.encode("ascii", errors="ignore"),
            "headers": req_headers,
            "client": client or self._client,
            "server": ("127.0.0.1", 8080),
        }

        sent_body = False
        resp_status = 500
        resp_headers: dict[str, str] = {}
        resp_chunks: list[bytes] = []

        async def _receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await asyncio.sleep(3600)
            return {"type": "http.disconnect"}

        async def _send(message: dict[str, Any]) -> None:
            nonlocal resp_status, resp_headers
            mtype = message.get("type")
            if mtype == "http.response.start":
                resp_status = int(message.get("status", 200))
                resp_headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in (message.get("headers") or [])
                }
            elif mtype == "http.response.body":
                chunk = message.get("body") or b""
                if chunk:
                    resp_chunks.append(chunk)

        await self._app(scope, _receive, _send)
        return _MiniAsgiResponse(resp_status, resp_headers, b"".join(resp_chunks))


class ContextAgentsV186Tests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._live_db_before = _stat_snapshot(LIVE_HUB_DB)
        self._tmp = tempfile.TemporaryDirectory(prefix="zerohub_agents_v186_")
        self.tmp_dir = Path(self._tmp.name)

        from app import agents_service, auth, brain_reader, config, database, main
        from app.agy_engine import ACTIVE_RUNS

        self.agents_service = agents_service
        self.auth = auth
        self.brain_reader = brain_reader
        self.config = config
        self.database = database
        self.main = main
        self.ACTIVE_RUNS = ACTIVE_RUNS

        self._orig_db_path = database.DB_PATH
        self._orig_cfg_db_path = config.DB_PATH
        self._orig_projects_root = config.PROJECTS_ROOT
        self._orig_shared_dir = config.SHARED_PROJECTS_DIR
        self._orig_users_dir = config.USERS_DIR
        self._orig_cli_homes_dir = config.CLI_HOMES_DIR
        self._orig_db_projects_root = database.PROJECTS_ROOT
        self._orig_db_shared_dir = database.SHARED_PROJECTS_DIR
        self._orig_db_users_dir = database.USERS_DIR
        self._orig_br_projects_root = brain_reader.PROJECTS_ROOT
        self._orig_br_shared_dir = brain_reader.SHARED_PROJECTS_DIR

        self.test_db = self.tmp_dir / "hub_test_v186.db"
        self.projects_root = self.tmp_dir / "projects"
        self.shared_dir = self.tmp_dir / "shared_projects"
        self.users_dir = self.tmp_dir / "users"
        self.cli_homes_dir = self.tmp_dir / "cli_homes"
        for d in (self.projects_root, self.shared_dir, self.users_dir, self.cli_homes_dir):
            d.mkdir(parents=True, exist_ok=True)
        (self.projects_root / "TradingBot").mkdir(parents=True, exist_ok=True)

        await database.close_db_pool()
        database.DB_PATH = self.test_db
        config.DB_PATH = self.test_db
        config.PROJECTS_ROOT = self.projects_root
        config.SHARED_PROJECTS_DIR = self.shared_dir
        config.USERS_DIR = self.users_dir
        config.CLI_HOMES_DIR = self.cli_homes_dir
        database.PROJECTS_ROOT = self.projects_root
        database.SHARED_PROJECTS_DIR = self.shared_dir
        database.USERS_DIR = self.users_dir
        brain_reader.PROJECTS_ROOT = self.projects_root
        brain_reader.SHARED_PROJECTS_DIR = self.shared_dir

        await database.init_db()

        self.admin_user = await database.get_user_by_id("admin")
        assert self.admin_user is not None and self.admin_user["role"] == "admin"
        self.regular_user = await database.create_user(
            username="trader_v186",
            password="UserPass!186",
            display_name="Trader 186",
            role="user",
        )
        self.admin_token = auth.create_user_session_token(
            self.admin_user["id"], int(self.admin_user.get("session_version") or 1)
        )
        self.user_token = auth.create_user_session_token(
            self.regular_user["id"], int(self.regular_user.get("session_version") or 1)
        )
        self.admin_headers = {"Authorization": f"Bearer {self.admin_token}"}
        self.user_headers = {"Authorization": f"Bearer {self.user_token}"}
        self.client = _MiniAsgiClient(main.app)

    async def asyncTearDown(self) -> None:
        self.ACTIVE_RUNS.clear()
        await self.database.close_db_pool()
        self.database.close_db_pool_sync()
        self.database.DB_PATH = self._orig_db_path
        self.config.DB_PATH = self._orig_cfg_db_path
        self.config.PROJECTS_ROOT = self._orig_projects_root
        self.config.SHARED_PROJECTS_DIR = self._orig_shared_dir
        self.config.USERS_DIR = self._orig_users_dir
        self.config.CLI_HOMES_DIR = self._orig_cli_homes_dir
        self.database.PROJECTS_ROOT = self._orig_db_projects_root
        self.database.SHARED_PROJECTS_DIR = self._orig_db_shared_dir
        self.database.USERS_DIR = self._orig_db_users_dir
        self.brain_reader.PROJECTS_ROOT = self._orig_br_projects_root
        self.brain_reader.SHARED_PROJECTS_DIR = self._orig_br_shared_dir
        self._tmp.cleanup()
        self.assertEqual(
            _stat_snapshot(LIVE_HUB_DB),
            self._live_db_before,
            "Live data/hub.db must never be touched by tests",
        )

    async def test_01_presets_html_tables_markdown_openapi_and_fts5_search_read(self) -> None:
        # 1. All 6 presets create cleanly via API and immediately index their built-in reference
        r_list = await self.client.request("GET", "/api/agents", headers=self.admin_headers)
        self.assertEqual(r_list.status_code, 200)
        preset_ids = {p["preset_id"] for p in r_list.json()["presets"]}
        expected_presets = {
            "telegram_bot_api",
            "aiogram_v3",
            "bitget_api_v2",
            "bybit_api_v5",
            "binance_api",
            "context7_mcp",
        }
        self.assertEqual(preset_ids, expected_presets)

        created_by_preset: dict[str, dict[str, Any]] = {}
        for pid in sorted(expected_presets):
            resp = await self.client.request(
                "POST",
                "/api/agents",
                json_body={"preset_id": pid},
                headers=self.admin_headers,
            )
            self.assertEqual(resp.status_code, 200, resp.text)
            ag = resp.json()["agent"]
            self.assertGreater(ag["docs_chunks_count"], 0, pid)
            created_by_preset[pid] = ag

        # Context7 preset has preconfigured HTTP MCP
        self.assertEqual(created_by_preset["context7_mcp"]["mcp_mode"], "http")
        self.assertTrue(created_by_preset["context7_mcp"]["has_external_mcp"])
        self.assertIn("mcp.context7.com", created_by_preset["context7_mcp"]["mcp_summary"]["url_display"])

        # Search built-in Bitget v2 and Bybit v5 references via /api/agents/{id}/search
        r_bitget = await self.client.request(
            "POST",
            f"/api/agents/{created_by_preset['bitget_api_v2']['id']}/search",
            json_body={"query": "ACCESS-SIGN USDT-FUTURES", "limit": 5},
            headers=self.admin_headers,
        )
        self.assertEqual(r_bitget.status_code, 200)
        hits_bg = r_bitget.json()["results"]
        self.assertGreater(len(hits_bg), 0)
        self.assertTrue(any("ACCESS-SIGN" in h["snippet"] or "USDT-FUTURES" in h["snippet"] for h in hits_bg))

        # 2. HTML parser (Telegram Bot API format with anchor + parameter <table>)
        sample_tg_html = """<!doctype html><html><body>
        <h4><a class="anchor" name="sendmessage" href="#sendmessage"></a>sendMessage</h4>
        <p>Use this method to send text messages. On success, the sent Message is returned.</p>
        <table>
          <thead><tr><th>Parameter</th><th>Type</th><th>Required</th><th>Description</th></tr></thead>
          <tbody>
            <tr><td><code>chat_id</code></td><td>Integer or String</td><td>Yes</td><td>Unique identifier for the target chat</td></tr>
            <tr><td><code>text</code></td><td>String</td><td>Yes</td><td>Text of the message to be sent, 1-4096 characters</td></tr>
            <tr><td><code>link_preview_options</code></td><td>LinkPreviewOptions</td><td>Optional</td><td>Link preview generation options</td></tr>
          </tbody>
        </table>
        <h4><a class="anchor" name="sendpaidmedia" href="#sendpaidmedia"></a>sendPaidMedia</h4>
        <p>Use this method to send paid media in Stars (XTR).</p>
        <table>
          <tr><th>Parameter</th><th>Type</th><th>Required</th><th>Description</th></tr>
          <tr><td><code>star_count</code></td><td>Integer</td><td>Yes</td><td>The number of Telegram Stars that must be paid</td></tr>
        </table>
        </body></html>"""
        html_chunks = self.agents_service.parse_html_to_doc_chunks(
            sample_tg_html, source_label="core.telegram.org/bots/api"
        )
        self.assertEqual(len(html_chunks), 2)
        self.assertEqual(html_chunks[0]["section_key"], "sendmessage")
        self.assertIn("| Parameter | Type | Required | Description |", html_chunks[0]["content"])
        self.assertIn("| `link_preview_options` | LinkPreviewOptions | Optional |", html_chunks[0]["content"])
        self.assertEqual(html_chunks[1]["section_key"], "sendpaidmedia")
        self.assertIn("`star_count`", html_chunks[1]["content"])

        # 3. Markdown parser preserves fenced code blocks containing `#` comments
        sample_md = (
            "# Auth Guide\n\nIntro line.\n\n```python\n# not a heading inside code\nprint('ok')\n```\n\n"
            "## POST /v5/order/create\n\nCreates a Bybit unified order.\n"
        )
        md_chunks = self.agents_service.parse_markdown_to_doc_chunks(sample_md, source_label="manual")
        self.assertEqual(len(md_chunks), 2)
        self.assertIn("# not a heading inside code", md_chunks[0]["content"])
        self.assertEqual(md_chunks[1]["section_key"], "POST /v5/order/create")

        # 4. OpenAPI JSON parser generates method sections with parameter & requestBody tables
        sample_openapi = json.dumps(
            {
                "openapi": "3.0.3",
                "info": {"title": "Sample Exchange API", "version": "2.0"},
                "paths": {
                    "/api/v2/mix/order/place-order": {
                        "post": {
                            "summary": "Place Futures Order",
                            "parameters": [
                                {"name": "ACCESS-KEY", "in": "header", "required": True, "schema": {"type": "string"}, "description": "API Key"}
                            ],
                            "requestBody": {
                                "content": {
                                    "application/json": {
                                        "schema": {
                                            "type": "object",
                                            "required": ["symbol", "productType"],
                                            "properties": {
                                                "symbol": {"type": "string", "description": "Trading pair"},
                                                "productType": {"type": "string", "enum": ["USDT-FUTURES", "COIN-FUTURES"]},
                                            },
                                        }
                                    }
                                }
                            },
                            "responses": {"200": {"description": "Order created"}},
                        }
                    }
                },
            }
        )
        oa_chunks = self.agents_service.parse_openapi_or_json_to_doc_chunks(
            sample_openapi, source_label="openapi.json"
        )
        self.assertTrue(any(c["section_key"] == "POST /api/v2/mix/order/place-order" for c in oa_chunks))
        place_chunk = next(c for c in oa_chunks if c["section_key"] == "POST /api/v2/mix/order/place-order")
        self.assertIn("| `ACCESS-KEY` | header | yes |", place_chunk["content"])
        self.assertIn("| `productType` | yes |", place_chunk["content"])

        # 5. Remote sync + network failure preservation of existing remote chunks
        tg_id = created_by_preset["telegram_bot_api"]["id"]
        with patch.object(
            self.agents_service.proxy_router, "ensure_proxy_for_context", AsyncMock(return_value=None)
        ), patch.object(
            self.agents_service,
            "_fetch_url_bytes_sync",
            return_value=(sample_tg_html.encode("utf-8"), "text/html; charset=utf-8", "https://core.telegram.org/bots/api"),
        ):
            r_sync_ok = await self.client.request(
                "POST", f"/api/agents/{tg_id}/sync", headers=self.admin_headers
            )
        self.assertEqual(r_sync_ok.status_code, 200)
        sync_ok_data = r_sync_ok.json()
        self.assertEqual(sync_ok_data["fetched_urls"], 1)
        self.assertFalse(sync_ok_data["preserved_existing_remote"])

        # Verify FTS5 search & read with prev/next navigation
        search_hits = await self.database.search_hub_agent_doc_chunks([tg_id], "link_preview_options", limit=5)
        self.assertGreater(len(search_hits), 0)
        first_chunk_id = search_hits[0]["chunk_id"]
        full_chunk = await self.database.get_hub_agent_doc_chunk([tg_id], chunk_id=first_chunk_id)
        self.assertIsNotNone(full_chunk)
        self.assertIn("| `link_preview_options` |", full_chunk["content"])
        self.assertIsNotNone(full_chunk["next_chunk_id"])

        # Now simulate total network outage (502) -> previously fetched remote chunks MUST be preserved!
        with patch.object(
            self.agents_service.proxy_router, "ensure_proxy_for_context", AsyncMock(return_value=None)
        ), patch.object(
            self.agents_service,
            "_fetch_url_bytes_sync",
            side_effect=RuntimeError("HTTP 502 Bad Gateway"),
        ):
            r_sync_fail = await self.client.request(
                "POST", f"/api/agents/{tg_id}/sync", headers=self.admin_headers
            )
        self.assertEqual(r_sync_fail.status_code, 200)
        fail_data = r_sync_fail.json()
        self.assertTrue(fail_data["preserved_existing_remote"])
        self.assertIn("502", fail_data["agent"]["last_sync_error"])
        preserved_hits = await self.database.search_hub_agent_doc_chunks([tg_id], "sendPaidMedia", limit=5)
        self.assertGreater(len(preserved_hits), 0, "Remote chunks must not be wiped on network error")

    async def test_02_two_level_project_and_chat_inheritance(self) -> None:
        r1 = await self.client.request(
            "POST", "/api/agents", json_body={"preset_id": "bitget_api_v2"}, headers=self.admin_headers
        )
        r2 = await self.client.request(
            "POST", "/api/agents", json_body={"preset_id": "bybit_api_v5"}, headers=self.admin_headers
        )
        ag_bitget = r1.json()["agent"]["id"]
        ag_bybit = r2.json()["agent"]["id"]

        # Set project defaults on TradingBot
        r_proj = await self.client.request(
            "PUT",
            "/api/projects/TradingBot/agents",
            json_body={"default_agent_ids": [ag_bitget, ag_bybit]},
            headers=self.admin_headers,
        )
        self.assertEqual(r_proj.status_code, 200, r_proj.text)
        self.assertEqual(r_proj.json()["default_agent_ids"], [ag_bitget, ag_bybit])

        # Create 2 project tabs and 1 plain chat
        tab1 = await self.database.create_chat(
            kind="project", project_name="TradingBot", title="Вкладка 1", owner_id=self.admin_user["id"]
        )
        tab2 = await self.database.create_chat(
            kind="project", project_name="TradingBot", title="Вкладка 2", owner_id=self.admin_user["id"]
        )
        plain_chat = await self.database.create_chat(
            kind="chat", title="Обычный чат", owner_id=self.admin_user["id"]
        )

        sk = self.database.build_project_memory_scope_key("TradingBot", self.admin_user["id"], is_shared=False)
        pm = await self.database.get_project_memory(sk, project_name="TradingBot", owner_id=self.admin_user["id"])

        # Both project tabs inherit [ag_bitget, ag_bybit] automatically; plain chat has 0 agents
        eff1, inh1 = await self.database.resolve_effective_chat_agents(tab1, owner_id=self.admin_user["id"], project_memory=pm)
        eff2, inh2 = await self.database.resolve_effective_chat_agents(tab2, owner_id=self.admin_user["id"], project_memory=pm)
        eff_plain, inh_plain = await self.database.resolve_effective_chat_agents(plain_chat, owner_id=self.admin_user["id"], project_memory=pm)
        self.assertTrue(inh1 and inh2)
        self.assertFalse(inh_plain)
        self.assertEqual([a["id"] for a in eff1], [ag_bitget, ag_bybit])
        self.assertEqual([a["id"] for a in eff2], [ag_bitget, ag_bybit])
        self.assertEqual(eff_plain, [])

        # Disable Bitget (`×`) in tab1 ONLY via PATCH /api/chats/{id}/agents -> tab2 stays unaffected!
        r_patch_tab1 = await self.client.request(
            "PATCH",
            f"/api/chats/{tab1['id']}/agents",
            json_body={"agent_ids": [ag_bybit], "inherit_project": False},
            headers=self.admin_headers,
        )
        self.assertEqual(r_patch_tab1.status_code, 200)
        self.assertFalse(r_patch_tab1.json()["inherited_from_project"])
        self.assertEqual([a["id"] for a in r_patch_tab1.json()["effective_agents"]], [ag_bybit])

        tab1_reloaded = await self.database.get_chat(tab1["id"])
        tab2_reloaded = await self.database.get_chat(tab2["id"])
        eff1_after, inh1_after = await self.database.resolve_effective_chat_agents(tab1_reloaded, owner_id=self.admin_user["id"], project_memory=pm)
        eff2_after, inh2_after = await self.database.resolve_effective_chat_agents(tab2_reloaded, owner_id=self.admin_user["id"], project_memory=pm)
        self.assertEqual([a["id"] for a in eff1_after], [ag_bybit])
        self.assertFalse(inh1_after)
        self.assertEqual([a["id"] for a in eff2_after], [ag_bitget, ag_bybit])
        self.assertTrue(inh2_after)

        # Reset tab1 back to project inheritance (`inherit_project=True`)
        r_reset = await self.client.request(
            "PATCH",
            f"/api/chats/{tab1['id']}/agents",
            json_body={"inherit_project": True},
            headers=self.admin_headers,
        )
        self.assertEqual(r_reset.status_code, 200)
        self.assertTrue(r_reset.json()["inherited_from_project"])
        self.assertEqual([a["id"] for a in r_reset.json()["effective_agents"]], [ag_bitget, ag_bybit])
        tab1_reset = await self.database.get_chat(tab1["id"])
        self.assertIsNone(tab1_reset["active_agent_ids"])

        # Deleting ag_bitget cleans chunks + project defaults automatically
        r_del = await self.client.request(
            "DELETE", f"/api/agents/{ag_bitget}", headers=self.admin_headers
        )
        self.assertEqual(r_del.status_code, 200)
        pm_after = await self.database.get_project_memory(sk, project_name="TradingBot", owner_id=self.admin_user["id"])
        self.assertEqual(pm_after["default_agent_ids"], [ag_bybit])
        self.assertEqual(await self.database.search_hub_agent_doc_chunks([ag_bitget], "ACCESS-SIGN"), [])

    async def test_03_four_engines_zero_overhead_and_mcp_strict_isolation(self) -> None:
        from app import agy_engine, claude_engine, codex_engine, openrouter_engine

        # 1. Zero overhead when active_agents is empty (`[]`)
        self.assertEqual(self.agents_service.build_active_agents_prompt_block([]), "")
        self.assertEqual(self.agents_service.build_active_agents_prompt_block(None), "")

        # agy engine
        agy_off = agy_engine._build_permission_args("chat", "read_only", allow_hub_docs=True, allow_hub_agents=False)
        agy_on = agy_engine._build_permission_args("chat", "read_only", allow_hub_docs=True, allow_hub_agents=True)
        perms_off = json.loads(agy_off[agy_off.index("--settings") + 1])["permissions"]
        perms_on = json.loads(agy_on[agy_on.index("--settings") + 1])["permissions"]
        self.assertIn("mcp(hub_agents/*)", perms_off["deny"])
        self.assertIn("agent_docs_search", perms_off["deny"])
        self.assertNotIn("agent_docs_search", perms_off["allow"])
        self.assertIn("agent_docs_search", perms_on["allow"])
        self.assertIn("mcp(hub_agents/*)", perms_on["allow"])
        self.assertNotIn("mcp(hub_agents/*)", perms_on["deny"])

        # claude engine
        cl_off = claude_engine.resolve_claude_security_matrix(kind="chat", access_mode="read_only", is_admin=True, allow_hub_agents=False)
        cl_on = claude_engine.resolve_claude_security_matrix(kind="chat", access_mode="read_only", is_admin=True, allow_hub_agents=True)
        self.assertFalse(cl_off["allow_hub_agents"])
        self.assertNotIn("mcp__hub_agents__*", cl_off["allowed_tools"])
        self.assertTrue(cl_on["allow_hub_agents"])
        self.assertIn("mcp__hub_agents__*", cl_on["allowed_tools"])
        cl_cfg_off = claude_engine.write_claude_mcp_config(self.tmp_dir / "cl_off", docs_url="http://127.0.0.1:8080/mcp/docs/x")
        self.assertNotIn("hub_agents", json.loads(cl_cfg_off.read_text(encoding="utf-8"))["mcpServers"])
        cl_cfg_on = claude_engine.write_claude_mcp_config(self.tmp_dir / "cl_on", agents_url="http://127.0.0.1:8080/mcp/agents/y")
        self.assertIn("hub_agents", json.loads(cl_cfg_on.read_text(encoding="utf-8"))["mcpServers"])

        # codex engine
        cx_off = codex_engine.resolve_codex_security_matrix(kind="chat", access_mode="read_only", is_admin=True, allow_hub_agents=False)
        cx_on = codex_engine.resolve_codex_security_matrix(kind="chat", access_mode="read_only", is_admin=True, allow_hub_agents=True)
        self.assertFalse(cx_off["allow_hub_agents"])
        self.assertTrue(cx_on["allow_hub_agents"])
        self.assertEqual(
            await codex_engine._build_agents_mcp_url(self.admin_user, user_id=self.admin_user["id"], allow_hub_agents=False, chat_id="c1"),
            "",
        )
        self.assertIn(
            "/mcp/agents/",
            await codex_engine._build_agents_mcp_url(self.admin_user, user_id=self.admin_user["id"], allow_hub_agents=True, chat_id="c1"),
        )
        toml_off = codex_engine.render_codex_config_toml(sandbox_mode="read-only", agents_mcp_url="")
        toml_on = codex_engine.render_codex_config_toml(sandbox_mode="read-only", agents_mcp_url="http://127.0.0.1:8080/mcp/agents/tok")
        self.assertNotIn("[mcp_servers.hub_agents]", toml_off)
        self.assertIn("[mcp_servers.hub_agents]", toml_on)

        # openrouter engine
        _, or_names_off = openrouter_engine.build_agent_tools_for_turn(
            kind="chat", access_mode="read_only", execution_contour="files_only", user=self.admin_user, has_project_dir=False, active_agents=[]
        )
        self.assertEqual(or_names_off, {"export_document"})
        or_sys_off = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="chat", access_mode="read_only", execution_contour="files_only", active_agents=[]
        )
        self.assertNotIn("<ACTIVE_CONTEXT_AGENTS>", or_sys_off)

        # Create 2 agents: Bitget (no external MCP) and Context7 (http MCP)
        r_bg = await self.client.request("POST", "/api/agents", json_body={"preset_id": "bitget_api_v2"}, headers=self.admin_headers)
        r_c7 = await self.client.request("POST", "/api/agents", json_body={"preset_id": "context7_mcp"}, headers=self.admin_headers)
        ag_bg = r_bg.json()["agent"]
        ag_c7 = r_c7.json()["agent"]

        _, or_names_bg = openrouter_engine.build_agent_tools_for_turn(
            kind="chat", access_mode="read_only", execution_contour="files_only", user=self.admin_user, has_project_dir=False, active_agents=[ag_bg]
        )
        self.assertIn("agent_docs_search", or_names_bg)
        self.assertIn("agent_docs_read", or_names_bg)
        self.assertIn("agent_docs_list_sections", or_names_bg)
        self.assertNotIn("agent_mcp_call", or_names_bg)

        _, or_names_c7 = openrouter_engine.build_agent_tools_for_turn(
            kind="chat", access_mode="read_only", execution_contour="files_only", user=self.admin_user, has_project_dir=False, active_agents=[ag_c7]
        )
        self.assertIn("agent_mcp_call", or_names_c7)
        or_sys_on = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="chat", access_mode="read_only", execution_contour="files_only", active_agents=[ag_bg]
        )
        self.assertIn("<ACTIVE_CONTEXT_AGENTS>", or_sys_on)
        self.assertIn("Bitget API v2", or_sys_on)

        # 2. Loopback `/mcp/agents/{token}` strict isolation to active agents of this chat
        chat_row = await self.database.create_chat(kind="chat", title="MCP Test", owner_id=self.admin_user["id"])
        run_state = agy_engine.ActiveRun(
            chat_id=chat_row["id"],
            user_id=self.admin_user["id"],
            kind="chat",
            engine="codex",
            active_agent_ids=[ag_bg["id"]],  # ONLY Bitget active; Context7 is NOT active!
        )
        self.ACTIVE_RUNS[chat_row["id"]] = run_state

        mcp_tok = self.agents_service.build_agents_mcp_token(
            self.admin_user["id"], int(self.admin_user.get("session_version") or 1), chat_row["id"]
        )

        # Non-loopback client MUST be rejected with 403
        r_nonloop = await self.client.request(
            "POST",
            f"/mcp/agents/{mcp_tok}",
            json_body={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            client=("192.168.1.55", 50000),
        )
        self.assertEqual(r_nonloop.status_code, 403)

        # Active agent search succeeds
        r_search = await self.client.request(
            "POST",
            f"/mcp/agents/{mcp_tok}",
            json_body={
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "agent_docs_search", "arguments": {"query": "ACCESS-SIGN"}},
            },
        )
        self.assertEqual(r_search.status_code, 200)
        res_search = r_search.json()["result"]
        self.assertFalse(res_search["isError"])
        self.assertIn("Bitget", res_search["content"][0]["text"])

        # Attempting to search/read INACTIVE agent (`ag_c7`) MUST fail with isError=True!
        r_blocked = await self.client.request(
            "POST",
            f"/mcp/agents/{mcp_tok}",
            json_body={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "agent_docs_search", "arguments": {"query": "Context7", "agent_id": ag_c7["id"]}},
            },
        )
        self.assertEqual(r_blocked.status_code, 200)
        self.assertTrue(r_blocked.json()["result"]["isError"])

        # Reading a chunk belonging to inactive agent (`ag_c7`) by raw chunk_id MUST also fail!
        c7_hits = await self.database.search_hub_agent_doc_chunks([ag_c7["id"]], "Context7", limit=1)
        self.assertGreater(len(c7_hits), 0)
        r_read_other = await self.client.request(
            "POST",
            f"/mcp/agents/{mcp_tok}",
            json_body={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {"name": "agent_docs_read", "arguments": {"chunk_id": c7_hits[0]["chunk_id"]}},
            },
        )
        self.assertEqual(r_read_other.status_code, 200)
        self.assertTrue(r_read_other.json()["result"]["isError"])

    async def test_04_rbac_stdio_ssrf_and_secret_masking(self) -> None:
        # 1. Non-admin forbidden from `mcp_mode="stdio"`
        r_stdio_user = await self.client.request(
            "POST",
            "/api/agents",
            json_body={
                "name": "Evil Stdio",
                "mcp_mode": "stdio",
                "mcp_config": {"command": "python", "args": ["-c", "print(1)"]},
            },
            headers=self.user_headers,
        )
        self.assertEqual(r_stdio_user.status_code, 403)

        # Admin IS allowed `mcp_mode="stdio"` and env secrets are never exposed
        r_stdio_adm = await self.client.request(
            "POST",
            "/api/agents",
            json_body={
                "name": "Admin Stdio Tool",
                "mcp_mode": "stdio",
                "mcp_config": {
                    "command": "python",
                    "args": ["-m", "my_mcp"],
                    "env": {"SECRET_API_KEY": "ultra_secret_env_999"},
                },
            },
            headers=self.admin_headers,
        )
        self.assertEqual(r_stdio_adm.status_code, 200, r_stdio_adm.text)
        self.assertNotIn("ultra_secret_env_999", r_stdio_adm.text)
        self.assertEqual(r_stdio_adm.json()["agent"]["mcp_summary"]["env_keys"], ["SECRET_API_KEY"])

        # 2. SSRF protection for regular user on `doc_urls` and `http` MCP URL
        for bad_url in (
            "http://127.0.0.1:8080/api/system/info",
            "http://localhost/admin",
            "http://169.254.169.254/latest/meta-data",
            "http://10.0.0.1/internal",
        ):
            r_bad_doc = await self.client.request(
                "POST",
                "/api/agents",
                json_body={"name": "SSRF Doc", "doc_urls": [bad_url]},
                headers=self.user_headers,
            )
            self.assertEqual(r_bad_doc.status_code, 400, f"Expected 400 for {bad_url}, got {r_bad_doc.status_code}")

            r_bad_mcp = await self.client.request(
                "POST",
                "/api/agents",
                json_body={"name": "SSRF MCP", "mcp_mode": "http", "mcp_config": {"url": bad_url}},
                headers=self.user_headers,
            )
            self.assertEqual(r_bad_mcp.status_code, 400, f"Expected 400 for MCP {bad_url}, got {r_bad_mcp.status_code}")

        # 3. Secret HTTP headers never leak in GET /api/agents and are preserved when editing other fields
        r_http = await self.client.request(
            "POST",
            "/api/agents",
            json_body={
                "name": "Private MCP",
                "mcp_mode": "http",
                "mcp_config": {
                    "url": "https://mcp.example.com/v1?api_key=query_secret_123",
                    "headers": {"Authorization": "Bearer super_secret_token_xyz"},
                },
            },
            headers=self.user_headers,
        )
        self.assertEqual(r_http.status_code, 200, r_http.text)
        self.assertNotIn("super_secret_token_xyz", r_http.text)
        self.assertNotIn("query_secret_123", r_http.text)
        priv_id = r_http.json()["agent"]["id"]

        r_get_all = await self.client.request("GET", "/api/agents", headers=self.user_headers)
        self.assertEqual(r_get_all.status_code, 200)
        self.assertNotIn("super_secret_token_xyz", r_get_all.text)
        self.assertNotIn("query_secret_123", r_get_all.text)

        # Update name + url without re-sending headers -> old Authorization header MUST stay preserved in encrypted DB!
        r_upd = await self.client.request(
            "PUT",
            f"/api/agents/{priv_id}",
            json_body={
                "name": "Private MCP Renamed",
                "mcp_mode": "http",
                "mcp_config": {"url": "https://mcp.example.com/v2"},
            },
            headers=self.user_headers,
        )
        self.assertEqual(r_upd.status_code, 200, r_upd.text)
        self.assertNotIn("super_secret_token_xyz", r_upd.text)
        internal = await self.database.get_hub_agent(
            priv_id, owner_id=self.regular_user["id"], include_secret_config=True
        )
        self.assertEqual(internal["mcp_config"]["url"], "https://mcp.example.com/v2")
        self.assertEqual(internal["mcp_config"]["headers"]["Authorization"], "Bearer super_secret_token_xyz")

        # 4. Cross-user isolation: admin cannot modify regular user's agent via /api/agents/{priv_id}
        r_cross = await self.client.request(
            "DELETE", f"/api/agents/{priv_id}", headers=self.admin_headers
        )
        self.assertEqual(r_cross.status_code, 404)

        # CLI sync writes `hub_agents` entry & lazy schemas cleanly
        self.agents_service.sync_user_agents_cli_files(self.regular_user)
        cli_home = self.config.ensure_user_cli_home(self.regular_user["id"])
        mcp_cfg = json.loads((cli_home / ".gemini" / "config" / "mcp_config.json").read_text(encoding="utf-8"))
        self.assertIn("hub_agents", mcp_cfg["mcpServers"])
        self.assertIn("/mcp/agents/", mcp_cfg["mcpServers"]["hub_agents"]["url"])
        self.assertTrue((cli_home / ".gemini" / "config" / "skills" / "context-agents" / "SKILL.md").is_file())


if __name__ == "__main__":
    unittest.main()
