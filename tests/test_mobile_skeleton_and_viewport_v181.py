"""Regression suite v181: compact mobile project banners, dismissible skeleton banner,
adaptive prompt height and visualViewport lock."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from app.config import subprocess_hidden_kwargs
from test_frontend_contracts import STATIC, ShellParser, run_node
from test_ui_foundation_v141 import top_level_blocks
from test_ui_workspace_minimal_v142 import run_workspace_chromium

ROOT = Path(__file__).resolve().parents[1]


BROWSER_CHECKS = r"""
function check(ok, message) {
  if (!ok) throw new Error(message);
}

function inside(childRect, parentRect, label, tol = 0.75) {
  check(
    childRect.width > 0 &&
      childRect.height > 0 &&
      childRect.left >= parentRect.left - tol &&
      childRect.right <= parentRect.right + tol &&
      childRect.top >= parentRect.top - tol &&
      childRect.bottom <= parentRect.bottom + tol,
    label + " escaped bounds: child=" + JSON.stringify(childRect) + " parent=" + JSON.stringify(parentRect)
  );
}

function measure(width, height, isMobile) {
  return new Promise((resolve, reject) => {
    const frame = document.createElement("iframe");
    frame.style.cssText =
      "border:0;position:absolute;left:0;top:0;width:" + width + "px;height:" + height + "px";
    frame.onload = () => {
      const w = frame.contentWindow;
      const d = frame.contentDocument;
      const api = w.__AGY_ADVISOR_API__;
      const get = id => d.getElementById(id);
      const rect = el => el.getBoundingClientRect();
      let stage = width + "x" + height;
      try {
        const noAnim = d.createElement("style");
        noAnim.textContent = "*, *::before, *::after { transition: none !important; animation: none !important; }";
        d.head.appendChild(noAnim);

        api.state.currentUser = { id: "u-admin", username: "admin", role: "admin" };
        api.state.activeTab = "project";
        api.state.selectedProject = "ZeroGame";
        api.state.projects = [
          { name: "ZeroGame", is_empty_skeleton: true, extra_dirs_count: 0, is_self_hub: false },
          { name: "OtherProj", is_empty_skeleton: true, extra_dirs_count: 0, is_self_hub: false },
        ];
        api.bindEmptySkeletonBannerEvents();
        api.setupWorkspaceLayoutObservers();

        const banner = get("emptySkeletonBanner");
        const importBtn = get("skeletonImportFolderBtn");
        const extraBtn = get("skeletonExtraDirsBtn");
        const closeBtn = get("dismissSkeletonBannerBtn");
        const composerSection = get("composerSection");
        const composerBox = get("composerBox");
        const promptInput = get("promptInput");
        const messagesContainer = get("messagesContainer");
        const processesBar = get("chatActiveProcessesBar");
        const contextMeterBar = get("contextMeterBar");
        const sendBtn = get("sendBtn");
        const attachBtn = get("attachFileBtn");
        const mentionBtn = get("mentionChatBtn");
        const voiceBtn = get("voiceBtn");

        check(
          banner && importBtn && extraBtn && closeBtn && composerSection && composerBox &&
            promptInput && messagesContainer && processesBar && contextMeterBar && sendBtn,
          "Missing mandatory DOM elements"
        );

        const themeReports = [];
        for (const theme of ["dark", "light"]) {
          stage = width + "x" + height + "/" + theme;
          d.documentElement.dataset.theme = theme;
          d.documentElement.dataset.palette = "emerald";
          w.localStorage.clear();

          // 1) Compact #emptySkeletonBanner geometry & dismiss button placement
          api.state.selectedProject = "ZeroGame";
          api.syncEmptySkeletonBannerUI("ZeroGame", true);
          check(!banner.classList.contains("hidden"), "#emptySkeletonBanner must be visible for ZeroGame");

          const bannerRect = rect(banner);
          const importRect = rect(importBtn);
          const extraRect = rect(extraBtn);
          const closeRect = rect(closeBtn);

          if (isMobile) {
            check(
              bannerRect.height > 0 && bannerRect.height <= 96,
              "Mobile #emptySkeletonBanner too tall: " + bannerRect.height + "px (limit 96px)"
            );
          } else {
            check(bannerRect.height > 0 && bannerRect.height <= 96, "Desktop #emptySkeletonBanner height: " + bannerRect.height);
          }
          inside(importRect, bannerRect, "skeletonImportFolderBtn");
          inside(extraRect, bannerRect, "skeletonExtraDirsBtn");
          inside(closeRect, bannerRect, "dismissSkeletonBannerBtn");
          check(
            banner.scrollWidth <= banner.clientWidth + 1,
            "Banner horizontal overflow: " + banner.scrollWidth + " > " + banner.clientWidth
          );
          check(
            d.documentElement.scrollWidth <= w.innerWidth,
            "Document horizontal overflow with banner: " + d.documentElement.scrollWidth + " > " + w.innerWidth
          );

          // Verify other .readonly-banner instances do not inflate vertically on mobile either
          if (isMobile) {
            for (const otherId of ["dockerOfflineBanner", "desktopReadonlyBanner"]) {
              const otherEl = get(otherId);
              if (otherEl) {
                otherEl.classList.remove("hidden");
                const otherRect = rect(otherEl);
                check(
                  otherRect.height > 0 && otherRect.height <= 112,
                  "Mobile #" + otherId + " inflated vertically: " + otherRect.height + "px"
                );
                otherEl.classList.add("hidden");
              }
            }
          }

          // 2) Dismiss button hides banner, saves in localStorage, persists for ZeroGame, shows for OtherProj
          closeBtn.click();
          check(banner.classList.contains("hidden"), "Banner did not hide on #dismissSkeletonBannerBtn click");
          const storedKey = Object.keys(w.localStorage).find(k => k.startsWith("agy_hub_dismissed_skeleton_"));
          check(Boolean(storedKey), "Dismissed project key missing in localStorage");
          const storedList = JSON.parse(w.localStorage.getItem(storedKey) || "[]");
          check(storedList.includes("zerogame"), "Expected 'zerogame' in localStorage, got: " + JSON.stringify(storedList));

          api.syncEmptySkeletonBannerUI("ZeroGame", true);
          check(banner.classList.contains("hidden"), "ZeroGame banner reappeared after dismiss");

          api.state.selectedProject = "OtherProj";
          api.syncEmptySkeletonBannerUI("OtherProj", true);
          check(!banner.classList.contains("hidden"), "OtherProj banner should still be visible");

          // 3) Stress test: all header bars + banner + process bar + context bar + 12-line prompt
          get("workspaceTabbar").classList.add("has-project-mode");
          api.syncMobileHeaderToolsSlot();
          get("welcomeState").classList.add("hidden");
          composerSection.classList.remove("hidden");
          contextMeterBar.classList.remove("hidden");
          mentionBtn.classList.remove("hidden");
          processesBar.classList.remove("hidden");
          processesBar.innerHTML =
            '<span class="cap-bar-prefix">Процессы</span>' +
            '<button type="button" class="process-capsule">dev-server :5173</button>';

          promptInput.value = Array.from(
            { length: 12 },
            (_, idx) => "Строка " + (idx + 1) + ": длинный надиктованный промпт для проверки мобильной вёрстки композера"
          ).join("\n");
          api.syncMobileVisualViewport();
          api.resizePromptInput();

          const shellRect = rect(get("appShell"));
          const msgRect = rect(messagesContainer);
          const compSecRect = rect(composerSection);
          const compBoxRect = rect(composerBox);
          const sendRect = rect(sendBtn);
          const attachRect = rect(attachBtn);
          const mentionRect = rect(mentionBtn);
          const voiceRect = rect(voiceBtn);

          check(
            Math.abs(shellRect.height - height) <= 0.5,
            "appShell height mismatch: " + shellRect.height + " vs " + height
          );
          check(
            msgRect.height >= 68,
            "messagesContainer collapsed below 68px: " + msgRect.height
          );
          check(
            compSecRect.bottom <= height + 0.5,
            "composerSection escaped bottom: " + compSecRect.bottom + " > " + height
          );
          check(
            compBoxRect.bottom <= height + 0.5,
            "composerBox escaped bottom: " + compBoxRect.bottom + " > " + height
          );
          for (const [bName, bRect] of [
            ["attachFileBtn", attachRect],
            ["mentionChatBtn", mentionRect],
            ["voiceBtn", voiceRect],
            ["sendBtn", sendRect],
          ]) {
            check(
              bRect.height > 0 && bRect.top >= 0 && bRect.bottom <= compBoxRect.bottom + 0.5 && bRect.bottom <= height + 0.5,
              bName + " clipped: " + JSON.stringify(bRect) + " composerBox=" + JSON.stringify(compBoxRect) + " vh=" + height
            );
          }
          check(
            promptInput.scrollHeight > promptInput.clientHeight,
            "12-line promptInput should scroll internally"
          );
          check(
            w.getComputedStyle(promptInput).overflowY === "auto",
            "Expected promptInput overflowY=auto, got " + w.getComputedStyle(promptInput).overflowY
          );
          check(
            d.documentElement.scrollWidth <= w.innerWidth,
            "Document horizontal overflow in stress layout: " + d.documentElement.scrollWidth + " > " + w.innerWidth
          );

          themeReports.push({
            theme,
            bannerHeight: Math.round(bannerRect.height * 10) / 10,
            messagesHeight: Math.round(msgRect.height * 10) / 10,
            composerBottom: Math.round(compSecRect.bottom * 10) / 10,
            sendBottom: Math.round(sendRect.bottom * 10) / 10,
          });
        }
        resolve({ width, height, profiles: themeReports });
      } catch (error) {
        reject(new Error(stage + " " + error.message));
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
  for (const [w, h, mobile] of [
    [390, 844, true],
    [360, 640, true],
    [390, 420, true],
    [1440, 900, false],
  ]) {
    result.push(await measure(w, h, mobile));
  }
  document.getElementById("report").textContent = JSON.stringify({ result });
})().catch(error => {
  document.getElementById("report").textContent = JSON.stringify({ error: error.message });
});
"""


NODE_VM_CHECKS = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");

const ids = JSON.parse(fs.readFileSync(0, "utf8"));
const noop = () => {};

function makeEl(id = "") {
  const classes = new Set(["hidden"]);
  const listeners = new Map();
  const props = new Map();
  const el = {
    id,
    value: "",
    textContent: "",
    innerHTML: "",
    scrollTop: 0,
    scrollHeight: 280,
    offsetHeight: 120,
    clientWidth: 390,
    options: [],
    dataset: {},
    children: [],
    classList: {
      add: (...names) => names.forEach(n => classes.add(n)),
      remove: (...names) => names.forEach(n => classes.delete(n)),
      toggle: (name, force) => {
        const next = force === undefined ? !classes.has(name) : Boolean(force);
        if (next) classes.add(name);
        else classes.delete(name);
        return next;
      },
      contains: name => classes.has(name),
    },
    style: {
      height: "",
      overflowY: "",
      setProperty: (k, v) => props.set(k, String(v)),
      removeProperty: k => props.delete(k),
      getPropertyValue: k => props.get(k) || "",
    },
    addEventListener: (type, fn) => {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    dispatchEvent: ev => {
      for (const fn of listeners.get(ev.type) || []) fn(ev);
    },
    click() {
      this.dispatchEvent({ type: "click" });
    },
    setAttribute: noop,
    removeAttribute: noop,
    getAttribute: () => null,
    querySelector: () => null,
    querySelectorAll: () => [],
  };
  return el;
}

const nodes = new Map(ids.map(id => [id, makeEl(id)]));
const docEl = makeEl("html");
const bodyEl = makeEl("body");
const mainWs = makeEl("mainWorkspace");
const document = {
  documentElement: docEl,
  body: bodyEl,
  getElementById: id => nodes.get(id) ?? null,
  querySelector: sel => {
    if (sel === "main.workspace") return mainWs;
    if (sel.startsWith("#")) return nodes.get(sel.slice(1)) ?? null;
    return null;
  },
  querySelectorAll: () => [],
  createElement: () => makeEl(),
  addEventListener: noop,
};

const storeMap = new Map();
const localStorage = {
  getItem: k => (storeMap.has(k) ? storeMap.get(k) : null),
  setItem: (k, v) => storeMap.set(k, String(v)),
  removeItem: k => storeMap.delete(k),
};

const vvListeners = new Map();
const visualViewport = {
  height: 418.4,
  width: 390,
  addEventListener: (type, fn) => {
    if (!vvListeners.has(type)) vvListeners.set(type, []);
    vvListeners.get(type).push(fn);
  },
  dispatch: type => {
    for (const fn of vvListeners.get(type) || []) fn({ type });
  },
};

let scrollToCalls = 0;
const winListeners = new Map();
const context = {
  __AGY_EXPORT_ADVISOR_FOR_TESTS__: true,
  __AGY_SKIP_AUTO_INIT__: true,
  document,
  localStorage,
  sessionStorage: localStorage,
  visualViewport,
  innerWidth: 390,
  innerHeight: 844,
  scrollY: 42,
  scrollX: 0,
  scrollTo: (x, y) => {
    scrollToCalls += 1;
    context.scrollX = x;
    context.scrollY = y;
  },
  navigator: { userAgent: "Mozilla/5.0 (Linux; Android 14; Mobile)" },
  location: new URL("https://hub.invalid/"),
  URL,
  URLSearchParams,
  matchMedia: () => ({ matches: true, addEventListener: noop, removeEventListener: noop }),
  addEventListener: (type, fn) => {
    if (!winListeners.has(type)) winListeners.set(type, []);
    winListeners.get(type).push(fn);
  },
  removeEventListener: noop,
  setTimeout: noop,
  clearTimeout: noop,
  setInterval: noop,
  clearInterval: noop,
  requestAnimationFrame: noop,
  cancelAnimationFrame: noop,
};
context.window = context;

const sandbox = vm.createContext(context);
for (const name of ["ui-shell.js", "app.js"]) {
  vm.runInContext(fs.readFileSync("app/static/" + name, "utf8"), sandbox, { filename: name, timeout: 5000 });
}

const api = context.__AGY_ADVISOR_API__;
api.state.currentUser = { id: "adm-1", username: "admin", role: "admin" };
api.state.activeTab = "project";
api.state.selectedProject = "ZeroGame";
api.state.projects = [
  { name: "ZeroGame", is_empty_skeleton: true, extra_dirs_count: 0, is_self_hub: false },
  { name: "OtherProj", is_empty_skeleton: true, extra_dirs_count: 0, is_self_hub: false },
];

// 1) Visual viewport sync sets --app-visual-vh, resets scrollY/scrollTop, and clamps mobile prompt height
docEl.scrollTop = 24;
bodyEl.scrollTop = 18;
api.setupWorkspaceLayoutObservers();
assert.equal(docEl.style.getPropertyValue("--app-visual-vh"), "418px");
assert.equal(context.scrollY, 0);
assert.equal(docEl.scrollTop, 0);
assert.equal(bodyEl.scrollTop, 0);
assert.ok(scrollToCalls >= 1);
assert.equal(nodes.get("promptInput").style.height, "100px"); // floor(418.4 * 0.24) = 100
assert.equal(nodes.get("promptInput").style.overflowY, "auto");

// Reacts to visualViewport resize event when keyboard closes
visualViewport.height = 844;
visualViewport.dispatch("resize");
assert.equal(docEl.style.getPropertyValue("--app-visual-vh"), "844px");
assert.equal(nodes.get("promptInput").style.height, "128px"); // min(128, floor(844 * 0.24))

// Desktop keeps 200px ceiling
context.innerWidth = 1440;
api.resizePromptInput();
assert.equal(nodes.get("promptInput").style.height, "200px");

// 2) Dismiss button persists per-project in localStorage (case-insensitive)
const banner = nodes.get("emptySkeletonBanner");
api.bindEmptySkeletonBannerEvents();
api.syncEmptySkeletonBannerUI("ZeroGame", true);
assert.equal(banner.classList.contains("hidden"), false);

nodes.get("dismissSkeletonBannerBtn").click();
assert.equal(banner.classList.contains("hidden"), true);
assert.equal(api.isSkeletonBannerDismissedForProject("zerogame"), true);
assert.equal(api.isSkeletonBannerDismissedForProject("OtherProj"), false);

api.syncEmptySkeletonBannerUI("ZeroGame", true);
assert.equal(banner.classList.contains("hidden"), true);
api.syncEmptySkeletonBannerUI("OtherProj", true);
assert.equal(banner.classList.contains("hidden"), false);
"""


def test_01_static_v181_contracts_layers_and_cache():
    for rel in (
        "app/static/index.html",
        "app/static/ui-system.css",
        "app/static/app.js",
        "app/static/sw.js",
        "tests/test_mobile_skeleton_and_viewport_v181.py",
    ):
        raw = (ROOT / rel).read_bytes()
        assert not raw.startswith(b"\xef\xbb\xbf"), f"{rel} must not contain UTF-8 BOM"
        raw.decode("utf-8")

    css_source, blocks = top_level_blocks("ui-system.css")
    assert blocks == [
        "@layer tokens",
        "@layer primitives",
        "@layer shell",
        "@layer components",
        "@layer utilities",
    ]
    important_count = len(
        re.findall(r"!\s*important\b", re.sub(r"/\*[\s\S]*?\*/", "", css_source), flags=re.IGNORECASE)
    )
    assert important_count == 1, f"ui-system.css must stay at 1 !important, found {important_count}"

    for token in (
        "overscroll-behavior: none;",
        "var(--app-visual-vh, 100dvh)",
        "min-height: 68px;",
        ".skeleton-banner-close-btn",
        "flex: 1 1 auto;",
        "flex: 0 0 auto;",
    ):
        assert token in css_source, f"Missing expected CSS rule token: {token}"

    html_text = (STATIC / "index.html").read_text(encoding="utf-8")
    for dom_id in (
        'id="emptySkeletonBanner"',
        'id="skeletonImportFolderBtn"',
        'id="skeletonExtraDirsBtn"',
        'id="dismissSkeletonBannerBtn"',
    ):
        assert dom_id in html_text, f"Missing {dom_id} in index.html"

    sw_text = (STATIC / "sw.js").read_text(encoding="utf-8")
    m_cache = re.search(r'CACHE_NAME\s*=\s*"agy-hub-v(\d+)"', sw_text)
    assert m_cache is not None and int(m_cache.group(1)) >= 181
    ver = int(m_cache.group(1))
    for asset in ("styles.css", "ui-system.css", "ui-shell.js", "app.js"):
        assert f"/static/{asset}?v={ver}" in sw_text
        assert f"/static/{asset}?v={ver}" in html_text

    proc = subprocess.run(
        ["node", "--check", str(STATIC / "app.js")],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=25,
        **subprocess_hidden_kwargs(),
    )
    assert proc.returncode == 0, proc.stderr or proc.stdout


def test_02_dismiss_persistence_and_visual_viewport_in_node_vm():
    parser = ShellParser()
    parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    parser.close()
    run_node("mobile-viewport-v181", parser.ids, script=NODE_VM_CHECKS)


def test_03_mobile_skeleton_banner_and_composer_stress_in_chromium(tmp_path):
    reports = run_workspace_chromium(tmp_path, BROWSER_CHECKS)
    assert [(r["width"], r["height"]) for r in reports] == [
        (390, 844),
        (360, 640),
        (390, 420),
        (1440, 900),
    ]
    for report in reports:
        assert len(report["profiles"]) == 2
        for prof in report["profiles"]:
            assert prof["bannerHeight"] <= 96, (report["width"], report["height"], prof)
            assert prof["messagesHeight"] >= 68, (report["width"], report["height"], prof)
            assert prof["composerBottom"] <= report["height"] + 0.5, (report["width"], report["height"], prof)
            assert prof["sendBottom"] <= report["height"] + 0.5, (report["width"], report["height"], prof)
