"""
Isolated verification suite for v180:
1. Exact HQ return sender routing (`findTargetHqChatForReturn(execChat, targetMsg, messagesList)`):
   - Walks upward from `targetMsg` to the nearest preceding incoming task/forward envelope (`handoff_meta`,
     legacy `Реализуй утверждённый план из диалога «...»`, or `<FORWARDED_MESSAGES source="...">`),
     ignoring `hq_report` envelopes and manual follow-up turns.
   - Stops at the nearest incoming envelope when its author tab is deleted so deleted branches fall back
     cleanly to the project's HQ tab instead of jumping to an unrelated older branch.
   - Supports returning to a regular chat (`kind: "chat"`) that exported a task into the project.
   - Uses `getSourceChatIdsForHandoffTarget` sorted by max `sent_at` descending ONLY when `effectiveMessages` is empty.
2. Dynamic return button label (`↩ Автору ТЗ` vs `↩ В Штаб`), staged/sent states, exact target tab `title`,
   and hiding `↩+🗄` (`data-return-archive-source="1"`) on pinned worker tabs (`pinned: true`) while keeping it
   on temporary unpinned branches (`pinned: false`).
3. Static cache v180 sync (`sw.js` & `index.html`), UTF-8 without BOM, `node --check`, and live `data/hub.db` guard.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any

os.environ.setdefault("CUDA_VISIBLE_DEVICES", "")
os.environ.setdefault("ORT_DISABLE_ALL_GPU", "1")

ROOT_DIR = Path(__file__).resolve().parent.parent
LIVE_HUB_DB = ROOT_DIR / "data" / "hub.db"


def _stat_snapshot(p: Path) -> tuple[bool, int, int]:
    if not p.exists():
        return (False, 0, 0)
    st = p.stat()
    return (True, st.st_mtime_ns, st.st_size)


def _subprocess_hidden_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}
    return {}


class HqReturnSenderRoutingV180Tests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._live_db_before = _stat_snapshot(LIVE_HUB_DB)

    def tearDown(self) -> None:
        if os.environ.get("HUB_ALLOW_EXTERNAL_LIVE_DB_ACTIVITY") == "1":
            return
        self.assertEqual(
            _stat_snapshot(LIVE_HUB_DB),
            self._live_db_before,
            "Live data/hub.db must remain byte-for-byte untouched!",
        )

    def test_01_static_v180_sync_utf8_and_node_check(self) -> None:
        for rel in (
            "app/static/app.js",
            "app/static/index.html",
            "app/static/sw.js",
            "tests/test_hq_return_sender_routing_v180.py",
        ):
            raw = (ROOT_DIR / rel).read_bytes()
            self.assertFalse(raw.startswith(b"\xef\xbb\xbf"), f"{rel} must not have UTF-8 BOM")
            raw.decode("utf-8")

        sw_text = (ROOT_DIR / "app" / "static" / "sw.js").read_text(encoding="utf-8")
        html_text = (ROOT_DIR / "app" / "static" / "index.html").read_text(encoding="utf-8")

        m_sw_cache = re.search(r'CACHE_NAME\s*=\s*"agy-hub-v(\d+)"', sw_text)
        m_sw_css = re.search(r"/static/styles\.css\?v=(\d+)", sw_text)
        m_sw_sys = re.search(r"/static/ui-system\.css\?v=(\d+)", sw_text)
        m_sw_shell = re.search(r"/static/ui-shell\.js\?v=(\d+)", sw_text)
        m_sw_js = re.search(r"/static/app\.js\?v=(\d+)", sw_text)
        m_html_css = re.search(r"/static/styles\.css\?v=(\d+)", html_text)
        m_html_sys = re.search(r"/static/ui-system\.css\?v=(\d+)", html_text)
        m_html_shell = re.search(r"/static/ui-shell\.js\?v=(\d+)", html_text)
        m_html_js = re.search(r"/static/app\.js\?v=(\d+)", html_text)

        matches = (
            m_sw_cache,
            m_sw_css,
            m_sw_sys,
            m_sw_shell,
            m_sw_js,
            m_html_css,
            m_html_sys,
            m_html_shell,
            m_html_js,
        )
        for m in matches:
            self.assertIsNotNone(m)
            assert m is not None
            self.assertGreaterEqual(int(m.group(1)), 180)
        versions = {int(m.group(1)) for m in matches if m is not None}
        self.assertEqual(len(versions), 1, f"Static version mismatch: {versions}")

        env = {**os.environ, "CUDA_VISIBLE_DEVICES": "", "ORT_DISABLE_ALL_GPU": "1"}
        for js_rel in ("app/static/app.js", "app/static/sw.js"):
            proc = subprocess.run(
                ["node", "--check", str(ROOT_DIR / js_rel)],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=25,
                env=env,
                **_subprocess_hidden_kwargs(),
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"node --check failed on {js_rel}:\n{proc.stderr}\n{proc.stdout}",
            )

    def test_02_sender_routing_footer_labels_pinned_guard_and_handoff_sort(self) -> None:
        node_harness = r"""
const fs = require("fs");
const vm = require("vm");
const assert = require("assert");

const appJsPath = process.argv[2];
const code = fs.readFileSync(appJsPath, "utf8");

const noop = () => {};
const makeNode = (tag = "div") => {
  const node = {
    tagName: String(tag).toUpperCase(),
    id: "",
    className: "",
    textContent: "",
    innerHTML: "",
    value: "",
    disabled: false,
    hidden: false,
    style: { setProperty: noop, removeProperty: noop },
    dataset: {},
    attributes: {},
    children: [],
    parentNode: null,
    classList: {
      add(...cls) {
        const set = new Set(String(node.className || "").split(/\s+/).filter(Boolean));
        cls.forEach((c) => set.add(c));
        node.className = Array.from(set).join(" ");
      },
      remove(...cls) {
        const set = new Set(String(node.className || "").split(/\s+/).filter(Boolean));
        cls.forEach((c) => set.delete(c));
        node.className = Array.from(set).join(" ");
      },
      toggle(c, force) {
        const has = this.contains(c);
        const next = force === undefined ? !has : Boolean(force);
        if (next) this.add(c);
        else this.remove(c);
        return next;
      },
      contains(c) {
        return String(node.className || "").split(/\s+/).filter(Boolean).includes(c);
      },
    },
    addEventListener: noop,
    removeEventListener: noop,
    setAttribute(k, v) {
      node.attributes[k] = String(v);
    },
    getAttribute(k) {
      return Object.prototype.hasOwnProperty.call(node.attributes, k) ? node.attributes[k] : "";
    },
    appendChild(ch) {
      node.children.push(ch);
      return ch;
    },
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  return node;
};

const storageMap = new Map();
const fakeStorage = {
  getItem: (k) => (storageMap.has(k) ? storageMap.get(k) : null),
  setItem: (k, v) => storageMap.set(k, String(v)),
  removeItem: (k) => storageMap.delete(k),
};

const sandbox = {
  console,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  requestAnimationFrame: (fn) => setTimeout(fn, 0),
  cancelAnimationFrame: clearTimeout,
  Node: { ELEMENT_NODE: 1 },
  Intl,
  URL,
  URLSearchParams,
  encodeURIComponent,
  decodeURIComponent,
  Math,
  Date,
  JSON,
  Map,
  Set,
  Promise,
  RegExp,
  Array,
  Object,
  String,
  Number,
  Boolean,
  Error,
  Infinity,
  NaN,
  parseInt,
  parseFloat,
  isNaN,
  isFinite,
  performance: { now: () => Date.now() },
  CSS: { escape: (s) => String(s) },
  localStorage: fakeStorage,
  sessionStorage: fakeStorage,
  navigator: { userAgent: "NodeTest", clipboard: { writeText: async () => {} } },
  location: {
    protocol: "http:",
    host: "127.0.0.1:8765",
    hostname: "127.0.0.1",
    port: "8765",
    pathname: "/",
    search: "",
    hash: "",
    origin: "http://127.0.0.1:8765",
    href: "http://127.0.0.1:8765/",
  },
  getSelection: () => null,
  matchMedia: () => ({ matches: false, addEventListener: noop, removeEventListener: noop }),
  document: {
    getElementById: () => makeNode(),
    querySelector: () => makeNode(),
    querySelectorAll: () => [],
    createElement: (tag) => makeNode(tag),
    createDocumentFragment: () => ({ appendChild: noop }),
    addEventListener: noop,
    documentElement: { setAttribute: noop, getAttribute: () => "", style: { setProperty: noop } },
    body: makeNode("body"),
    hidden: false,
  },
  __AGY_EXPORT_ADVISOR_FOR_TESTS__: true,
  __AGY_SKIP_AUTO_INIT__: true,
};
sandbox.window = sandbox;
sandbox.globalThis = sandbox;

vm.createContext(sandbox);
vm.runInContext(code, sandbox, { filename: "app.js" });

const api = sandbox.__AGY_ADVISOR_API__;
assert.ok(api, "__AGY_ADVISOR_API__ must be exported");
assert.strictEqual(typeof api.findTargetHqChatForReturn, "function");
assert.strictEqual(typeof api.getSourceChatIdsForHandoffTarget, "function");
assert.strictEqual(typeof api.findStagedHqDraftTargetChat, "function");

// Fixtures: permanent pinned "Ядро" + "ШТАБ - Avito" + "Поможешь мне?…" + old branch + regular chat + unpinned temp branch
const hqAvito = {
  id: "hq_avito",
  title: "ШТАБ - Avito",
  kind: "project",
  project_name: "AvitoBot",
  access_mode: "read_only",
  pinned: true,
  is_archived: false,
  updated_at: "2026-11-25T10:00:00Z",
};
const helpTab = {
  id: "chat_help",
  title: "Поможешь мне?…",
  kind: "project",
  project_name: "AvitoBot",
  access_mode: "read_only",
  pinned: false,
  is_archived: false,
  updated_at: "2026-11-25T12:00:00Z",
};
const oldBranch = {
  id: "chat_old_branch",
  title: "Старый эксперимент",
  kind: "project",
  project_name: "AvitoBot",
  access_mode: "write_files",
  pinned: false,
  is_archived: false,
  updated_at: "2026-11-10T09:00:00Z",
};
const regularChat = {
  id: "reg_chat_1",
  title: "Личный мозговой штурм",
  kind: "chat",
  project_name: "",
  access_mode: "read_only",
  pinned: false,
  is_archived: false,
  updated_at: "2026-11-25T13:00:00Z",
};
const coreTab = {
  id: "core_tab",
  title: "📘 Ядро",
  kind: "project",
  project_name: "AvitoBot",
  access_mode: "full_access",
  pinned: true,
  is_archived: false,
  updated_at: "2026-11-25T14:00:00Z",
};
const tempBranch = {
  id: "temp_branch",
  title: "Временный фикс кнопки",
  kind: "project",
  project_name: "AvitoBot",
  access_mode: "write_files",
  pinned: false,
  is_archived: false,
  updated_at: "2026-11-25T14:10:00Z",
};

const msg1 = {
  id: 1,
  role: "user",
  content: "Реализуй утверждённый план из диалога «ШТАБ - Avito»:\n\nЗадача 1",
  usage: {
    handoff_meta: {
      kind: "code_spec",
      source_chat_id: "hq_avito",
      source_title: "ШТАБ - Avito",
    },
  },
};
const msg2 = {
  id: 2,
  role: "assistant",
  status: "done",
  content: "Выполнил задачу 1 для ШТАБ - Avito.",
};
const msg3 = {
  id: 3,
  role: "user",
  content: "Реализуй утверждённый план из диалога «Поможешь мне?…»:\n\nЗадача 2",
  usage: {
    handoff_meta: {
      kind: "code_spec",
      source_chat_id: "chat_help",
      source_title: "Поможешь мне?…",
    },
  },
};
const msg4 = {
  id: 4,
  role: "assistant",
  status: "done",
  content: "Выполнил задачу 2 для Поможешь мне?…",
};
const msg5 = {
  id: 5,
  role: "user",
  content: "Уточнение вручную: проверь ещё крайний случай.",
};
const msg6 = {
  id: 6,
  role: "assistant",
  status: "done",
  content: "Крайний случай тоже обработан.",
};

const coreMessages = [msg1, msg2, msg3, msg4, msg5, msg6];

api.state.chats = [hqAvito, helpTab, oldBranch, regularChat, coreTab, tempBranch];
api.state.viewingDesktopConv = null;
api.state.deletedChatIds = new Set();
api.state.chatDrafts = new Map();
api.state.msgHqReturnsMap = new Map();
api.state.msgCodeHandoffsMap = new Map();
api.state.activeChat = coreTab;
api.state.activeChatId = coreTab.id;
api.state.messages = coreMessages;

// 1. Even when msgCodeHandoffsMap has hq_avito FIRST (older) and chat_help second:
api.state.msgCodeHandoffsMap.set("hq_avito:10", [
  { target_chat_id: "core_tab", sent_at: "2026-11-25T10:05:00Z" },
]);
api.state.msgCodeHandoffsMap.set("chat_help:20", [
  { target_chat_id: "core_tab", sent_at: "2026-11-25T12:15:00Z" },
]);

assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, msg4, coreMessages)?.id,
  "chat_help",
  "msg 4 must route to Поможешь мне?… despite hq_avito being first in msgCodeHandoffsMap"
);
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, msg6, coreMessages)?.id,
  "chat_help",
  "msg 6 (manual follow-up after msg 3) must still route to Поможешь мне?…"
);
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, msg2, coreMessages)?.id,
  "hq_avito",
  "Scrolling up to older msg 2 must route to ШТАБ - Avito"
);

// 2. Also works identically when msgCodeHandoffsMap is completely empty
api.state.msgCodeHandoffsMap.clear();
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, msg4, coreMessages)?.id,
  "chat_help",
  "msg 4 must route to Поможешь мне?… even with empty msgCodeHandoffsMap"
);
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, msg6, coreMessages)?.id,
  "chat_help",
  "msg 6 must route to Поможешь мне?… even with empty msgCodeHandoffsMap"
);
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, msg2, coreMessages)?.id,
  "hq_avito",
  "msg 2 must route to ШТАБ - Avito even with empty msgCodeHandoffsMap"
);

// 3. Deleted author tab stops upward scan (does NOT jump to unrelated old branch) and cleanly falls back to HQ
const messagesWithOldBranchFirst = [
  {
    id: 101,
    role: "user",
    content: "Реализуй утверждённый план из диалога «Старый эксперимент»:\n\nДревняя задача",
    usage: {
      handoff_meta: {
        kind: "code_spec",
        source_chat_id: "chat_old_branch",
        source_title: "Старый эксперимент",
      },
    },
  },
  { id: 102, role: "assistant", status: "done", content: "Ответ на древнюю задачу" },
  msg3,
  msg4,
];
api.state.deletedChatIds.add("chat_help");
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, msg4, coreMessages)?.id,
  "hq_avito",
  "Deleting Поможешь мне?… must fall back to ШТАБ - Avito"
);
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, msg4, messagesWithOldBranchFirst)?.id,
  "hq_avito",
  "Deleting Поможешь мне?… must NOT jump back to oldBranch from msg 101; must fall back to ШТАБ - Avito"
);
api.state.deletedChatIds.delete("chat_help");

// 4. Legacy text envelopes without source_chat_id + regular chat source + ignoring hq_report envelopes
const legacySpecMsgs = [
  {
    id: 201,
    role: "user",
    content: "Реализуй утверждённый план из диалога «Поможешь мне?…»:\n\nСделай рефакторинг",
  },
  { id: 202, role: "assistant", status: "done", content: "Рефакторинг готов" },
];
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, legacySpecMsgs[1], legacySpecMsgs)?.id,
  "chat_help",
  "Legacy text spec without handoff_meta must resolve sibling chat by title"
);

const legacyFwdMsgs = [
  {
    id: 203,
    role: "user",
    content: '<FORWARDED_MESSAGES source="Поможешь мне?…" count="1">Текст</FORWARDED_MESSAGES>',
  },
  { id: 204, role: "assistant", status: "done", content: "Готово по пересылке" },
];
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, legacyFwdMsgs[1], legacyFwdMsgs)?.id,
  "chat_help",
  "Legacy <FORWARDED_MESSAGES source=...> must resolve sibling chat by title"
);

const regularSourceMsgs = [
  {
    id: 205,
    role: "user",
    content: "Реализуй утверждённый план из диалога «Личный мозговой штурм»:\n\nИдея",
    usage: {
      handoff_meta: {
        kind: "code_spec",
        source_chat_id: "reg_chat_1",
        source_title: "Личный мозговой штурм",
      },
    },
  },
  {
    id: 206,
    role: "user",
    content: "[Отчёт о выполнении из рабочей вкладки «Другой»]\nИгнорируемый hq_report",
    usage: {
      handoff_meta: {
        kind: "hq_report",
        source_chat_id: "chat_old_branch",
        source_title: "Старый эксперимент",
      },
    },
  },
  { id: 207, role: "assistant", status: "done", content: "Реализовал идею" },
];
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, regularSourceMsgs[2], regularSourceMsgs)?.id,
  "reg_chat_1",
  "Must resolve regular chat source via findChatObjectAnywhere and ignore hq_report envelopes"
);

// 5. Footer HTML on pinned "Ядро":
// 5a) Returning to "Поможешь мне?…" -> "↩ Автору ТЗ", title contains tab name, NO ↩+🗄
api.state.activeChat = coreTab;
api.state.activeChatId = coreTab.id;
api.state.messages = coreMessages;
const footerAuthorHtml = api.buildAssistantFooterInnerHtml(msg4, msg4.content, false);
assert.ok(footerAuthorHtml.includes(">↩ Автору ТЗ<"), `Expected '↩ Автору ТЗ', got: ${footerAuthorHtml}`);
assert.ok(
  footerAuthorHtml.includes("Прикрепить отчёт во вкладку «Поможешь мне?…»"),
  `Expected title with 'Поможешь мне?…', got: ${footerAuthorHtml}`
);
assert.ok(
  !footerAuthorHtml.includes('data-return-archive-source="1"'),
  "Pinned tab (Ядро) must NOT render archive-source button ↩+🗄"
);
assert.ok(
  !footerAuthorHtml.includes("msg-hq-return-group"),
  "Pinned tab (Ядро) must render standalone return button without split group"
);

// 5b) Returning from pinned "Ядро" to classic "ШТАБ - Avito" (msg 2) -> "↩ В Штаб", title has "ШТАБ - Avito", NO ↩+🗄
const footerHqPinnedHtml = api.buildAssistantFooterInnerHtml(msg2, msg2.content, false);
assert.ok(footerHqPinnedHtml.includes(">↩ В Штаб<"), `Expected '↩ В Штаб', got: ${footerHqPinnedHtml}`);
assert.ok(
  footerHqPinnedHtml.includes("Прикрепить отчёт во вкладку «ШТАБ - Avito»"),
  `Expected title with 'ШТАБ - Avito', got: ${footerHqPinnedHtml}`
);
assert.ok(
  !footerHqPinnedHtml.includes('data-return-archive-source="1"'),
  "Pinned tab must NEVER render ↩+🗄 even when returning to Штаб"
);

// 5c) Staged draft labels & findStagedHqDraftTargetChat
api.state.chatDrafts.set("chat:chat_help", {
  text: "",
  pendingHqReturns: [{ sourceChatId: "core_tab", sourceMsgId: 4, targetHqChatId: "chat_help" }],
});
assert.strictEqual(api.findStagedHqDraftTargetChat("core_tab", 4)?.id, "chat_help");
const footerStagedAuthor = api.buildAssistantFooterInnerHtml(msg4, msg4.content, false);
assert.ok(footerStagedAuthor.includes(">↪ Черновик у автора<"));
assert.ok(footerStagedAuthor.includes("Поможешь мне?…"));
api.state.chatDrafts.clear();

api.state.chatDrafts.set("chat:hq_avito", {
  text: "",
  pendingHqReturns: [{ sourceChatId: "core_tab", sourceMsgId: 2, targetHqChatId: "hq_avito" }],
});
const footerStagedHq = api.buildAssistantFooterInnerHtml(msg2, msg2.content, false);
assert.ok(footerStagedHq.includes(">↪ Черновик в Штабе<"));
assert.ok(footerStagedHq.includes("ШТАБ - Avito"));
api.state.chatDrafts.clear();

// 5d) Sent states: non-HQ ("✓ Отправлено" / "✓ Отправлено · 2") vs classic HQ ("✓ В Штабе")
api.state.msgHqReturnsMap.set("core_tab:4", [
  { target_chat_id: "chat_help", target_title: "Поможешь мне?…", sent_at: "2026-11-25T14:20:00Z" },
]);
const footerSentAuthor1 = api.buildAssistantFooterInnerHtml(msg4, msg4.content, false);
assert.ok(footerSentAuthor1.includes(">✓ Отправлено<"), `Expected '✓ Отправлено', got: ${footerSentAuthor1}`);

api.state.msgHqReturnsMap.set("core_tab:4", [
  { target_chat_id: "chat_help", target_title: "Поможешь мне?…", sent_at: "2026-11-25T14:20:00Z" },
  { target_chat_id: "reg_chat_1", target_title: "Личный мозговой штурм", sent_at: "2026-11-25T14:25:00Z" },
]);
const footerSentAuthor2 = api.buildAssistantFooterInnerHtml(msg4, msg4.content, false);
assert.ok(footerSentAuthor2.includes(">✓ Отправлено · 2<"), `Expected '✓ Отправлено · 2', got: ${footerSentAuthor2}`);

api.state.msgHqReturnsMap.set("core_tab:2", [
  { target_chat_id: "hq_avito", target_title: "ШТАБ - Avito", sent_at: "2026-11-25T11:00:00Z" },
]);
const footerSentHq = api.buildAssistantFooterInnerHtml(msg2, msg2.content, false);
assert.ok(footerSentHq.includes(">✓ В Штабе<"), `Expected '✓ В Штабе', got: ${footerSentHq}`);
api.state.msgHqReturnsMap.clear();

// 6. Unpinned temporary branch (pinned: false) returning to "ШТАБ - Avito" MUST render both `↩ В Штаб` AND `↩+🗄`
api.state.activeChat = tempBranch;
api.state.activeChatId = tempBranch.id;
api.state.messages = [msg1, msg2];
const footerTempBranch = api.buildAssistantFooterInnerHtml(msg2, msg2.content, false);
assert.ok(footerTempBranch.includes(">↩ В Штаб<"), "Unpinned branch returning to HQ must show '↩ В Штаб'");
assert.ok(footerTempBranch.includes("msg-hq-return-group"), "Unpinned branch must render split .msg-hq-return-group");
assert.ok(
  footerTempBranch.includes('data-return-archive-source="1"') && footerTempBranch.includes("↩+🗄"),
  "Unpinned branch must keep combo ↩+🗄 button"
);

// 7. getSourceChatIdsForHandoffTarget sorting by max sent_at DESC + Priority 2 fallback when effectiveMessages is empty
api.state.messages = [];
api.state.activeChat = coreTab;
api.state.activeChatId = coreTab.id;
api.state.msgCodeHandoffsMap.clear();
api.state.msgCodeHandoffsMap.set("hq_avito:1", [
  { target_chat_id: "core_tab", sent_at: "2026-11-20T10:00:00Z" },
]);
api.state.msgCodeHandoffsMap.set("chat_help:2", [
  { target_chat_id: "core_tab", sent_at: "2026-11-25T15:30:00Z" },
]);
api.state.msgCodeHandoffsMap.set("chat_old_branch:3", [
  { target_chat_id: "core_tab", sent_at: "2026-11-18T08:00:00Z" },
]);

assert.deepStrictEqual(
  api.getSourceChatIdsForHandoffTarget("core_tab"),
  ["chat_help", "hq_avito", "chat_old_branch"],
  "getSourceChatIdsForHandoffTarget must sort sources by max sent_at descending"
);
assert.strictEqual(
  api.findTargetHqChatForReturn(coreTab, null, [])?.id,
  "chat_help",
  "With empty effectiveMessages, Priority 2 must pick the freshest sent_at source"
);

// Adding a newer handoff from hq_avito must promote hq_avito to index 0 (max sent_at per source)
api.state.msgCodeHandoffsMap.set("hq_avito:9", [
  { target_chat_id: "core_tab", sent_at: "2026-11-26T00:10:00Z" },
]);
assert.deepStrictEqual(
  api.getSourceChatIdsForHandoffTarget("core_tab"),
  ["hq_avito", "chat_help", "chat_old_branch"],
  "getSourceChatIdsForHandoffTarget must rank each source by its maximum sent_at"
);

console.log("NODE_VM_V180_OK");
"""
        env = {**os.environ, "CUDA_VISIBLE_DEVICES": "", "ORT_DISABLE_ALL_GPU": "1"}
        with tempfile.TemporaryDirectory(prefix="hub_v180_test_", ignore_cleanup_errors=True) as tmp:
            harness_file = Path(tmp) / "v180_node_harness.js"
            harness_file.write_text(node_harness, encoding="utf-8")
            proc = subprocess.run(
                ["node", str(harness_file), str(ROOT_DIR / "app" / "static" / "app.js")],
                capture_output=True,
                text=True,
                encoding="utf-8",
                timeout=25,
                env=env,
                **_subprocess_hidden_kwargs(),
            )
            self.assertEqual(
                proc.returncode,
                0,
                f"Node VM v180 test failed:\n{proc.stderr}\n{proc.stdout}",
            )
            self.assertIn("NODE_VM_V180_OK", proc.stdout)


if __name__ == "__main__":
    unittest.main()
