"""Isolated regression tests for ZeroHub v=195:
- Windowed DOM reconciliation (`renderedStartIdx > 0`) removing stale `__opt_*` nodes & `client_msg_id` matching
- Server-side `client_msg_id` idempotency, `send_dedup_ack`, and `usage["client_msg_id"]` persistence
- Handoff chip separation of `Сжатие…` (`is-compacting`) vs `Выполняется` (`is-running`) & live refresh
- `text_delta` micro-coalescing (`40 ms` / `1024 chars`) with `base_len` HTTP-snapshot watermark guard
- SQLite `has_thinking` migration/backfill, differential `checkpoint_streaming_message`, projection
  `get_project_memories_summary_map`, DB pool tuning, Windows-safe log rotation, and PWA v195 / CSS budgets.

Runs 100% inside temporary directories and Node VM — never touches live `data/hub.db` or network.
"""
from __future__ import annotations

import asyncio
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock

import pytest
from fastapi import WebSocketDisconnect

os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
os.environ.setdefault("ORT_DISABLE_ALL_GPU", "1")
os.environ.setdefault("NVIDIA_VISIBLE_DEVICES", "none")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app import (
    agy_engine,
    auth,
    claude_engine,
    codex_engine,
    config,
    database,
    main,
    openrouter_service,
    sandbox_service,
)
import run_server
from tests.test_frontend_contracts import STATIC, ShellParser


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _hidden_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


@pytest.fixture
def isolated_hub(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    db_path = tmp_path / "data" / "hub.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    users_dir = tmp_path / "users"
    uploads_dir = tmp_path / "data" / "uploads"
    shared_dir = tmp_path / "shared_projects"
    cli_homes_dir = tmp_path / "data" / "cli_homes"
    agy_cli_dir = tmp_path / "agy_cli"
    agy_app_dir = tmp_path / "agy_app"
    certs_dir = tmp_path / "data" / "certs"
    sessions_dir = tmp_path / "data" / "sessions"
    projects_root = tmp_path / "projects"
    sandbox_dir = tmp_path / "sandbox"

    for key, path in {
        "BASE_DIR": tmp_path,
        "DATA_DIR": tmp_path / "data",
        "DB_PATH": db_path,
        "UPLOADS_DIR": uploads_dir,
        "USERS_DIR": users_dir,
        "SHARED_PROJECTS_DIR": shared_dir,
        "CLI_HOMES_DIR": cli_homes_dir,
        "AGY_CLI_DATA_DIR": agy_cli_dir,
        "AGY_APP_DATA_DIR": agy_app_dir,
        "CERTS_DIR": certs_dir,
        "SESSIONS_DIR": sessions_dir,
        "PROJECTS_ROOT": projects_root,
        "CHAT_SANDBOX_DIR": sandbox_dir,
        "ENV_PATH": tmp_path / ".env",
        "SECRET_KEY_FILE": tmp_path / "data" / ".secret_key",
    }.items():
        monkeypatch.setattr(config, key, path)

    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(database, "USERS_DIR", users_dir)
    monkeypatch.setattr(database, "SHARED_PROJECTS_DIR", shared_dir)
    monkeypatch.setattr(config, "get_effective_users_dir", lambda: users_dir)
    monkeypatch.setattr(config, "get_effective_legacy_uploads_dir", lambda: uploads_dir)
    monkeypatch.setattr(main, "ws_manager", main.ConnectionManager())
    monkeypatch.setattr(main, "ACTIVE_TURN_TASKS", {})
    monkeypatch.setattr(main, "COMPACTING_CHATS", set())
    monkeypatch.setattr(main, "COMPACTING_OWNERS", {})
    monkeypatch.setattr(main, "COMPACTING_TASKS", {})
    monkeypatch.setattr(main, "CHAT_TURN_QUEUES", {})
    monkeypatch.setattr(main, "CHAT_QUEUE_PAUSED", set())
    monkeypatch.setattr(main, "_CHAT_DISPATCH_LOCKS", {})
    monkeypatch.setattr(main, "_INFLIGHT_HQ_RETURN_UIDS", set())
    monkeypatch.setattr(main, "_RECENT_CLIENT_MSG_IDS", main.OrderedDict())
    monkeypatch.setattr(agy_engine, "ACTIVE_RUNS", {})
    monkeypatch.setattr(main, "active_generations", agy_engine.ACTIVE_RUNS)
    monkeypatch.setattr(claude_engine, "ACTIVE_RUNS", agy_engine.ACTIVE_RUNS)
    monkeypatch.setattr(codex_engine, "ACTIVE_RUNS", agy_engine.ACTIVE_RUNS)
    monkeypatch.setenv("HUB_SECRET_KEY", "v195-isolated-test-master-key")

    database._reset_usage_ledger_cache()
    database.invalidate_user_cache()
    database.invalidate_chat_list_cache()
    _run(database.init_db())
    yield tmp_path
    _run(database.close_db_pool())
    database._reset_usage_ledger_cache()
    database.invalidate_user_cache()
    database.invalidate_chat_list_cache()


def _patch_minimal_turn_helpers(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        main,
        "fetch_available_models",
        AsyncMock(return_value=[{"id": "gemini-4-argon-low", "label": "Gemini 4 Argon"}]),
    )
    monkeypatch.setattr(main, "_get_models_for_user", AsyncMock(return_value=[{"id": "gemini-4-argon-low"}]))
    monkeypatch.setattr(main, "get_cli_auth_status", lambda: {"ok": True})
    monkeypatch.setattr(main, "_enforce_user_turn_quotas", AsyncMock(return_value=""))
    monkeypatch.setattr(openrouter_service, "is_user_openrouter_bridge_active", AsyncMock(return_value=False))
    monkeypatch.setattr(sandbox_service, "is_user_sandbox_eligible", lambda _u: False)
    monkeypatch.setattr(main.host_service_manager, "is_user_host_eligible", lambda _u: False)
    monkeypatch.setattr(main, "_dispatch_turn_webpush", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_refresh_and_broadcast_quotas", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_maybe_generate_live_outline_title_task", AsyncMock(return_value=None))
    monkeypatch.setattr(main, "_notify_gdrive_change_for_user", lambda *a, **kw: None)


def _run_node_vm_script(script_body: str) -> str:
    parser = ShellParser()
    parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    parser.close()
    ids = sorted(parser.ids.keys())

    harness = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const ids = JSON.parse(fs.readFileSync(0, "utf8"));
const noop = () => {};

function makeEl(tag = "div", id = "") {
  const classes = new Set();
  const attrs = new Map();
  let _innerHTML = "";
  let _textContent = "";
  const el = {
    tagName: String(tag || "div").toUpperCase(),
    id: String(id || ""),
    value: "",
    dataset: {},
    options: [],
    children: [],
    parentNode: null,
    style: { setProperty: noop, removeProperty: noop, getPropertyValue: () => "" },
    addEventListener: noop,
    removeEventListener: noop,
    focus: noop,
    blur: noop,
    setSelectionRange: noop,
    scrollIntoView: noop,
    get className() {
      return Array.from(classes).join(" ");
    },
    set className(v) {
      classes.clear();
      for (const tok of String(v || "").split(/\s+/).filter(Boolean)) classes.add(tok);
    },
    classList: {
      add: (...ns) => ns.forEach((n) => n && classes.add(n)),
      remove: (...ns) => ns.forEach((n) => classes.delete(n)),
      toggle: (n, f) => {
        const next = f === undefined ? !classes.has(n) : Boolean(f);
        if (next) classes.add(n);
        else classes.delete(n);
        return next;
      },
      contains: (n) => classes.has(n),
    },
    get childNodes() {
      return el.children;
    },
    get firstChild() {
      return el.children[0] || null;
    },
    get nextSibling() {
      if (!el.parentNode) return null;
      const idx = el.parentNode.children.indexOf(el);
      return idx >= 0 && idx + 1 < el.parentNode.children.length
        ? el.parentNode.children[idx + 1]
        : null;
    },
    get innerHTML() {
      return _innerHTML;
    },
    set innerHTML(v) {
      _innerHTML = String(v || "");
      if (_innerHTML === "") el.children = [];
    },
    get textContent() {
      return _textContent;
    },
    set textContent(v) {
      _textContent = String(v || "");
    },
    setAttribute(k, v) {
      attrs.set(k, String(v));
      if (k === "data-msg-id") el.dataset.msgId = String(v);
      if (k === "data-client-msg-id") el.dataset.clientMsgId = String(v);
    },
    removeAttribute(k) {
      attrs.delete(k);
    },
    getAttribute(k) {
      if (k === "data-msg-id" && el.dataset.msgId !== undefined) return String(el.dataset.msgId);
      if (k === "data-client-msg-id" && el.dataset.clientMsgId !== undefined) return String(el.dataset.clientMsgId);
      return attrs.has(k) ? attrs.get(k) : null;
    },
    appendChild(child) {
      if (!child) return child;
      if (child.isFragment) {
        for (const c of child.children.slice()) el.appendChild(c);
        child.children = [];
        return child;
      }
      if (child.parentNode && child.parentNode !== el) {
        child.remove();
      }
      const existingIdx = el.children.indexOf(child);
      if (existingIdx >= 0) el.children.splice(existingIdx, 1);
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    append(...items) {
      for (const item of items) {
        if (item && typeof item === "object") el.appendChild(item);
      }
    },
    prepend(...items) {
      for (let i = items.length - 1; i >= 0; i--) {
        const item = items[i];
        if (item && typeof item === "object") el.insertBefore(item, el.children[0] || null);
      }
    },
    insertBefore(child, ref) {
      if (!child) return child;
      if (child.parentNode) child.remove();
      const idx = ref ? el.children.indexOf(ref) : -1;
      child.parentNode = el;
      if (idx >= 0) el.children.splice(idx, 0, child);
      else el.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = el.children.indexOf(child);
      if (idx >= 0) {
        el.children.splice(idx, 1);
        child.parentNode = null;
      }
      return child;
    },
    remove() {
      if (el.parentNode) el.parentNode.removeChild(el);
    },
    replaceWith(nextEl) {
      if (!el.parentNode) return;
      const p = el.parentNode;
      const idx = p.children.indexOf(el);
      if (idx < 0) return;
      if (nextEl.parentNode) nextEl.remove();
      nextEl.parentNode = p;
      p.children[idx] = nextEl;
      el.parentNode = null;
    },
    replaceChildren(...nodes) {
      for (const c of el.children) c.parentNode = null;
      el.children = [];
      for (const n of nodes) el.appendChild(n);
    },
    matchesSimple(sel) {
      const s = String(sel || "").trim();
      if (!s) return false;
      const idM = s.match(/^\[data-msg-id="([^"]*)"\]$/);
      if (idM) return String(el.dataset.msgId ?? "") === idM[1];
      if (s === ".msg-row[data-msg-id]" || s === ":scope > .msg-row[data-msg-id]") {
        return classes.has("msg-row") && el.dataset.msgId !== undefined;
      }
      if (s === ".msg-row.assistant[data-msg-id]") {
        return classes.has("msg-row") && classes.has("assistant") && el.dataset.msgId !== undefined;
      }
      if (s === ".msg-code-handoffs") return classes.has("msg-code-handoffs");
      if (s === ".assistant-card") return classes.has("assistant-card");
      if (s === ".assistant-footer-slot") return classes.has("assistant-footer-slot");
      if (s === ".chat-loading-skeleton") return classes.has("chat-loading-skeleton");
      if (s === ".msg-continue-bar") return classes.has("msg-continue-bar");
      if (s === ".msg-live-elapsed") return classes.has("msg-live-elapsed");
      if (s === "details.hec-details[open]") return el.tagName === "DETAILS" && classes.has("hec-details") && Boolean(el.open);
      const handoffM = s.match(/^\.msg-code-handoff-chip\[data-open-handoff-chat="([^"]*)"\]$/);
      if (handoffM) {
        return classes.has("msg-code-handoff-chip") && attrs.get("data-open-handoff-chat") === handoffM[1];
      }
      return false;
    },
    querySelectorAll(sel) {
      const s = String(sel || "").trim();
      if (s.startsWith(":scope > ")) {
        const sub = s.slice(9).trim();
        return el.children.filter((c) => c.matchesSimple(sub));
      }
      const out = [];
      const walk = (node) => {
        for (const c of node.children) {
          if (c.matchesSimple(s)) out.push(c);
          walk(c);
        }
      };
      walk(el);
      return out;
    },
    querySelector(sel) {
      const all = el.querySelectorAll(sel);
      return all.length > 0 ? all[0] : null;
    },
    closest(sel) {
      let cur = el;
      while (cur) {
        if (cur.matchesSimple && cur.matchesSimple(sel)) return cur;
        cur = cur.parentNode;
      }
      return null;
    },
  };
  return el;
}

const nodes = new Map(ids.map((id) => [id, makeEl("div", id)]));
const storageMap = new Map();
const fakeStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => storageMap.set(k, String(v)),
  removeItem: (k) => storageMap.delete(k),
};
const doc = {
  hidden: false,
  documentElement: makeEl("html", "html"),
  body: makeEl("body", "body"),
  getElementById: (id) => nodes.get(id) ?? null,
  querySelector: (s) => (s && s.startsWith("#") ? nodes.get(s.slice(1)) ?? null : null),
  querySelectorAll: () => [],
  createElement: (tag) => makeEl(tag),
  createDocumentFragment: () => {
    const f = makeEl("fragment");
    f.isFragment = true;
    return f;
  },
  addEventListener: noop,
  removeEventListener: noop,
};

const ctx = {
  document: doc,
  console,
  setTimeout: () => 0,
  clearTimeout: noop,
  setInterval: () => 0,
  clearInterval: noop,
  requestAnimationFrame: noop,
  cancelAnimationFrame: noop,
  fetch: () => Promise.resolve({ ok: true, json: async () => ({}) }),
  URL,
  URLSearchParams,
  innerWidth: 1440,
  innerHeight: 900,
  addEventListener: noop,
  removeEventListener: noop,
  localStorage: fakeStorage,
  sessionStorage: fakeStorage,
  navigator: { userAgent: "Mozilla/5.0 (Windows NT 10.0; Win64; x64)", clipboard: {} },
  location: { protocol: "http:", host: "127.0.0.1:8787", origin: "http://127.0.0.1:8787", pathname: "/" },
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
const document = doc;
assert.ok(api, "Missing __AGY_ADVISOR_API__");
""" + "\n" + script_body

    proc = subprocess.run(
        ["node", "-e", harness],
        input=json.dumps(ids),
        cwd=ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=25,
        **_hidden_kwargs(),
    )
    assert proc.returncode == 0, f"Node VM check failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    return proc.stdout


def test_01_reconcile_removes_optimistic_on_windowed_chat_and_client_msg_id() -> None:
    out = _run_node_vm_script(
        r"""
const hqChat = {
  id: "hq-long-1",
  kind: "project",
  project_name: "ZeroHub",
  title: "ШТАБ",
  access_mode: "read_only",
  is_shared_project: true,
};
api.state.activeChatId = hqChat.id;
api.state.activeChat = hqChat;
api.state.currentUser = { id: "u1", username: "admin", display_name: "Админ", role: "admin" };

// Build a long chat (>30 messages) with renderedStartIdx > 0 and a trailing __opt_1 card
const baseMsgs = [];
for (let i = 1; i <= 40; i++) {
  baseMsgs.push({
    id: i,
    chat_id: hqChat.id,
    role: i % 2 === 1 ? "user" : "assistant",
    content: `История сообщение #${i}`,
    status: "done",
    author_name: "Админ",
    usage: {},
  });
}
const optMsg = {
  id: "__opt_1",
  chat_id: hqChat.id,
  role: "user",
  content: "Отчёт по пакету v195  \r\n",
  author_name: "Админ",
  status: "done",
  usage: { client_msg_id: "cm_1_xyz99" },
  _optimistic: true,
};
const prevArr = baseMsgs.concat([optMsg]);
api.state.messages = prevArr.slice();
api.state.renderedStartIdx = 15;

// Populate DOM for visible window [15 .. end] including __opt_1
api.els.messagesList.replaceChildren();
for (const m of prevArr.slice(api.state.renderedStartIdx)) {
  api.els.messagesList.appendChild(api.buildMessageDom(m));
}
assert.equal(
  api.els.messagesList.querySelectorAll(":scope > .msg-row[data-msg-id]").length,
  prevArr.length - 15
);

// Server returns nextArr where __opt_1 is replaced by real id=901 with trimmed text & same client_msg_id
const serverUserMsg = {
  id: 901,
  chat_id: hqChat.id,
  role: "user",
  content: "Отчёт по пакету v195",
  author_name: "Админ",
  status: "done",
  usage: { client_msg_id: "cm_1_xyz99" },
};
const nextArr = baseMsgs.concat([serverUserMsg]);
api.state.messages = nextArr.slice();

api.reconcileMessagesDomIncrementally(prevArr, hqChat, nextArr, hqChat);

const rowsAfter = api.els.messagesList.querySelectorAll(":scope > .msg-row[data-msg-id]");
const rowIds = rowsAfter.map((r) => String(r.dataset.msgId));
assert.ok(!rowIds.some((id) => id.startsWith("__opt_")), "Stale __opt_* node remained in DOM: " + rowIds.join(","));
assert.equal(rowIds.filter((id) => id === "901").length, 1, "Expected exactly 1 row for id=901");
const row901 = rowsAfter.find((r) => String(r.dataset.msgId) === "901");
assert.equal(row901.dataset.clientMsgId, "cm_1_xyz99");
assert.ok(row901.innerHTML.includes("Админ"), "Author name missing on reconciled card");

// Also verify findMatchingOptimisticUserIdx matches by client_msg_id first even with whitespace diff
assert.equal(api.findMatchingOptimisticUserIdx([optMsg], serverUserMsg), 0);

// Also verify applyLiveChatEventToCurrentState purges leftover __opt_ when server msg already exists
const optDuplicate = {
  id: "__opt_2",
  chat_id: hqChat.id,
  role: "user",
  content: "Отчёт по пакету v195",
  author_name: "Админ",
  usage: { client_msg_id: "cm_1_xyz99" },
  _optimistic: true,
};
api.state.messages.push(optDuplicate);
api.els.messagesList.appendChild(api.buildMessageDom(optDuplicate));
api.applyLiveChatEventToCurrentState({ type: "user_message", chat_id: hqChat.id, message: serverUserMsg });
assert.ok(!api.state.messages.some((m) => m._optimistic), "Lingering _optimistic not removed from state.messages");
assert.ok(
  !api.els.messagesList.querySelectorAll(":scope > .msg-row[data-msg-id]").some((r) => String(r.dataset.msgId).startsWith("__opt_")),
  "Lingering __opt_ row not removed from DOM"
);

// Also verify send_dedup_ack removes optimistic card from active chat & tabViewCache
const optDedup = {
  id: "__opt_3",
  chat_id: hqChat.id,
  role: "user",
  content: "Повторная отправка",
  usage: { client_msg_id: "cm_dedup_77" },
  _optimistic: true,
};
api.state.messages.push(optDedup);
api.els.messagesList.appendChild(api.buildMessageDom(optDedup));
api.tabViewCache.set("bg-chat-1", {
  chat: { id: "bg-chat-1" },
  messages: [{ id: "__opt_bg", role: "user", content: "BG", usage: { client_msg_id: "cm_bg_88" }, _optimistic: true }],
  domNeedsReconcile: false,
});
api.applyLiveChatEventToCurrentState({
  type: "send_dedup_ack",
  chat_id: hqChat.id,
  client_msg_id: "cm_dedup_77",
  reason: "duplicate",
});
api.applyLiveChatEventToCachedTab("bg-chat-1", {
  type: "send_dedup_ack",
  chat_id: "bg-chat-1",
  client_msg_id: "cm_bg_88",
  reason: "duplicate",
});
assert.ok(!api.state.messages.some((m) => String(m.id) === "__opt_3"));
assert.ok(!api.els.messagesList.querySelectorAll(":scope > .msg-row[data-msg-id]").some((r) => String(r.dataset.msgId) === "__opt_3"));
assert.equal(api.tabViewCache.get("bg-chat-1").messages.length, 0);
assert.equal(api.tabViewCache.get("bg-chat-1").domNeedsReconcile, true);

console.log("TEST_01_OK");
"""
    )
    assert "TEST_01_OK" in out


def test_02_ws_client_msg_id_dedup_and_ack(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_minimal_turn_helpers(monkeypatch)
    admin_user = {"id": "admin", "username": "admin", "role": "admin", "is_active": True}
    chat = _run(
        database.create_chat(
            owner_id="admin", kind="chat", title="Dedup Test", model="gemini-4-argon-low"
        )
    )
    chat_id = chat["id"]

    async def fake_stream(**_kwargs):
        yield {"type": "text_delta", "delta": "Принято.", "seq": 1}
        yield {
            "type": "done",
            "content": "Принято.",
            "thinking": "",
            "tool_calls": [],
            "usage": {},
        }

    monkeypatch.setattr(main, "stream_agy_turn", fake_stream)
    monkeypatch.setattr(auth, "authenticate_ws_user", AsyncMock(return_value=admin_user))

    class FakeWS:
        def __init__(self, payloads: list[dict[str, Any]]) -> None:
            self._payloads = list(payloads)
            self.sent: list[dict[str, Any]] = []

        async def accept(self) -> None:
            pass

        async def receive_json(self) -> dict[str, Any]:
            if self._payloads:
                return self._payloads.pop(0)
            await asyncio.sleep(0.15)
            raise WebSocketDisconnect()

        async def send_json(self, payload: dict[str, Any]) -> None:
            self.sent.append(payload)

        async def send_text(self, raw: str) -> None:
            self.sent.append(json.loads(raw))

        async def close(self, code: int = 1000) -> None:
            pass

    cmid = "cm_195_idempotent_key"
    req = {
        "action": "send_message",
        "chat_id": chat_id,
        "client_msg_id": cmid,
        "prompt": "Отчёт о выполнении задачи",
        "model": "gemini-4-argon-low",
        "access_mode": "read_only",
    }
    ws = FakeWS([dict(req), dict(req)])

    async def scenario() -> None:
        await main.websocket_endpoint(ws)
        pending = list(main.ACTIVE_TURN_TASKS.values())
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    _run(scenario())

    dedup_acks = [m for m in ws.sent if m.get("type") == "send_dedup_ack"]
    assert len(dedup_acks) == 1, f"Expected 1 send_dedup_ack, got {dedup_acks}"
    assert dedup_acks[0]["chat_id"] == chat_id
    assert dedup_acks[0]["client_msg_id"] == cmid
    assert dedup_acks[0]["reason"] == "duplicate"

    msgs = _run(database.get_messages(chat_id, include_thinking=False))
    user_msgs = [m for m in msgs if m["role"] == "user"]
    assert len(user_msgs) == 1, f"Duplicate user message created: {user_msgs}"
    assert (user_msgs[0].get("usage") or {}).get("client_msg_id") == cmid

    # Duplicate HQ return_uid must also emit send_dedup_ack instead of silent drop
    monkeypatch.setattr(main, "_is_duplicate_hq_return", AsyncMock(return_value=True))
    ws_hq = FakeWS(
        [
            {
                "action": "send_message",
                "chat_id": chat_id,
                "client_msg_id": "cm_195_hq_dup",
                "prompt": "Повторный возврат",
                "hq_return_source": {
                    "chat_id": "src-worker",
                    "message_id": 42,
                    "return_uid": "hqr_already_sent",
                },
            }
        ]
    )
    _run(main.websocket_endpoint(ws_hq))
    hq_acks = [m for m in ws_hq.sent if m.get("type") == "send_dedup_ack"]
    assert len(hq_acks) == 1
    assert hq_acks[0]["client_msg_id"] == "cm_195_hq_dup"
    assert hq_acks[0]["reason"] == "duplicate"


def test_03_handoff_chip_compacting_vs_running_and_refresh() -> None:
    out = _run_node_vm_script(
        r"""
const hqChat = { id: "hq-1", kind: "project", project_name: "Demo", title: "ШТАБ", access_mode: "read_only" };
const workerChat = { id: "worker-1", kind: "project", project_name: "Demo", title: "Ядро", access_mode: "full_access", is_generating: false, is_compacting: false };

api.state.activeChatId = hqChat.id;
api.state.activeChat = hqChat;
api.state.chats = [hqChat, workerChat];

const specMsg = {
  id: 501,
  chat_id: hqChat.id,
  role: "assistant",
  status: "done",
  content: "Утверждённое ТЗ пакета v195.",
  usage: {
    code_handoffs: [
      { target_chat_id: "worker-1", target_title: "Ядро", target_icon: "🚀", access_mode: "full_access", send_count: 1 },
    ],
  },
};
api.state.messages = [specMsg];
api.state.handoffTargetOutcomes.set("worker-1", { status: "done", ts: Date.now(), seenOnChip: false });

// Put a DOM row containing .msg-code-handoffs box in els.messagesList
const rowEl = document.createElement("div");
rowEl.className = "msg-row assistant";
rowEl.dataset.msgId = "501";
const cardEl = document.createElement("div");
cardEl.className = "assistant-card";
const boxEl = document.createElement("div");
boxEl.className = "msg-code-handoffs";
boxEl.innerHTML = api.buildMessageCodeHandoffsInnerHtml(specMsg.usage.code_handoffs);
cardEl.appendChild(boxEl);
rowEl.appendChild(cardEl);
api.els.messagesList.replaceChildren(rowEl);

// Also place an inactive HQ tab in tabViewCache referencing worker-1
api.tabViewCache.set("hq-other", {
  chat: { id: "hq-other", title: "ШТАБ-2" },
  messages: [{
    id: 601,
    role: "assistant",
    status: "done",
    content: "ТЗ 2",
    usage: { code_handoffs: [{ target_chat_id: "worker-1", target_title: "Ядро" }] },
  }],
  domNeedsReconcile: false,
});

// 1) Compaction starts in worker-1 -> chip MUST show "Сжатие…" (is-compacting), NOT "Выполняется" (is-running)
api.handleWsEvent({ type: "chat_compacting", chat_id: "worker-1", active: true });
assert.ok(boxEl.innerHTML.includes("is-compacting"), "Expected is-compacting class: " + boxEl.innerHTML);
assert.ok(boxEl.innerHTML.includes("Сжатие…"), "Expected 'Сжатие…' label: " + boxEl.innerHTML);
assert.ok(!boxEl.innerHTML.includes("Выполняется"), "Must not show 'Выполняется' during compaction: " + boxEl.innerHTML);
assert.equal(api.tabViewCache.get("hq-other").domNeedsReconcile, true);

// 2) Compaction finishes -> chip MUST refresh automatically back to final outcome ("Выполнена")
api.tabViewCache.get("hq-other").domNeedsReconcile = false;
api.handleWsEvent({ type: "chat_compacting", chat_id: "worker-1", active: false });
assert.ok(!boxEl.innerHTML.includes("is-compacting"), "Stale is-compacting remained after compacting=false: " + boxEl.innerHTML);
assert.ok(boxEl.innerHTML.includes("Выполнена"), "Expected 'Выполнена' outcome after compaction end: " + boxEl.innerHTML);
assert.equal(api.tabViewCache.get("hq-other").domNeedsReconcile, true);

// 3) chat_compacted also clears compacting and refreshes chips
api.handleWsEvent({ type: "chat_compacting", chat_id: "worker-1", active: true });
assert.ok(boxEl.innerHTML.includes("Сжатие…"));
api.handleWsEvent({
  type: "chat_compacted",
  chat_id: "worker-1",
  chat: Object.assign({}, workerChat, { is_compacting: false }),
});
assert.ok(!boxEl.innerHTML.includes("Сжатие…"), "chat_compacted failed to clear Сжатие…");
assert.ok(boxEl.innerHTML.includes("Выполнена"), "chat_compacted failed to restore Выполнена");

// 4) chat_updated with explicit is_generating=false after >=3500ms clears stuck generating flag
api.state.generatingChats.add("worker-1");
api.state.localGenStartedAt.set("worker-1", Date.now() - 5000);
api.state.lastStreamEventAt.delete("worker-1");
api.handleWsEvent({
  type: "chat_updated",
  chat: Object.assign({}, workerChat, { is_generating: false }),
});
assert.ok(!api.state.generatingChats.has("worker-1"), "Stuck generatingChats flag was not cleared by chat_updated");

console.log("TEST_03_OK");
"""
    )
    assert "TEST_03_OK" in out


def test_04_text_delta_coalescing_and_base_len_watermark(
    isolated_hub: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _patch_minimal_turn_helpers(monkeypatch)
    monkeypatch.setattr(main, "_TEXT_DELTA_COALESCE_INTERVAL_SEC", 0.25)
    monkeypatch.setattr(main, "_TEXT_DELTA_COALESCE_MAX_CHARS", 1024)
    admin_user = {"id": "admin", "username": "admin", "role": "admin", "is_active": True}
    chat = _run(
        database.create_chat(
            owner_id="admin", kind="chat", title="Coalesce Guard", model="gemini-4-argon-low"
        )
    )
    chat_id = chat["id"]

    part_a = [f"A{i}|" for i in range(15)]
    part_b = [f"B{i}|" for i in range(6)]
    expected_full = "".join(part_a) + "".join(part_b)

    async def fake_stream(**_kwargs):
        seq = 0
        for chunk in part_a:
            seq += 1
            yield {"type": "text_delta", "delta": chunk, "seq": seq}
        seq += 1
        yield {"type": "tool_step", "step": {"id": "t1", "name": "read_file", "status": "done"}, "seq": seq}
        for chunk in part_b:
            seq += 1
            yield {"type": "text_delta", "delta": chunk, "seq": seq}
        yield {
            "type": "done",
            "content": expected_full,
            "thinking": "",
            "tool_calls": [{"id": "t1", "name": "read_file", "status": "done"}],
            "usage": {},
        }

    monkeypatch.setattr(main, "stream_agy_turn", fake_stream)
    sent_events: list[dict[str, Any]] = []

    async def capture(_chat, payload, shared_member_ids=None):
        sent_events.append(payload)

    monkeypatch.setattr(main.ws_manager, "broadcast_for_chat", capture)

    _run(
        main._run_turn_task_inner_body(
            chat_id=chat_id,
            prompt="Стриминг пачками",
            attachments=[],
            override_model="gemini-4-argon-low",
            override_access_mode="read_only",
            trigger_user=admin_user,
        )
    )

    text_events = [e for e in sent_events if e.get("type") == "text_delta"]
    # 21 rapid tiny chunks must coalesce dramatically (first immediate + flush before tool + flush before done = 3)
    assert len(text_events) <= 5, f"Expected coalesced frames <= 5, got {len(text_events)}"
    assert text_events[0]["delta"] == "A0|"
    assert text_events[0]["base_len"] == 0

    idx_tool = next(i for i, e in enumerate(sent_events) if e.get("type") == "tool_step")
    idx_done = next(i for i, e in enumerate(sent_events) if e.get("type") == "turn_done")
    before_tool_text = "".join(e["delta"] for e in sent_events[:idx_tool] if e.get("type") == "text_delta")
    between_tool_done_text = "".join(
        e["delta"] for e in sent_events[idx_tool:idx_done] if e.get("type") == "text_delta"
    )
    assert before_tool_text == "".join(part_a)
    assert between_tool_done_text == "".join(part_b)

    # Verify running base_len watermark integrity across all emitted frames
    cursor = 0
    for ev in text_events:
        assert ev["base_len"] == cursor
        cursor += len(ev["delta"])
    assert cursor == len(expected_full)

    # Verify ConnectionManager single-serializes via send_text when supported
    cm = main.ConnectionManager(send_timeout_sec=1.0)
    raw_received_a: list[str] = []
    raw_received_b: list[str] = []

    class TextSocket:
        def __init__(self, sink: list[str]) -> None:
            self._sink = sink

        async def accept(self) -> None:
            pass

        async def send_text(self, raw: str) -> None:
            self._sink.append(raw)

        async def close(self, code: int = 1000) -> None:
            pass

    async def check_single_serialize() -> None:
        await cm.connect(TextSocket(raw_received_a), {"id": "admin", "role": "admin"})
        await cm.connect(TextSocket(raw_received_b), {"id": "admin", "role": "admin"})
        await cm.broadcast_for_chat(
            {"id": chat_id, "owner_id": "admin", "kind": "chat"},
            {"type": "text_delta", "chat_id": chat_id, "delta": "Привет", "base_len": 0, "seq": 1},
        )

    _run(check_single_serialize())
    assert len(raw_received_a) == 1 and raw_received_a == raw_received_b
    assert json.loads(raw_received_a[0])["delta"] == "Привет"

    # Frontend Node VM check: HTTP snapshot overlap with coalesced base_len produces zero duplicate chars
    out = _run_node_vm_script(
        r"""
api.state.activeChatId = "c-wm";
api.state.activeChat = { id: "c-wm", kind: "chat", title: "WM" };
const curMsg = { id: 10, role: "assistant", status: "streaming", content: "Hello wor", _streamSeq: 2 };
api.state.messages = [curMsg];
api.applyLiveChatEventToCurrentState(
  { type: "text_delta", chat_id: "c-wm", message_id: 10, delta: " world!", base_len: 5, seq: 3 },
  { skipDom: true }
);
assert.equal(curMsg.content, "Hello world!", "Active chat duplicated overlapped delta: " + curMsg.content);

// Completely covered overlap must be a no-op
api.applyLiveChatEventToCurrentState(
  { type: "text_delta", chat_id: "c-wm", message_id: 10, delta: "world!", base_len: 6, seq: 4 },
  { skipDom: true }
);
assert.equal(curMsg.content, "Hello world!");

// Cached background tab must also respect base_len
const bgMsg = { id: 20, role: "assistant", status: "streaming", content: "Привет ми", _streamSeq: 5 };
api.tabViewCache.set("c-bg", { chat: { id: "c-bg" }, messages: [bgMsg], domNeedsReconcile: false });
api.applyLiveChatEventToCachedTab("c-bg", {
  type: "text_delta",
  chat_id: "c-bg",
  message_id: 20,
  delta: " мир!",
  base_len: 6,
  seq: 6,
});
assert.equal(bgMsg.content, "Привет мир!", "Cached tab duplicated overlapped delta: " + bgMsg.content);

// Lazy describeAssistantSlot header/footer and lazy refreshChatOutline sanity
const streamAsst = { id: 30, role: "assistant", status: "streaming", model: "m1", content: "abc", usage: {} };
const hdr1 = api.describeAssistantSlot(streamAsst, "header", {});
const ftr1 = api.describeAssistantSlot(streamAsst, "footer", {});
assert.equal(typeof hdr1.html, "function");
assert.equal(typeof ftr1.html, "function");
assert.equal(ftr1.sig, "fstreaming");
streamAsst.content = "abcdef";
const hdr2 = api.describeAssistantSlot(streamAsst, "header", {});
assert.equal(hdr1.sig, hdr2.sig, "Header sig should remain stable across streaming text ticks");

// Lazy outline marks dirty when closed & unpinned, builds on openChatOutline
api.state.outline.isOpen = false;
api.state.outline.pinned = false;
api.state.messages = [
  { id: 1, role: "user", content: "Вопрос 1" },
  { id: 2, role: "assistant", content: "## Раздел A\nОтвет 1" },
  { id: 3, role: "user", content: "Вопрос 2" },
  { id: 4, role: "assistant", content: "## Раздел B\nОтвет 2" },
];
api.refreshChatOutline();
assert.equal(api.state.outline.dirty, true);
assert.equal(api.state.outline.eligible, true);
assert.equal(api.state.outline.turns.length, 0);
api.openChatOutline();
assert.equal(api.state.outline.dirty, false);
assert.equal(api.state.outline.turns.length, 2);

console.log("TEST_04_OK");
"""
    )
    assert "TEST_04_OK" in out


def test_05_sqlite_has_thinking_diff_checkpoint_and_project_memories_projection(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_path = tmp_path / "data" / "legacy_v195.db"
    db_path.parent.mkdir(parents=True, exist_ok=True)
    users_dir = tmp_path / "users"
    shared_dir = tmp_path / "shared_projects"
    monkeypatch.setattr(config, "DATA_DIR", tmp_path / "data")
    monkeypatch.setattr(config, "DB_PATH", db_path)
    monkeypatch.setattr(config, "USERS_DIR", users_dir)
    monkeypatch.setattr(config, "SHARED_PROJECTS_DIR", shared_dir)
    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(database, "USERS_DIR", users_dir)
    monkeypatch.setattr(database, "SHARED_PROJECTS_DIR", shared_dir)

    _run(database.close_db_pool())
    database._reset_usage_ledger_cache()
    database.invalidate_user_cache()
    database.invalidate_chat_list_cache()

    try:
        # 1) Initialize schema, then replace `messages` with a pre-v195 table WITHOUT `has_thinking`
        _run(database.init_db())
        _run(database.close_db_pool())
        raw = sqlite3.connect(str(db_path))
        try:
            raw.executescript(
                """
                PRAGMA foreign_keys=OFF;
                DROP TABLE messages;
                CREATE TABLE messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    chat_id TEXT NOT NULL,
                    user_id TEXT NOT NULL DEFAULT 'admin',
                    role TEXT NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    thinking TEXT NOT NULL DEFAULT '',
                    tool_calls_json TEXT NOT NULL DEFAULT '[]',
                    attachments_json TEXT NOT NULL DEFAULT '[]',
                    model TEXT NOT NULL DEFAULT '',
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    status TEXT NOT NULL DEFAULT 'done',
                    bookmarked INTEGER NOT NULL DEFAULT 0,
                    custom_title TEXT NOT NULL DEFAULT '',
                    auto_title TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL
                );
                INSERT INTO chats (id, owner_id, kind, project_name, project_path, title, model, access_mode, created_at, updated_at)
                VALUES ('legacy-c1', 'admin', 'chat', '', '', 'Legacy', 'gemini-4-argon-low', 'read_only', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z');
                INSERT INTO messages (chat_id, user_id, role, content, thinking, status, created_at)
                VALUES ('legacy-c1', 'admin', 'assistant', 'С мыслями', 'Длинное рассуждение', 'done', '2026-01-01T00:00:01Z');
                INSERT INTO messages (chat_id, user_id, role, content, thinking, status, created_at)
                VALUES ('legacy-c1', 'admin', 'assistant', 'Без мыслей', '   ', 'done', '2026-01-01T00:00:02Z');
                PRAGMA foreign_keys=ON;
                """
            )
            raw.commit()
        finally:
            raw.close()

        # Run init_db() migration + backfill
        _run(database.init_db())
        msgs_light = _run(database.get_messages("legacy-c1", include_thinking=False))
        assert len(msgs_light) == 2
        assert msgs_light[0]["has_thinking"] is True
        assert msgs_light[0]["thinking"] == ""
        assert msgs_light[1]["has_thinking"] is False
        assert msgs_light[1]["thinking"] == ""

        # Verify add_message & update_message maintain `has_thinking`
        chat2 = _run(database.create_chat(title="Live HasThinking", model="gemini-4-argon-low"))
        m_add = _run(
            database.add_message(
                chat2["id"], role="assistant", content="Ответ", thinking="Мысль 1", status="done"
            )
        )
        assert m_add["has_thinking"] is True
        fetched = _run(database.get_messages(chat2["id"], include_thinking=False))
        assert fetched[0]["has_thinking"] is True and fetched[0]["thinking"] == ""

        _run(database.update_message(m_add["id"], thinking=""))
        fetched_cleared = _run(database.get_messages(chat2["id"], include_thinking=False))
        assert fetched_cleared[0]["has_thinking"] is False

        # 2) Differential checkpoint_streaming_message must NOT overwrite untouched columns
        m_stream = _run(
            database.add_message(
                chat2["id"],
                role="assistant",
                content="Начало",
                thinking="Сохранённые мысли",
                tool_calls=[{"step_index": 1, "name": "read_file", "state": "DONE"}],
                status="streaming",
            )
        )
        # Empty call returns False without transaction
        assert _run(database.checkpoint_streaming_message(m_stream["id"])) is False

        # Content-only update must preserve thinking, has_thinking, and tool_calls
        assert _run(database.checkpoint_streaming_message(m_stream["id"], content="Начало + продолжение")) is True
        after_content_only = _run(database.get_message_by_id(chat2["id"], m_stream["id"], include_thinking=True))
        assert after_content_only is not None
        assert after_content_only["content"] == "Начало + продолжение"
        assert after_content_only["thinking"] == "Сохранённые мысли"
        assert after_content_only["has_thinking"] is True
        assert len(after_content_only["tool_calls"]) == 1
        assert after_content_only["tool_calls"][0]["name"] == "read_file"

        # 3) Projection get_project_memories_summary_map matches full get_project_memory
        sk_full = database.build_project_memory_scope_key("ProjAlpha", "admin", is_shared=False)
        sk_bad = database.build_project_memory_scope_key("ProjBadJson", "admin", is_shared=False)
        sk_cap = database.build_project_memory_scope_key("ProjCap", "admin", is_shared=False)

        _run(
            database.save_project_memory(
                sk_full,
                owner_id="admin",
                project_name="ProjAlpha",
                passport_overview="X" * 4000,
                passport_rules="Rule 1",
                extra_dirs=["D:/ExtraOne", "D:/ExtraTwo"],
            )
        )
        for idx in range(3):
            _run(
                database.append_project_changelog_entry(
                    sk_full,
                    owner_id="admin",
                    project_name="ProjAlpha",
                    entry={"summary": f"Change #{idx}", "chat_title": "Ядро"},
                )
            )
        async def _seed_edge_memories() -> None:
            async with database.connect_db() as db:
                await db.execute(
                    """
                    INSERT OR REPLACE INTO project_memories (
                        scope_key, owner_id, project_name, passport_overview,
                        changelog_json, extra_dirs_json, migrated_from_paths_json,
                        default_agent_ids_json, updated_at
                    ) VALUES (?, 'admin', 'ProjBadJson', '   ', 'not-valid-json', '[]', '[]', '[]', '2026-01-01T00:00:00Z')
                    """,
                    (sk_bad,),
                )
                many_items = json.dumps(
                    [{"summary": f"Item {i}", "ts": f"2026-01-01T00:00:{i:02d}Z"} for i in range(40)]
                )
                await db.execute(
                    """
                    INSERT OR REPLACE INTO project_memories (
                        scope_key, owner_id, project_name, passport_overview,
                        changelog_json, extra_dirs_json, migrated_from_paths_json,
                        default_agent_ids_json, updated_at
                    ) VALUES (?, 'admin', 'ProjCap', 'Overview', ?, '[]', '[]', '[]', '2026-01-02T00:00:00Z')
                    """,
                    (sk_cap, many_items),
                )
                await db.commit()

        _run(_seed_edge_memories())

        summary_map = _run(database.get_project_memories_summary_map([sk_full, sk_bad, sk_cap]))
        full_alpha = _run(database.get_project_memory(sk_full, project_name="ProjAlpha", owner_id="admin"))
        assert summary_map[sk_full]["has_passport"] is True
        assert summary_map[sk_full]["changelog_count"] == full_alpha["changelog_count"] == 3
        assert summary_map[sk_full]["extra_dirs"] == full_alpha["extra_dirs"]
        assert summary_map[sk_full]["extra_dirs_count"] == 2
        assert summary_map[sk_full]["default_agent_ids"] == full_alpha["default_agent_ids"]
        assert summary_map[sk_bad]["has_passport"] is False
        assert summary_map[sk_bad]["changelog_count"] == 0
        assert summary_map[sk_cap]["has_passport"] is True
        assert summary_map[sk_cap]["changelog_count"] == database.MAX_PROJECT_CHANGELOG_ITEMS

        # 4) DB pool constants + Windows-safe rotating log handler + CSS !important / PWA v195 sync
        assert database._DB_POOL_MAX_SIZE == 6
        assert database._DB_POOL_ACQUIRE_TIMEOUT_SEC == 0.5

        log_path = tmp_path / "test_rotate.log"
        handler = run_server._WindowsSafeRotatingFileHandler(
            log_path, maxBytes=10, backupCount=2, encoding="utf-8"
        )
        try:
            monkeypatch.setattr(
                run_server.RotatingFileHandler,
                "doRollover",
                lambda _self: (_ for _ in ()).throw(PermissionError(13, "WinError 32 locked")),
            )
            handler.doRollover()  # Must not raise
            assert handler.stream is not None
        finally:
            handler.close()

        styles_txt = (STATIC / "styles.css").read_text(encoding="utf-8")
        ui_sys_txt = (STATIC / "ui-system.css").read_text(encoding="utf-8")
        assert len(re.findall(r"!important", styles_txt)) <= 97
        assert len(re.findall(r"!important", ui_sys_txt)) <= 1
        assert ".mch-state-pill.is-compacting" in ui_sys_txt
        assert "transform: translateX(-100%)" in ui_sys_txt

        sw_txt = (STATIC / "sw.js").read_text(encoding="utf-8")
        html_txt = (STATIC / "index.html").read_text(encoding="utf-8")
        assert 'CACHE_NAME = "agy-hub-v195"' in sw_txt
        assert "/static/app.js?v=195" in sw_txt
        assert "/static/app.js?v=195" in html_txt
        assert "/static/styles.css?v=195" in html_txt
    finally:
        _run(database.close_db_pool())
        database._reset_usage_ledger_cache()
        database.invalidate_user_cache()
        database.invalidate_chat_list_cache()
