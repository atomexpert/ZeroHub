"""Regression suite v176: project-scoped RBAC for `.env & secrets` tab (shared & personal projects),
read-only viewer enforcement, safe `.env.example` template access in `/api/media`,
in-chat `.env` / protected file link interception, and clean Pulse summary text.

Runs strictly inside temporary directories and temporary SQLite fixtures — never touches live
`data/hub.db`, `users/`, `shared_projects/`, real `.env` files, or network endpoints.
"""
from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import pytest

_TESTS_DIR = Path(__file__).resolve().parent
ROOT_DIR = _TESTS_DIR.parent
for _p in (str(ROOT_DIR), str(_TESTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from test_frontend_contracts import STATIC, ShellParser, run_node
from test_ui_workspace_minimal_v142 import run_workspace_chromium


async def _asgi_request_raw(
    app: Any,
    method: str,
    url: str,
    *,
    cookie_header: str = "",
    json_body: Any = None,
) -> tuple[int, dict[str, str], bytes]:
    parsed = urlsplit(url)
    raw_body = json.dumps(json_body).encode("utf-8") if json_body is not None else b""
    headers: list[tuple[bytes, bytes]] = [(b"host", b"testserver")]
    if cookie_header:
        headers.append((b"cookie", cookie_header.encode("utf-8")))
    if json_body is not None:
        headers.append((b"content-type", b"application/json"))
        headers.append((b"content-length", str(len(raw_body)).encode("ascii")))

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method.upper(),
        "scheme": "http",
        "path": parsed.path,
        "raw_path": parsed.path.encode("utf-8"),
        "query_string": parsed.query.encode("utf-8"),
        "headers": headers,
        "client": ("127.0.0.1", 51476),
        "server": ("testserver", 80),
    }

    sent_request = False
    response_done = asyncio.Event()
    status_code = 500
    resp_headers: dict[str, str] = {}
    body_chunks: list[bytes] = []

    async def receive() -> dict[str, Any]:
        nonlocal sent_request
        if not sent_request:
            sent_request = True
            return {"type": "http.request", "body": raw_body, "more_body": False}
        await response_done.wait()
        return {"type": "http.disconnect"}

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code
        if message["type"] == "http.response.start":
            status_code = int(message["status"])
            for k, v in message.get("headers") or []:
                resp_headers[k.decode("latin-1").lower()] = v.decode("latin-1")
        elif message["type"] == "http.response.body":
            body_chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                response_done.set()

    await app(scope, receive, send)
    return status_code, resp_headers, b"".join(body_chunks)


async def _asgi_json(
    app: Any,
    method: str,
    url: str,
    *,
    cookie_header: str = "",
    json_body: Any = None,
) -> tuple[int, dict[str, Any]]:
    status, _, raw = await _asgi_request_raw(
        app, method, url, cookie_header=cookie_header, json_body=json_body
    )
    text = raw.decode("utf-8", errors="replace")
    return status, (json.loads(text) if text.strip() else {})


# ---------------------------------------------------------------------------
# 1. Backend RBAC for Shared & Personal `.env` + `/api/media` Template Policy
# ---------------------------------------------------------------------------


def test_shared_project_env_rbac_and_media_v176(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from app import auth, config, database, gdrive_service, main

    fake_hub_dir = tmp_path / "FakeHubRoot"
    fake_hub_dir.mkdir()
    (fake_hub_dir / ".env").write_text(
        "HUB_SECRET_KEY=top_secret_master_v176\nHUB_PORT=8765\n",
        encoding="utf-8",
    )

    data_dir = tmp_path / "data"
    data_dir.mkdir()
    temp_db = data_dir / "hub_v176.db"
    users_dir = tmp_path / "users"
    users_dir.mkdir()
    shared_dir = tmp_path / "shared_projects"
    shared_dir.mkdir()
    projects_root = tmp_path / "projects_root"
    projects_root.mkdir()
    sandbox_dir = tmp_path / "chat_sandbox"
    sandbox_dir.mkdir()

    monkeypatch.setattr(config, "BASE_DIR", fake_hub_dir)
    monkeypatch.setattr(config, "DATA_DIR", data_dir)
    monkeypatch.setattr(config, "DB_PATH", temp_db)
    monkeypatch.setattr(database, "DB_PATH", temp_db)
    monkeypatch.setattr(config, "USERS_DIR", users_dir)
    monkeypatch.setattr(config, "SHARED_PROJECTS_DIR", shared_dir)
    monkeypatch.setattr(config, "PROJECTS_ROOT", projects_root)
    monkeypatch.setattr(config, "CHAT_SANDBOX_DIR", sandbox_dir)

    notify_calls: list[tuple[str, str]] = []
    monkeypatch.setattr(
        gdrive_service,
        "notify_gdrive_change",
        lambda uid, reason="": notify_calls.append((str(uid), str(reason))),
    )

    async def _run() -> None:
        await database.close_db_pool()
        try:
            await database.init_db()
            # Enable admin encrypted env vault flag to verify shared projects reflect admin vault status
            await database.save_gdrive_config(
                "admin",
                tokens={"access_token": "fake_tok"},
                include_env_vault=True,
                is_enabled=True,
            )

            friend = await database.create_user(
                username="friend_dev",
                password="Password123!",
                display_name="Friend Dev",
                max_access_mode="write_files",
            )
            viewer = await database.create_user(
                username="friend_ro",
                password="Password123!",
                display_name="Friend RO",
                max_access_mode="read_only",
            )
            stranger = await database.create_user(
                username="stranger_dev",
                password="Password123!",
                display_name="Stranger",
                max_access_mode="write_files",
            )

            await database.create_shared_project(
                name="F-Test",
                description="Shared test project",
                execution_mode="docker",
                member_ids=[friend["id"], viewer["id"]],
            )
            ftest_dir = shared_dir / "F-Test"
            ftest_dir.mkdir(parents=True, exist_ok=True)
            (ftest_dir / ".env").write_text(
                "# Shared app\nBOT_TOKEN=secret_shared_123\n",
                encoding="utf-8",
            )
            (ftest_dir / ".env.local").write_text("LOCAL_FLAG=1\n", encoding="utf-8")
            (ftest_dir / ".env.example").write_text(
                "BOT_TOKEN=\nWEBHOOK_URL=\n",
                encoding="utf-8",
            )
            (ftest_dir / ".env.sample").write_text("BOT_TOKEN=\n", encoding="utf-8")
            (ftest_dir / ".env.template").write_text("BOT_TOKEN=\n", encoding="utf-8")
            (ftest_dir / "secret.pem").write_text("DUMMY_PEM_TEST_FIXTURE\n", encoding="utf-8")

            # Friend's personal project
            friend_slug = config.sanitize_user_folder_slug(friend)
            friend_proj = users_dir / friend_slug / "projects" / "MyPersonal"
            friend_proj.mkdir(parents=True, exist_ok=True)
            (friend_proj / ".env").write_text("PERSONAL_KEY=p1\n", encoding="utf-8")

            def _cookie(user: dict[str, Any]) -> str:
                tok = auth.create_user_session_token(
                    user["id"], int(user.get("session_version") or 1)
                )
                return f"{auth.COOKIE_NAME}={tok}"

            friend_cookie = _cookie(friend)
            viewer_cookie = _cookie(viewer)
            stranger_cookie = _cookie(stranger)

            # 1. Shared member with `write_files` gets 200 OK (can_edit=True, admin vault active),
            #    can PUT (triggers notify_gdrive_change("admin", ...)) and sync .env.example.
            st, data = await _asgi_json(
                main.app, "GET", "/api/projects/F-Test/env", cookie_header=friend_cookie
            )
            assert st == 200 and data["ok"] is True
            assert data["project_name"] == "F-Test"
            assert data["can_edit"] is True
            assert data["gdrive_vault_active"] is True
            assert data["entries"][0]["key"] == "BOT_TOKEN"

            notify_calls.clear()
            st_put, put_data = await _asgi_json(
                main.app,
                "PUT",
                "/api/projects/F-Test/env",
                cookie_header=friend_cookie,
                json_body={
                    "file": ".env",
                    "mode": "entries",
                    "entries": [
                        {"key": "BOT_TOKEN", "value": "secret_shared_456", "comment": "Shared app"},
                        {"key": "EXTRA_SHARED", "value": "ok_val", "comment": "Added by friend"},
                    ],
                    "ensure_gitignore": True,
                },
            )
            assert st_put == 200 and put_data["can_edit"] is True
            assert "BOT_TOKEN=secret_shared_456" in (ftest_dir / ".env").read_text(encoding="utf-8")
            assert "EXTRA_SHARED=ok_val" in (ftest_dir / ".env").read_text(encoding="utf-8")
            assert any(uid == "admin" and "project_env:F-Test" in reason for uid, reason in notify_calls)

            notify_before_sync = len(notify_calls)
            st_imp, imp_data = await _asgi_json(
                main.app,
                "POST",
                "/api/projects/F-Test/env/sync-example",
                cookie_header=friend_cookie,
                json_body={"file": ".env", "direction": "import_missing"},
            )
            assert st_imp == 200 and imp_data["can_edit"] is True
            assert imp_data["sync_result"]["added_keys"] == ["WEBHOOK_URL"]
            assert len(notify_calls) == notify_before_sync + 1
            assert notify_calls[-1][0] == "admin"

            st_exp, _ = await _asgi_json(
                main.app,
                "POST",
                "/api/projects/F-Test/env/sync-example",
                cookie_header=friend_cookie,
                json_body={"file": ".env", "direction": "export_template"},
            )
            assert st_exp == 200
            ex_text = (ftest_dir / ".env.example").read_text(encoding="utf-8")
            assert "EXTRA_SHARED=" in ex_text and "secret_shared_456" not in ex_text

            # Personal project access for owner `friend`
            st_pers, pers_data = await _asgi_json(
                main.app, "GET", "/api/projects/MyPersonal/env", cookie_header=friend_cookie
            )
            assert st_pers == 200 and pers_data["can_edit"] is True
            assert pers_data["entries"][0]["key"] == "PERSONAL_KEY"

            # 2. Shared member with `read_only` gets 200 (can_edit=False) on GET,
            #    but 403 on PUT and POST sync-example.
            st_ro_get, ro_data = await _asgi_json(
                main.app, "GET", "/api/projects/F-Test/env", cookie_header=viewer_cookie
            )
            assert st_ro_get == 200 and ro_data["can_edit"] is False

            st_ro_put, _ = await _asgi_json(
                main.app,
                "PUT",
                "/api/projects/F-Test/env",
                cookie_header=viewer_cookie,
                json_body={"file": ".env", "mode": "raw", "raw_content": "HACK=1\n"},
            )
            st_ro_sync, _ = await _asgi_json(
                main.app,
                "POST",
                "/api/projects/F-Test/env/sync-example",
                cookie_header=viewer_cookie,
                json_body={"file": ".env", "direction": "import_missing"},
            )
            assert st_ro_put == 403 and st_ro_sync == 403

            # 3. Outsider (not in member_ids) gets 404 on F-Test for all 3 methods.
            st_out_get, _ = await _asgi_json(
                main.app, "GET", "/api/projects/F-Test/env", cookie_header=stranger_cookie
            )
            st_out_put, _ = await _asgi_json(
                main.app,
                "PUT",
                "/api/projects/F-Test/env",
                cookie_header=stranger_cookie,
                json_body={"file": ".env", "mode": "raw", "raw_content": "HACK=1\n"},
            )
            st_out_sync, _ = await _asgi_json(
                main.app,
                "POST",
                "/api/projects/F-Test/env/sync-example",
                cookie_header=stranger_cookie,
                json_body={"file": ".env", "direction": "import_missing"},
            )
            assert st_out_get == 404 and st_out_put == 404 and st_out_sync == 404

            # 4. Any non-admin gets 403 on Antigravity_Hub across all 3 methods.
            for ck in (friend_cookie, viewer_cookie, stranger_cookie):
                s1, _ = await _asgi_json(
                    main.app, "GET", "/api/projects/Antigravity_Hub/env", cookie_header=ck
                )
                s2, _ = await _asgi_json(
                    main.app,
                    "PUT",
                    "/api/projects/Antigravity_Hub/env",
                    cookie_header=ck,
                    json_body={"file": ".env", "mode": "raw", "raw_content": "X=1\n"},
                )
                s3, _ = await _asgi_json(
                    main.app,
                    "POST",
                    "/api/projects/Antigravity_Hub/env/sync-example",
                    cookie_header=ck,
                    json_body={"file": ".env", "direction": "import_missing"},
                )
                assert s1 == 403 and s2 == 403 and s3 == 403

            # 5. `/api/media` allows safe templates (`.env.example`, `.env.sample`, `.env.template`),
            #    while strictly blocking live `.env`, `.env.local`, and `.pem` with 403.
            for safe_tpl in (".env.example", ".env.sample", ".env.template"):
                tpl_path = (ftest_dir / safe_tpl).as_posix()
                st_m, _, body_m = await _asgi_request_raw(
                    main.app,
                    "GET",
                    f"/api/media?path={quote(tpl_path, safe='')}",
                    cookie_header=friend_cookie,
                )
                assert st_m == 200, (safe_tpl, body_m)
                assert b"BOT_TOKEN=" in body_m

            for blocked_name in (".env", ".env.local", "secret.pem"):
                blk_path = (ftest_dir / blocked_name).as_posix()
                st_b, _, _ = await _asgi_request_raw(
                    main.app,
                    "GET",
                    f"/api/media?path={quote(blk_path, safe='')}",
                    cookie_header=friend_cookie,
                )
                assert st_b == 403, blocked_name
        finally:
            await database.close_db_pool()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Node VM: Link Classification, Interception, Read-Only Mode & Pulse Text
# ---------------------------------------------------------------------------

NODE_V176_CHECKS = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const noop = () => {};
const ids = JSON.parse(fs.readFileSync(0, "utf8"));

function createEmitter() {
  const map = new Map();
  return {
    addEventListener(type, fn) {
      if (!map.has(type)) map.set(type, []);
      map.get(type).push(fn);
    },
    dispatch(type, event = {}) {
      const evt = {
        type,
        defaultPrevented: false,
        preventDefault() { this.defaultPrevented = true; },
        stopPropagation() {},
        ...event,
      };
      for (const fn of [...(map.get(type) || [])]) fn(evt);
      return evt;
    },
  };
}

function makeElement(id = "") {
  const hiddenDefault = [
    "projectMemoryModal", "projMemTabEnvBtn", "projMemTabSettingsBtn",
    "projMemPaneEnv", "projMemPaneSettings", "projMemPaneChangelog",
    "projEnvRawWrap", "agyConfirmModal", "ctxProjEnvBtn",
  ].includes(id);
  const classes = new Set(hiddenDefault ? ["hidden"] : []);
  const attrs = new Map();
  const emitter = createEmitter();
  const el = {
    id,
    value: "",
    type: "text",
    checked: false,
    disabled: false,
    readOnly: false,
    textContent: "",
    innerHTML: "",
    dataset: {},
    children: [],
    options: [],
    style: { setProperty: noop, removeProperty: noop, getPropertyValue: () => "" },
    classList: {
      add: (...ns) => ns.forEach(n => classes.add(n)),
      remove: (...ns) => ns.forEach(n => classes.delete(n)),
      toggle: (n, force) => {
        const next = force === undefined ? !classes.has(n) : Boolean(force);
        if (next) classes.add(n); else classes.delete(n);
        return next;
      },
      contains: n => classes.has(n),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: k => attrs.get(k) ?? null,
    removeAttribute: k => attrs.delete(k),
    addEventListener: emitter.addEventListener,
    dispatchEvent: evt => emitter.dispatch(evt.type, { target: el, ...evt }),
    click: () => emitter.dispatch("click", { target: el }),
    focus: noop,
    appendChild(child) { el.children.push(child); return child; },
    remove: noop,
    replaceChildren: noop,
    closest: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  return el;
}

const nodes = new Map(ids.map(id => [id, makeElement(id)]));
const docEmitter = createEmitter();
const document = {
  documentElement: makeElement("html"),
  body: makeElement("body"),
  activeElement: null,
  getElementById: id => nodes.get(id) ?? null,
  querySelector: sel => sel.startsWith("#") ? (nodes.get(sel.slice(1)) ?? null) : null,
  querySelectorAll: () => [],
  createElement: tag => makeElement(tag),
  addEventListener: docEmitter.addEventListener,
  removeEventListener: noop,
};

const storage = () => {
  const m = new Map();
  return { getItem: k => m.get(k) ?? null, setItem: (k, v) => m.set(k, String(v)), removeItem: k => m.delete(k) };
};

const apiCalls = [];
let mockCanEdit = true;

async function mockFetch(url, options = {}) {
  const method = String(options.method || "GET").toUpperCase();
  apiCalls.push({ method, url: String(url) });
  const reply = (payload, status = 200) => ({
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => "application/json" },
    text: async () => JSON.stringify(payload),
    json: async () => payload,
  });
  if (url.includes("/memory")) {
    return reply({
      ok: true,
      memory: {
        project_name: "F-Test",
        has_passport: true,
        changelog: [
          {
            id: "cl1",
            ts: "2026-11-22T09:00:00Z",
            summary: "Починил [.env](file:///D:/Internet/Antigravity/Antigravity_Hub/shared_projects/F-Test/.env) и [config.py](/workspace/app/config.py#L12)",
            files: [".env"],
            pinned: false,
          },
        ],
      },
      parallel_runs: [],
    });
  }
  if (url.includes("/env")) {
    const parsedUrl = new URL(url, "https://hub.invalid");
    const activeFile = parsedUrl.searchParams.get("file") || ".env";
    return reply({
      ok: true,
      project_name: "F-Test",
      can_edit: mockCanEdit,
      is_self_hub: false,
      active_file: activeFile,
      available_files: [
        { path: ".env", exists: true, size_bytes: 40, gitignore_protected: true },
        { path: "services/api/.env.local", exists: true, size_bytes: 20, gitignore_protected: true },
      ],
      exists: true,
      gitignore_protected: true,
      gdrive_vault_active: true,
      entries: [
        { key: "BOT_TOKEN", value: "secret_tok_123", comment: "Shared bot", is_empty: false, locked: false },
      ],
      raw_content: "BOT_TOKEN=secret_tok_123\n",
      empty_keys_count: 0,
      example: { exists: true, path: ".env.example", missing_keys: [{ key: "NEW_KEY", comment: "" }] },
      secret_files: [],
    });
  }
  return reply({ ok: true });
}

const context = {
  __AGY_EXPORT_ADVISOR_FOR_TESTS__: true,
  __AGY_SKIP_AUTO_INIT__: true,
  document,
  fetch: mockFetch,
  localStorage: storage(),
  sessionStorage: storage(),
  location: new URL("https://hub.invalid/"),
  URL,
  URLSearchParams,
  navigator: {
    userAgent: "Mozilla/5.0",
    clipboard: { writeText: async () => {} },
  },
  innerWidth: 1440,
  innerHeight: 900,
  addEventListener: noop,
  removeEventListener: noop,
  setTimeout: fn => { fn(); return 1; },
  clearTimeout: noop,
  setInterval: noop,
  clearInterval: noop,
  requestAnimationFrame: fn => fn(),
  cancelAnimationFrame: noop,
  CSS: { supports: () => true, escape: String },
  matchMedia: () => ({ matches: false, addEventListener: noop, removeEventListener: noop }),
};
context.window = context;
const sandbox = vm.createContext(context);
vm.runInContext(fs.readFileSync("app/static/ui-shell.js", "utf8"), sandbox, { filename: "ui-shell.js" });
vm.runInContext(fs.readFileSync("app/static/app.js", "utf8"), sandbox, { filename: "app.js" });

(async () => {
  const api = context.__AGY_ADVISOR_API__;
  const plain = v => (v == null ? v : JSON.parse(JSON.stringify(v)));
  api.bindProjectEnvEvents();

  // 1. Link path classifier checks
  assert.deepEqual(plain(api.classifyProtectedMediaLink("/workspace/.env", "F-Test")), {
    kind: "env",
    basename: ".env",
    relEnvPath: ".env",
  });
  assert.deepEqual(plain(api.classifyProtectedMediaLink("/workspace/services/api/.env.local", "F-Test")), {
    kind: "env",
    basename: ".env.local",
    relEnvPath: "services/api/.env.local",
  });
  assert.deepEqual(
    plain(api.classifyProtectedMediaLink("D:/Internet/Antigravity/Antigravity_Hub/shared_projects/F-Test/services/api/.env.local", "F-Test")),
    { kind: "env", basename: ".env.local", relEnvPath: "services/api/.env.local" }
  );
  assert.equal(api.classifyProtectedMediaLink("/workspace/.env.example", "F-Test"), null);
  assert.equal(api.classifyProtectedMediaLink("/workspace/.env.sample", "F-Test"), null);
  assert.equal(api.classifyProtectedMediaLink("/workspace/.env.template", "F-Test"), null);
  assert.equal(api.classifyProtectedMediaLink("/workspace/config.py", "F-Test"), null);
  assert.equal(api.classifyProtectedMediaLink("/workspace/key.txt", "F-Test"), null);
  assert.deepEqual(plain(api.classifyProtectedMediaLink("/workspace/certs/server.pem", "F-Test")), {
    kind: "blocked",
    basename: "server.pem",
  });
  assert.deepEqual(plain(api.classifyProtectedMediaLink("/workspace/.git/config", "F-Test")), {
    kind: "blocked",
    basename: "config",
  });
  assert.deepEqual(plain(api.classifyProtectedMediaLink("/workspace/data/hub.sqlite", "F-Test")), {
    kind: "blocked",
    basename: "hub.sqlite",
  });

  // 2. Pulse summary normalizer strips raw file:// and /workspace/ links
  assert.equal(
    api.formatPulseSummaryText("Починил [.env](file:///D:/a/F-Test/.env) и [app.py](/workspace/app.py)"),
    "Починил .env и app.py"
  );

  // 3. Shared member with write_files sees env tab & edit controls, and Pulse renders clean text
  mockCanEdit = true;
  api.state.currentUser = { id: "u_friend", username: "friend", role: "user", max_access_mode: "write_files" };
  api.state.activeChat = { id: "c1", kind: "project", project_name: "F-Test", is_shared_project: true };
  assert.equal(api.canUserViewProjectEnv("F-Test"), true);
  assert.equal(api.canUserEditProjectEnv("F-Test"), true);
  assert.equal(api.canUserViewProjectEnv("Antigravity_Hub"), false);

  await api.openProjectMemoryModal("F-Test", "changelog");
  assert.equal(nodes.get("projMemTabEnvBtn").classList.contains("hidden"), false);
  const clHtml = nodes.get("projMemoryChangelogList").innerHTML;
  assert.match(clHtml, /Починил \.env и config\.py/);
  assert.doesNotMatch(clHtml, /file:\/\//);
  assert.doesNotMatch(clHtml, /\/workspace\//);
  await api.closeProjectMemoryModal({ force: true });

  // 4. Intercept clicking `.env` link in chat -> opens modal directly on `env` tab with target file
  apiCalls.length = 0;
  const envLinkEl = {
    dataset: { hubLocalPath: "/workspace/services/api/.env.local" },
    getAttribute: (k) => (k === "data-hub-local-path" ? "/workspace/services/api/.env.local" : null),
  };
  const clickEvt = {
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() {},
    target: {
      closest: (sel) => (sel === "a.hub-file-link[data-hub-local-path]" ? envLinkEl : null),
    },
  };
  const intercepted = api.handleProtectedHubFileLinkClick(clickEvt);
  assert.equal(intercepted, true);
  assert.equal(clickEvt.defaultPrevented, true);
  await new Promise(r => setImmediate(r));
  assert.equal(nodes.get("projectMemoryModal").classList.contains("hidden"), false);
  assert.equal(api.state.projectMemory.activeTab, "env");
  assert.ok(apiCalls.some(c => c.url.includes("/api/projects/F-Test/env?file=services%2Fapi%2F.env.local")));
  await api.closeProjectMemoryModal({ force: true });

  // Non-protected `.env.example` link is NOT intercepted
  const exLinkEl = {
    dataset: { hubLocalPath: "/workspace/.env.example" },
    getAttribute: () => "/workspace/.env.example",
  };
  const exEvt = {
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() {},
    target: { closest: () => exLinkEl },
  };
  assert.equal(api.handleProtectedHubFileLinkClick(exEvt), false);
  assert.equal(exEvt.defaultPrevented, false);

  // Blocked `.pem` link IS intercepted and does NOT open modal
  const pemLinkEl = {
    dataset: { hubLocalPath: "/workspace/secret.pem" },
    getAttribute: () => "/workspace/secret.pem",
  };
  const pemEvt = {
    defaultPrevented: false,
    preventDefault() { this.defaultPrevented = true; },
    stopPropagation() {},
    target: { closest: () => pemLinkEl },
  };
  assert.equal(api.handleProtectedHubFileLinkClick(pemEvt), true);
  assert.equal(pemEvt.defaultPrevented, true);
  assert.equal(nodes.get("projectMemoryModal").classList.contains("hidden"), true);

  // 5. Read-only member sees tab & copy/eye controls, but edit/delete/add/save/sync are disabled
  mockCanEdit = false;
  api.state.currentUser = { id: "u_ro", username: "viewer", role: "user", max_access_mode: "read_only" };
  await api.openProjectMemoryModal("F-Test", "env");
  assert.equal(api.state.projectMemory.activeTab, "env");
  assert.equal(nodes.get("projMemTabEnvBtn").classList.contains("hidden"), false);
  assert.equal(nodes.get("projEnvAddForm").classList.contains("hidden"), true);
  assert.equal(nodes.get("saveProjEnvBtn").disabled, true);
  assert.equal(nodes.get("projEnvImportExampleBtn").disabled, true);
  assert.equal(nodes.get("projEnvExportExampleBtn").disabled, true);
  assert.equal(nodes.get("projEnvRawTextarea").readOnly, true);
  assert.match(nodes.get("projEnvSaveStatus").textContent, /Только чтение/);

  const roRows = nodes.get("projEnvRowsList").innerHTML;
  assert.match(roRows, /readonly/);
  assert.match(roRows, /data-env-toggle-key="BOT_TOKEN"/);
  assert.match(roRows, /data-env-copy-key="BOT_TOKEN"/);
  assert.doesNotMatch(roRows, /data-env-del-key/);

  assert.equal(api.addProjectEnvDraftRow(), false);
  assert.equal(await api.saveProjectEnvFromModal(), null);
})().catch(err => {
  console.error(err);
  process.exit(1);
});
"""


def test_shared_project_env_ui_node_vm_v176() -> None:
    shell = ShellParser()
    shell.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    shell.close()
    run_node("shared-env-v176", shell.ids, script=NODE_V176_CHECKS)


# ---------------------------------------------------------------------------
# 3. Chromium Real DOM: Markdown `.env` Link Interception + Read-Only UI
# ---------------------------------------------------------------------------

CHROMIUM_V176_CHECKS = r"""
function check(ok, msg) {
  if (!ok) throw new Error(msg);
}

function runChecks(width, height) {
  return new Promise((resolve, reject) => {
    const frame = document.createElement("iframe");
    frame.style.cssText = "border:0;position:absolute;width:" + width + "px;height:" + height + "px";
    frame.onload = async () => {
      try {
        const w = frame.contentWindow;
        const d = frame.contentDocument;
        const api = w.__AGY_ADVISOR_API__;
        const get = id => d.getElementById(id);

        // Stub fetch for F-Test project memory + env
        const fetchedUrls = [];
        let roMode = false;
        w.fetch = async (url) => {
          fetchedUrls.push(String(url));
          const reply = (payload) => ({
            ok: true,
            status: 200,
            headers: { get: () => "application/json" },
            text: async () => JSON.stringify(payload),
            json: async () => payload,
          });
          if (String(url).includes("/memory")) {
            return reply({
              ok: true,
              memory: {
                project_name: "F-Test",
                has_passport: true,
                changelog: [
                  {
                    id: "c1",
                    ts: "2026-11-22T10:00:00Z",
                    summary: "Обновил [.env](file:///D:/Hub/shared_projects/F-Test/.env) для бота",
                    files: [".env"],
                  },
                ],
              },
              parallel_runs: [],
            });
          }
          if (String(url).includes("/env")) {
            return reply({
              ok: true,
              project_name: "F-Test",
              can_edit: !roMode,
              is_self_hub: false,
              active_file: ".env",
              available_files: [{ path: ".env", exists: true, size_bytes: 55, gitignore_protected: true }],
              exists: true,
              gitignore_protected: true,
              gdrive_vault_active: true,
              entries: [
                { key: "API_TOKEN", value: "super_secret_val", comment: "API key", is_empty: false, locked: false },
              ],
              raw_content: "API_TOKEN=super_secret_val\n",
              empty_keys_count: 0,
              example: { exists: true, path: ".env.example", missing_keys: [] },
              secret_files: [],
            });
          }
          return reply({ ok: true });
        };

        api.bindProjectEnvEvents();
        api.setupMarkdown();
        api.state.currentUser = { id: "u2", username: "friend", role: "user", max_access_mode: "write_files" };
        api.state.activeChat = { id: "chat_f", kind: "project", project_name: "F-Test", is_shared_project: true };

        // Bind messagesList protected click handler just like bindEvents()
        const messagesList = get("messagesList");
        messagesList.addEventListener("click", (e) => {
          api.handleProtectedHubFileLinkClick(e);
        });

        // Render Markdown with `.env`, `.env.example`, and `.pem` links
        messagesList.innerHTML = api.renderMarkdownSafe(
          "Файлы: [.env](file:///workspace/.env), [.env.example](file:///workspace/.env.example) и [key.pem](file:///workspace/key.pem)"
        );
        const envAnchor = messagesList.querySelector('a.hub-file-link[data-hub-local-path="/workspace/.env"]');
        check(Boolean(envAnchor), "Rendered .env link must have class hub-file-link and data-hub-local-path");

        const evt = new w.MouseEvent("click", { bubbles: true, cancelable: true });
        envAnchor.dispatchEvent(evt);
        check(evt.defaultPrevented === true, "Clicking .env link in chat must call preventDefault()");

        // Wait for async modal load
        await new Promise(r => setTimeout(r, 40));
        const modal = get("projectMemoryModal");
        check(!modal.classList.contains("hidden"), "Modal must open on clicking .env link");
        check(api.state.projectMemory.activeTab === "env", "Modal must open directly on env tab");
        check(!get("projMemTabEnvBtn").classList.contains("hidden"), "#projMemTabEnvBtn must be visible for shared project member");
        check(fetchedUrls.some(u => u.includes("/api/projects/F-Test/env?file=.env")), "Must fetch F-Test .env");

        // Verify Pulse summary stripped raw file:// path
        const pulseSummary = get("projMemoryChangelogList").querySelector(".proj-cl-summary");
        check(pulseSummary && pulseSummary.textContent === "Обновил .env для бота", "Unexpected pulse summary: " + (pulseSummary && pulseSummary.textContent));

        // Verify Read-Only mode in real DOM
        await api.closeProjectMemoryModal({ force: true });
        roMode = true;
        api.state.currentUser = { id: "u3", username: "viewer", role: "user", max_access_mode: "read_only" };
        await api.openProjectMemoryModal("F-Test", "env");
        check(get("projEnvAddForm").classList.contains("hidden"), "Add form must be hidden in read_only mode");
        check(get("saveProjEnvBtn").disabled === true, "Save button must be disabled in read_only mode");
        check(get("projEnvRawTextarea").readOnly === true, "Raw textarea must be readonly in read_only mode");
        const valInput = get("projEnvRowsList").querySelector('input[data-env-val-key="API_TOKEN"]');
        check(valInput && valInput.readOnly === true && valInput.type === "password", "Value input must be masked and readonly");
        check(!get("projEnvRowsList").querySelector("[data-env-del-key]"), "Delete button must be hidden in read_only mode");
        check(Boolean(get("projEnvRowsList").querySelector('[data-env-toggle-key="API_TOKEN"]')), "Eye button must remain available");
        check(Boolean(get("projEnvRowsList").querySelector('[data-env-copy-key="API_TOKEN"]')), "Copy button must remain available");

        resolve({ viewport: width + "x" + height, ok: true });
      } catch (err) {
        reject(new Error(width + "x" + height + ": " + err.message));
      } finally {
        frame.remove();
      }
    };
    frame.srcdoc = workspacePage;
    document.body.append(frame);
  });
}

(async () => {
  const result = [];
  for (const [w, h] of [[1440, 900], [390, 844]]) {
    result.push(await runChecks(w, h));
  }
  document.getElementById("report").textContent = JSON.stringify({ result });
})().catch(error => {
  document.getElementById("report").textContent = JSON.stringify({ error: error.message });
});
"""


def test_shared_project_env_modal_and_link_click_chromium_v176(tmp_path: Path) -> None:
    reports = run_workspace_chromium(
        tmp_path, CHROMIUM_V176_CHECKS, vendor_scripts=("vendor/marked.min.js",)
    )
    assert [row["viewport"] for row in reports] == ["1440x900", "390x844"]
