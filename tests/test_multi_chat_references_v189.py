"""
Isolated automated regression tests for ZeroHub v=189:
Multi-chat reference expansion (`@chat` & batch `↩ Автору ТЗ` up to 12 dialogs),
OpenRouter user-turn injection without 48k/32k truncation, expanded mention menu (24),
and compact multi-chip CSS/PWA invariants.

Runs 100% inside `tempfile.TemporaryDirectory()` — NEVER touches live `data/hub.db`.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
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
    agy_engine,
    config,
    database,
    main as hub_main,
    openrouter_engine,
    openrouter_service,
    proxy_router,
)
from tests.test_frontend_contracts import STATIC, ShellParser
from tests.test_ui_foundation_v141 import top_level_blocks


def _run(coro):
    return asyncio.run(coro)


NODE_VM_V189_CHECKS = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const ids = JSON.parse(fs.readFileSync(0, "utf8"));
const noop = () => {};
const toastMessages = [];
const scrollIntoViewCalls = [];

function makeStubEl(id = "") {
  const classes = new Set(["hidden"]);
  let _innerHTML = "";
  const el = {
    id,
    title: "",
    value: "",
    textContent: "",
    className: "",
    scrollTop: 0,
    scrollHeight: 200,
    clientHeight: 200,
    clientWidth: 900,
    selectionStart: 0,
    dataset: {},
    options: [],
    children: [],
    classList: {
      add: (...ns) => ns.forEach((n) => classes.add(n)),
      remove: (...ns) => ns.forEach((n) => classes.delete(n)),
      toggle: (n, f) => {
        const next = f === undefined ? !classes.has(n) : Boolean(f);
        if (next) classes.add(n);
        else classes.delete(n);
        return next;
      },
      contains: (n) => classes.has(n),
    },
    style: { setProperty: noop, removeProperty: noop, getPropertyValue: () => "" },
    addEventListener: noop,
    removeEventListener: noop,
    setAttribute: noop,
    removeAttribute: noop,
    getAttribute: () => null,
    focus: noop,
    blur: noop,
    setSelectionRange: noop,
    remove: noop,
    appendChild(child) {
      el.children.push(child);
      if (id === "toastContainer" && child) {
        const txt = String(child.textContent || "").trim();
        if (txt) toastMessages.push(txt);
      }
      return child;
    },
    removeChild(child) {
      const idx = el.children.indexOf(child);
      if (idx >= 0) el.children.splice(idx, 1);
      return child;
    },
    querySelector(sel) {
      if (id === "chatMentionMenu" && sel === ".chat-mention-item.is-active" && _innerHTML.includes("is-active")) {
        return {
          scrollIntoView(opts) {
            scrollIntoViewCalls.push(opts || {});
          },
        };
      }
      return null;
    },
    querySelectorAll: () => [],
  };
  Object.defineProperty(el, "innerHTML", {
    get: () => _innerHTML,
    set: (v) => {
      _innerHTML = String(v || "");
    },
  });
  return el;
}

const nodes = new Map(ids.map((id) => [id, makeStubEl(id)]));
const doc = {
  documentElement: makeStubEl("html"),
  body: makeStubEl("body"),
  getElementById: (id) => nodes.get(id) ?? null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: (tag) => {
    const node = makeStubEl(tag || "div");
    node.appendChild = (child) => {
      node.children.push(child);
      if (child && child.textContent) {
        node.textContent = (node.textContent ? node.textContent + " " : "") + child.textContent;
      }
      return child;
    };
    return node;
  },
  addEventListener: noop,
};

const ctx = {
  document: doc,
  console,
  setTimeout: () => 0,
  clearTimeout: noop,
  setInterval: () => 0,
  clearInterval: noop,
  fetch: () => Promise.resolve({ ok: true, json: async () => ({}) }),
  URL,
  URLSearchParams,
  innerWidth: 1280,
  innerHeight: 860,
  addEventListener: noop,
  removeEventListener: noop,
  requestAnimationFrame: noop,
  cancelAnimationFrame: noop,
  localStorage: { getItem: () => null, setItem: noop, removeItem: noop },
  navigator: { userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", clipboard: {} },
  location: { protocol: "http:", host: "127.0.0.1:8765", origin: "http://127.0.0.1:8765", pathname: "/" },
  CSS: { escape: String, supports: () => true },
  matchMedia: () => ({ matches: false, addEventListener: noop, removeEventListener: noop }),
  WebSocket: { OPEN: 1, CONNECTING: 0, CLOSING: 2, CLOSED: 3 },
  __AGY_EXPORT_ADVISOR_FOR_TESTS__: true,
  __AGY_SKIP_AUTO_INIT__: true,
};
ctx.window = ctx;
ctx.globalThis = ctx;

vm.createContext(ctx);
vm.runInContext(fs.readFileSync("app/static/app.js", "utf8"), ctx, { filename: "app.js" });

const api = ctx.__AGY_ADVISOR_API__;
assert.ok(api, "Missing __AGY_ADVISOR_API__");
assert.equal(api.MAX_REFERENCED_CHATS, 12);
assert.equal(api.MAX_PENDING_HQ_RETURNS, 12);
assert.equal(api.MAX_MENTION_MENU_ITEMS, 24);
assert.equal(typeof api.selectReferencedChatFromMention, "function");
assert.equal(typeof api.renderChatMentionMenu, "function");
assert.equal(typeof api.getEffectivePendingHqReturns, "function");

// 1) Attach 6 dialogs (and up to 12) sequentially via selectReferencedChatFromMention;
//    limit toast must fire ONLY on the 13th dialog.
api.state.user = { id: "admin", role: "admin" };
api.state.activeChatId = "hq-chat";
api.state.activeChat = { id: "hq-chat", kind: "project", project_name: "CouncilProj", title: "ШТАБ" };
api.state.pendingReferencedChats = [];
toastMessages.length = 0;

for (let i = 1; i <= 6; i++) {
  api.selectReferencedChatFromMention({ id: `tab-${i}`, title: `Model ${i}`, access_mode: "read_only" }, i % 2 === 0 ? "last" : "full");
}
assert.equal(api.state.pendingReferencedChats.length, 6, "Must allow attaching 6 dialogs");
assert.equal(toastMessages.length, 0, "No limit toast expected for 6 dialogs");

for (let i = 7; i <= 12; i++) {
  api.selectReferencedChatFromMention({ id: `tab-${i}`, title: `Model ${i}`, access_mode: "read_only" }, "full");
}
assert.equal(api.state.pendingReferencedChats.length, 12, "Must allow attaching up to 12 dialogs");
assert.equal(toastMessages.length, 0, "No limit toast expected for 12 dialogs");

api.selectReferencedChatFromMention({ id: "tab-13", title: "Model 13", access_mode: "read_only" }, "full");
assert.equal(api.state.pendingReferencedChats.length, 12, "13th dialog must be rejected");
assert.equal(toastMessages.length, 1, "Limit toast must fire on the 13th dialog");
assert.ok(
  toastMessages[0].includes("12 связанных диалогов"),
  `Unexpected limit toast: ${toastMessages[0]}`
);

// 2) Batch HQ returns: 6 reports preserved, 15 reports capped at 12
const sixReports = Array.from({ length: 6 }, (_, idx) => ({
  sourceChatId: `exec-${idx + 1}`,
  sourceMsgId: 100 + idx,
  reportBodyText: `Report ${idx + 1}`,
}));
const holder6 = { pendingHqReturns: sixReports, pendingHqReturn: sixReports[0] };
const eff6 = api.getEffectivePendingHqReturns(holder6);
assert.equal(eff6.length, 6, "getEffectivePendingHqReturns must keep 6 reports");

const fifteenReports = Array.from({ length: 15 }, (_, idx) => ({
  sourceChatId: `exec-${idx + 1}`,
  sourceMsgId: 200 + idx,
  reportBodyText: `Report ${idx + 1}`,
}));
const holder15 = { pendingHqReturns: fifteenReports, pendingHqReturn: fifteenReports[0] };
const eff15 = api.getEffectivePendingHqReturns(holder15);
assert.equal(eff15.length, 12, "getEffectivePendingHqReturns must cap 15 reports at 12");

// 3) renderChatMentionMenu displays up to 24 candidates and scrolls active item into view
api.state.pendingReferencedChats = [];
api.state.viewingDesktopConv = false;
api.state.projectChatsCache.set("councilproj", {
  chats: Array.from({ length: 30 }, (_, idx) => ({
    id: `sibling-${idx + 1}`,
    title: `Sibling Tab ${idx + 1}`,
    kind: "project",
    project_name: "CouncilProj",
    access_mode: "read_only",
    is_archived: false,
  })),
});
api.state.chatMention.open = true;
api.state.chatMention.query = "";
api.state.chatMention.activeIndex = 14;
scrollIntoViewCalls.length = 0;

api.renderChatMentionMenu();
assert.equal(api.state.chatMention.items.length, 24, "Mention menu must render up to 24 items");
assert.equal(scrollIntoViewCalls.length, 1, "Active mention item must invoke scrollIntoView");
assert.equal(scrollIntoViewCalls[0].block, "nearest");
"""


class MultiChatReferencesV189Tests(unittest.TestCase):
    def setUp(self) -> None:
        self._live_db_path = ROOT_DIR / "data" / "hub.db"
        self._live_db_before = (
            (self._live_db_path.stat().st_size, self._live_db_path.stat().st_mtime_ns)
            if self._live_db_path.exists()
            else None
        )

        self._tmp = tempfile.TemporaryDirectory(prefix="agy_v189_")
        self.tmp_root = Path(self._tmp.name)
        self.test_db = self.tmp_root / "hub_test_v189.db"
        self.users_dir = self.tmp_root / "users"
        self.projects_root = self.tmp_root / "projects"
        self.shared_dir = self.tmp_root / "shared_projects"
        self.cli_homes = self.tmp_root / "cli_homes"
        for d in (self.users_dir, self.projects_root, self.shared_dir, self.cli_homes):
            d.mkdir(parents=True, exist_ok=True)
        self.council_dir = self.projects_root / "CouncilProj"
        self.council_dir.mkdir(parents=True, exist_ok=True)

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

        database.close_db_pool_sync()
        database.DB_PATH = self.test_db
        config.DB_PATH = self.test_db
        config.USERS_DIR = self.users_dir
        config.PROJECTS_ROOT = self.projects_root
        config.SHARED_PROJECTS_DIR = self.shared_dir
        config.CLI_HOMES_DIR = self.cli_homes

        _run(database.init_db())
        self.admin_user = _run(database.get_user_by_id("admin"))

    def tearDown(self) -> None:
        agy_engine.ACTIVE_RUNS.clear()
        openrouter_engine.ACTIVE_RUNS.clear()
        openrouter_service._MODELS_CACHE["fetched_at"] = self._orig_cache["fetched_at"]
        openrouter_service._MODELS_CACHE["items"] = self._orig_cache["items"]
        openrouter_service._MODELS_CACHE["by_id"] = self._orig_cache["by_id"]
        database.close_db_pool_sync()
        database.DB_PATH = self._orig_db
        config.DB_PATH = self._orig_cfg_db
        config.USERS_DIR = self._orig_users
        config.PROJECTS_ROOT = self._orig_proj
        config.SHARED_PROJECTS_DIR = self._orig_shared
        config.CLI_HOMES_DIR = self._orig_cli_homes
        self._tmp.cleanup()

        live_after = (
            (self._live_db_path.stat().st_size, self._live_db_path.stat().st_mtime_ns)
            if self._live_db_path.exists()
            else None
        )
        self.assertEqual(self._live_db_before, live_after, "Live data/hub.db must remain untouched")

    def test_01_backend_council_6_to_12_referenced_chats_and_hq_returns(self) -> None:
        """E2E council turn: 6 tabs reach the engine intact, usage stores all 6, 15 items cap cleanly at 12."""

        async def scenario():
            hq_chat = await database.create_chat(
                title="ШТАБ Консилиум",
                kind="project",
                project_name="CouncilProj",
                project_path=str(self.council_dir),
                owner_id=self.admin_user["id"],
            )

            model_names = ["Deepseek", "Gemini", "Claude", "ChatGPT", "Qwen", "Grok"]
            council_tabs = []
            for idx, name in enumerate(model_names, start=1):
                tab = await database.create_chat(
                    title=name,
                    kind="project",
                    project_name="CouncilProj",
                    project_path=str(self.council_dir),
                    owner_id=self.admin_user["id"],
                )
                await database.add_message(
                    tab["id"], role="user", content=f"Проанализируй архитектуру #{idx} ({name})"
                )
                await database.add_message(
                    tab["id"],
                    role="assistant",
                    content=f"ВЫВОД_КОНСИЛИУМА_{name.upper()}_UNIQUE_{idx}: подробная позиция {name}.",
                )
                council_tabs.append((name, tab))

            ref_specs = [
                {"id": tab["id"], "scope": "last" if i % 2 == 0 else "full"}
                for i, (_, tab) in enumerate(council_tabs)
            ]

            captured_calls: list[dict[str, Any]] = []

            async def fake_stream_agy_turn(**kwargs):
                captured_calls.append(kwargs)
                yield {
                    "type": "done",
                    "content": "Синтез всех 6 мнений завершён.",
                    "tool_calls": [],
                    "usage": {},
                }

            with ExitStack() as stack:
                for obj, attr, repl in [
                    (hub_main, "fetch_available_models", AsyncMock(return_value=agy_engine.DEFAULT_MODELS)),
                    (hub_main, "get_cli_auth_status", lambda: {"ok": True}),
                    (hub_main.openrouter_service, "is_user_openrouter_bridge_active", AsyncMock(return_value=False)),
                    (hub_main.sandbox_service, "is_user_sandbox_eligible", lambda user: False),
                    (hub_main.host_service_manager, "is_user_host_eligible", lambda user: False),
                    (hub_main, "_refresh_and_broadcast_quotas", AsyncMock()),
                    (hub_main.ws_manager, "broadcast_for_chat", AsyncMock()),
                    (hub_main, "_maybe_generate_live_outline_title_task", AsyncMock(return_value=None)),
                    (hub_main, "_dispatch_turn_webpush", AsyncMock(return_value=None)),
                    (hub_main, "stream_agy_turn", fake_stream_agy_turn),
                ]:
                    stack.enter_context(patch.object(obj, attr, repl))

                await hub_main._run_turn_task_inner(
                    chat_id=hq_chat["id"],
                    prompt="Сведи позиции всех 6 моделей в единое решение.",
                    attachments=[],
                    override_model="gemini-4-carbon-high",
                    override_access_mode="read_only",
                    trigger_user=self.admin_user,
                    referenced_chats=ref_specs,
                )

            self.assertEqual(len(captured_calls), 1)
            blocks = captured_calls[0]["referenced_chat_blocks"]
            self.assertEqual(len(blocks), 6, "All 6 <REFERENCED_CHAT> blocks must reach the engine")
            joined_blocks = "\n".join(blocks)
            for idx, (name, _) in enumerate(council_tabs, start=1):
                self.assertIn(f'<REFERENCED_CHAT title="{name}"', joined_blocks)
                self.assertIn(f"ВЫВОД_КОНСИЛИУМА_{name.upper()}_UNIQUE_{idx}", joined_blocks)

            saved_user = [m for m in await database.get_messages(hq_chat["id"]) if m["role"] == "user"][-1]
            saved_refs = (saved_user.get("usage") or {}).get("referenced_chats") or []
            self.assertEqual(len(saved_refs), 6, "usage['referenced_chats'] must store all 6 chips")
            self.assertEqual(
                [(r["id"], r["scope"]) for r in saved_refs],
                [(s["id"], s["scope"]) for s in ref_specs],
            )

            # Create 9 more sibling tabs (total 15) and verify cap == 12
            extra_tabs = []
            for j in range(7, 16):
                extra_tabs.append(
                    await database.create_chat(
                        title=f"ExtraModel{j}",
                        kind="project",
                        project_name="CouncilProj",
                        project_path=str(self.council_dir),
                        owner_id=self.admin_user["id"],
                    )
                )
            all_15_specs = [{"id": t["id"], "scope": "last"} for _, t in council_tabs] + [
                {"id": t["id"], "scope": "full"} for t in extra_tabs
            ]
            self.assertEqual(len(all_15_specs), 15)
            sanitized_15 = hub_main._sanitize_referenced_chat_specs(all_15_specs)
            self.assertEqual(len(sanitized_15), 12)
            self.assertEqual(hub_main.MAX_REFERENCED_CHATS, 12)

            allowed_15 = await hub_main._resolve_allowed_referenced_chats(
                hq_chat, self.admin_user, all_15_specs
            )
            self.assertEqual(len(allowed_15), 12)
            self.assertEqual([x["id"] for x in allowed_15], [s["id"] for s in all_15_specs[:12]])

            # _sanitize_hq_return_sources: 6 preserved, 15 capped at 12
            hq_6 = [
                {"chat_id": f"c{k}", "message_id": k, "return_uid": f"u{k}", "review_mode": "fast"}
                for k in range(1, 7)
            ]
            hq_15 = [
                {"chat_id": f"c{k}", "message_id": k, "return_uid": f"u{k}", "review_mode": "review"}
                for k in range(1, 16)
            ]
            self.assertEqual(len(hub_main._sanitize_hq_return_sources({"hq_return_sources": hq_6})), 6)
            san_hq_15 = hub_main._sanitize_hq_return_sources({"hq_return_sources": hq_15})
            self.assertEqual(len(san_hq_15), 12)
            self.assertEqual(hub_main.MAX_HQ_RETURN_SOURCES, 12)

        _run(scenario())

    def test_02_openrouter_large_multi_chat_refs_over_48k_and_continue_turn(self) -> None:
        """OpenRouter: 5 @chat blocks (~75k chars) go into user message intact without displacing system rules/agents."""
        ref_blocks = []
        for idx in range(1, 6):
            filler = f"REF_BODY_{idx}_" + ("analysis_segment_" * 870)  # ~14.8k chars each -> ~74.5k total
            ref_blocks.append(
                f'<REFERENCED_CHAT title="Tab_{idx}" mode="read_only" scope="full">\n'
                f"START_MARKER_TAB_{idx}\n{filler}\nEND_MARKER_TAB_{idx}\n</REFERENCED_CHAT>"
            )
        total_ref_len = sum(len(b) for b in ref_blocks)
        self.assertGreater(total_ref_len, 70_000)

        agent_rules_marker = "AGENT_RULES_MUST_SURVIVE_V189"
        compacted_marker = "COMPACTED_SUMMARY_MUST_SURVIVE_V189"
        active_agents = [
            {
                "id": "ag-1",
                "slug": "council_guard",
                "name": "Council Guard Agent",
                "description": "Checks API contracts",
                "system_prompt": "ACTIVE_AGENT_PROMPT_MUST_SURVIVE_V189",
                "docs_count": 3,
                "mcp_mode": "none",
            }
        ]

        # 1) Direct call to build_openrouter_agent_system_prompt still keeps rules/agents/summary ahead of refs
        direct_sys = openrouter_engine.build_openrouter_agent_system_prompt(
            kind="project",
            access_mode="read_only",
            execution_contour="direct_host",
            project_name="CouncilProj",
            referenced_chat_blocks=ref_blocks,
            agent_rules=agent_rules_marker,
            active_agents=active_agents,
            compacted_summary=compacted_marker,
            tools_enabled=False,
        )
        self.assertLessEqual(len(direct_sys), 48_000)
        self.assertIn(agent_rules_marker, direct_sys)
        self.assertIn("ACTIVE_AGENT_PROMPT_MUST_SURVIVE_V189", direct_sys)
        self.assertIn(compacted_marker, direct_sys)
        self.assertLess(direct_sys.index(compacted_marker), direct_sys.index("START_MARKER_TAB_1"))

        # 2) build_openrouter_messages normal turn: deduplicates trailing user msg BEFORE prepending refs,
        #    injects all 5 blocks (~75k chars) untruncated into user message
        prompt_text = "Сравни все 5 вариантов без потерь."
        msgs, has_img = openrouter_engine.build_openrouter_messages(
            system_prompt="SYS_ONLY",
            history_messages=[
                {"id": 1, "role": "user", "content": "Привет", "status": "done"},
                {"id": 2, "role": "assistant", "content": "Готов.", "status": "done"},
                {"id": 3, "role": "user", "content": prompt_text, "status": "done"},
            ],
            compacted_up_to_msg_id=0,
            current_prompt=prompt_text,
            referenced_chat_blocks=ref_blocks,
            kind="project",
        )
        self.assertFalse(has_img)
        user_msgs = [m for m in msgs if m["role"] == "user"]
        self.assertEqual(len(user_msgs), 2, "Duplicate trailing user message must be popped before prepending refs")
        last_user = user_msgs[-1]["content"]
        self.assertIn("[Прикреплённый контекст соседних вкладок этого проекта (@чат)", last_user)
        self.assertGreater(len(last_user), 70_000)
        for idx in range(1, 6):
            self.assertIn(f"START_MARKER_TAB_{idx}", last_user)
            self.assertIn(f"END_MARKER_TAB_{idx}", last_user)
        self.assertTrue(last_user.endswith(prompt_text))

        # 3) build_openrouter_messages with is_continue_turn=True + partial initial_content:
        #    injects full ref_prefix into historical user msg AFTER 32k truncation of own text, no duplicate on nudge
        own_long_user = "OWN_HEAD_" + ("x" * 35_000) + "_OWN_TAIL"
        cont_msgs, _ = openrouter_engine.build_openrouter_messages(
            system_prompt="SYS_ONLY",
            history_messages=[
                {"id": 10, "role": "user", "content": own_long_user, "status": "done"},
                {"id": 11, "role": "assistant", "content": "Обрывок", "status": "cancelled"},
            ],
            compacted_up_to_msg_id=0,
            current_prompt="Продолжи с места остановки.",
            is_continue_turn=True,
            initial_content="Начал сравнение по пункту 1...",
            referenced_chat_blocks=ref_blocks,
            kind="chat",
        )
        cont_users = [m for m in cont_msgs if m["role"] == "user"]
        self.assertEqual(len(cont_users), 2)
        hist_user_content = cont_users[0]["content"]
        self.assertIn("[Прикреплённый контекст связанных диалогов (@чат)", hist_user_content)
        self.assertIn("…[сокращено]…", hist_user_content)
        for idx in range(1, 6):
            self.assertIn(f"START_MARKER_TAB_{idx}", hist_user_content)
            self.assertIn(f"END_MARKER_TAB_{idx}", hist_user_content)
        self.assertGreater(len(hist_user_content), 95_000)
        self.assertEqual(cont_users[1]["content"], "Продолжи с места остановки.")
        self.assertNotIn("START_MARKER_TAB_1", cont_users[1]["content"])

        # 4) Full stream_openrouter_turn end-to-end payload check
        async def run_stream_or():
            openrouter_service._MODELS_CACHE["fetched_at"] = 9_999_999_999.0
            openrouter_service._MODELS_CACHE["items"] = [
                {
                    "id": "deepseek/deepseek-r1",
                    "name": "DeepSeek R1",
                    "context_length": 163840,
                    "supports_reasoning": True,
                    "supports_tools": True,
                    "pricing": {"prompt_per_m": 0.55, "completion_per_m": 2.19},
                }
            ]
            openrouter_service._MODELS_CACHE["by_id"] = {
                "deepseek/deepseek-r1": openrouter_service._MODELS_CACHE["items"][0]
            }
            await database.upsert_user_openrouter_config(
                self.admin_user["id"],
                new_api_key="or-dummy-key-v189",
                is_enabled=True,
                agent_rules=agent_rules_marker,
            )
            chat = await database.create_chat(
                title="OR Council",
                kind="project",
                project_name="CouncilProj",
                project_path=str(self.council_dir),
                owner_id=self.admin_user["id"],
            )
            captured_payloads: list[dict[str, Any]] = []

            async def mock_sse_round(*, payload, **kwargs):
                captured_payloads.append(payload)
                yield (
                    "chunk",
                    {
                        "choices": [{"delta": {"content": "Итог по 5 чатам готов."}, "finish_reason": "stop"}],
                        "usage": {"prompt_tokens": 25000, "completion_tokens": 20, "cost": 0.01},
                    },
                )
                yield ("eof", None)

            events = []
            with (
                patch.object(proxy_router, "ensure_proxy_for_context", AsyncMock(return_value="")),
                patch.object(openrouter_engine, "_iter_openrouter_sse_round", side_effect=mock_sse_round),
            ):
                async for ev in openrouter_engine.stream_openrouter_turn(
                    chat_id=chat["id"],
                    kind="project",
                    project_name="CouncilProj",
                    model="openrouter:deepseek/deepseek-r1",
                    access_mode="read_only",
                    prompt="Сделай сводный разбор 5 вкладок.",
                    user=self.admin_user,
                    chat_title=chat["title"],
                    referenced_chat_blocks=ref_blocks,
                    compacted_summary=compacted_marker,
                    active_agents=active_agents,
                ):
                    events.append(ev)

            self.assertEqual(len(captured_payloads), 1)
            sent_msgs = captured_payloads[0]["messages"]
            sys_content = sent_msgs[0]["content"]
            usr_content = sent_msgs[-1]["content"]
            self.assertEqual(sent_msgs[0]["role"], "system")
            self.assertEqual(sent_msgs[-1]["role"], "user")
            # System prompt retains all rules/agents/summary and is NOT bloated by @chat blocks
            self.assertIn(agent_rules_marker, sys_content)
            self.assertIn("ACTIVE_AGENT_PROMPT_MUST_SURVIVE_V189", sys_content)
            self.assertIn(compacted_marker, sys_content)
            self.assertNotIn("START_MARKER_TAB_1", sys_content)
            # User turn receives ALL 5 @chat blocks (~75k chars) without 48k/32k truncation
            self.assertGreater(len(usr_content), 70_000)
            for idx in range(1, 6):
                self.assertIn(f"START_MARKER_TAB_{idx}", usr_content)
                self.assertIn(f"END_MARKER_TAB_{idx}", usr_content)

        _run(run_stream_or())

    def test_03_frontend_node_vm_and_css_pwa_invariants(self) -> None:
        """Frontend Node VM (12 refs, 12 HQ returns, 24 mention items) + CSS/PWA/BOM contracts."""
        # 1) UTF-8 without BOM across all modified targets
        for rel in (
            "app/main.py",
            "app/openrouter_engine.py",
            "app/static/app.js",
            "app/static/ui-system.css",
            "app/static/index.html",
            "app/static/sw.js",
        ):
            raw = (ROOT_DIR / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"UTF-8 BOM forbidden in {rel}")
            raw.decode("utf-8")

        # 2) node --check on app.js
        chk = subprocess.run(
            ["node", "--check", str(STATIC / "app.js")],
            cwd=ROOT_DIR,
            capture_output=True,
            encoding="utf-8",
            timeout=20,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(chk.returncode, 0, chk.stderr)

        # 3) No leftover hardcoded 3/4 caps for referenced chats or HQ returns in app.js
        app_js = (STATIC / "app.js").read_text(encoding="utf-8")
        for forbidden in (
            "pendingReferencedChats.slice(0, 3)",
            "referencedChats: nextRefs.slice(0, 3)",
            "pendingReferencedChats.length >= 3",
            "pendingReferencedChats || []).length >= 3",
            "pendingHqReturns.filter(Boolean).slice(0, 4)",
        ):
            self.assertNotIn(forbidden, app_js, f"Residual hardcoded cap found in app.js: {forbidden}")

        # 4) Run Node VM behavioral checks
        parser = ShellParser()
        parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
        proc = subprocess.run(
            ["node", "-e", NODE_VM_V189_CHECKS],
            cwd=ROOT_DIR,
            input=json.dumps(sorted(parser.ids)),
            capture_output=True,
            encoding="utf-8",
            timeout=30,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(proc.returncode, 0, f"Node VM checks failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")

        # 5) CSS invariants: 5 @layer blocks, !important <= 1, compact chip scroll rules present
        ui_css, blocks = top_level_blocks("ui-system.css")
        self.assertEqual(
            blocks,
            [
                "@layer tokens",
                "@layer primitives",
                "@layer shell",
                "@layer components",
                "@layer utilities",
            ],
        )
        cleaned_css = re.sub(r"/\*[\s\S]*?\*/", "", ui_css)
        self.assertLessEqual(
            len(re.findall(r"!\s*important\b", cleaned_css, flags=re.IGNORECASE)),
            1,
            "ui-system.css !important budget exceeded",
        )
        self.assertIn("#referencedChatsPreview.referenced-chats-preview", cleaned_css)
        self.assertIn("max-height: 112px;", cleaned_css)
        self.assertIn("max-height: 92px;", cleaned_css)
        self.assertIn("#chatMentionMenu .chat-mention-list", cleaned_css)
        self.assertIn("max-height: min(320px, 46vh);", cleaned_css)

        # 6) PWA cache version v=189 synchronized across sw.js and index.html
        sw_src = (STATIC / "sw.js").read_text(encoding="utf-8")
        html_src = (STATIC / "index.html").read_text(encoding="utf-8")
        m_cache = re.search(r'CACHE_NAME\s*=\s*"agy-hub-v(\d+)"', sw_src)
        self.assertIsNotNone(m_cache)
        ver = int(m_cache.group(1))
        self.assertGreaterEqual(ver, 189)
        for asset in ("styles.css", "ui-system.css", "ui-shell.js", "app.js"):
            self.assertIn(f"/static/{asset}?v={ver}", sw_src)
            self.assertIn(f"/static/{asset}?v={ver}", html_src)


if __name__ == "__main__":
    unittest.main()
