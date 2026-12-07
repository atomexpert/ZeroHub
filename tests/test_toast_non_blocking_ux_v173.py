"""Regression suite v173: non-blocking top-zone toast positioning, hit-testing & UX."""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

from app.config import subprocess_hidden_kwargs
from test_frontend_contracts import STATIC, ShellParser, run_node
from test_ui_workspace_minimal_v142 import run_workspace_chromium

ROOT = Path(__file__).resolve().parents[1]


BROWSER_CHECKS = r"""
function check(ok, message) {
  if (!ok) throw new Error(message);
}

function overlapArea(a, b) {
  const x = Math.max(0, Math.min(a.right, b.right) - Math.max(a.left, b.left));
  const y = Math.max(0, Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top));
  return x * y;
}

function sleep(ms) {
  return new Promise(resolve => setTimeout(resolve, ms));
}

function exercise(width, height, runHoverTimerCheck) {
  return new Promise((resolve, reject) => {
    const frame = document.createElement("iframe");
    frame.style.cssText = "border:0;position:absolute;left:0;top:0;width:" + width + "px;height:" + height + "px";
    frame.onload = async () => {
      const w = frame.contentWindow;
      const d = frame.contentDocument;
      const api = w.__AGY_ADVISOR_API__;
      const get = id => d.getElementById(id);
      const rect = el => el.getBoundingClientRect();
      let stage = width + "x" + height;
      try {
        // Disable entrance transition/animation so getBoundingClientRect reflects settled geometry immediately.
        const noAnim = d.createElement("style");
        noAnim.textContent = "*, *::before, *::after { transition: none !important; animation: none !important; }";
        d.head.appendChild(noAnim);

        const composerSection = get("composerSection");
        const composerBox = get("composerBox");
        const promptInput = get("promptInput");
        const tabbar = get("workspaceTabbar");
        const container = get("toastContainer");
        check(composerSection && composerBox && promptInput && tabbar && container, "Required DOM nodes missing");

        composerSection.classList.remove("hidden");
        get("welcomeState")?.classList.add("hidden");
        promptInput.value = [
          "Строка 1: проверяем многострочный ввод в композере ZeroHub",
          "Строка 2: всплывающие уведомления не должны перекрывать текст",
          "Строка 3: курсор и кнопки отправки остаются полностью доступными",
          "Строка 4: клики по тостам и полю ввода не конфликтуют друг с другом",
        ].join("\n");
        promptInput.rows = 4;
        promptInput.style.height = "auto";
        promptInput.style.height = Math.max(88, promptInput.scrollHeight) + "px";

        const profiles = [];
        for (const theme of ["dark", "light"]) {
          stage = width + "x" + height + "/" + theme;
          d.documentElement.dataset.theme = theme;
          d.documentElement.dataset.palette = "emerald";
          container.replaceChildren();

          let actionClicks = 0;
          const toast = api.showToast(
            "F-Test · Ядро · Задача завершена · 457 с",
            5000,
            {
              label: "Открыть ↗",
              tone: "done",
              onClick: () => { actionClicks += 1; },
            }
          );
          check(toast && toast.classList.contains("toast") && toast.classList.contains("has-action") &&
            toast.classList.contains("is-done"), "Toast classes mismatch");

          const actionBtn = toast.querySelector(".toast-action-btn");
          const closeBtn = toast.querySelector(".toast-close-btn");
          check(actionBtn && actionBtn.textContent === "Открыть ↗", "Missing .toast-action-btn");
          check(closeBtn && closeBtn.getAttribute("aria-label") === "Закрыть уведомление", "Missing .toast-close-btn");

          const containerStyle = w.getComputedStyle(container);
          const toastStyle = w.getComputedStyle(toast);
          check(containerStyle.pointerEvents === "none", "Expected #toastContainer pointer-events: none, got " + containerStyle.pointerEvents);
          check(toastStyle.pointerEvents === "auto", "Expected .toast pointer-events: auto, got " + toastStyle.pointerEvents);
          check(parseInt(containerStyle.zIndex, 10) === 1350, "Expected #toastContainer z-index 1350, got " + containerStyle.zIndex);

          const toastRect = rect(toast);
          const containerRect = rect(container);
          const compSecRect = rect(composerSection);
          const compBoxRect = rect(composerBox);
          const inputRect = rect(promptInput);
          const tabbarRect = rect(tabbar);

          check(toastRect.width > 0 && toastRect.height > 0, "Toast has zero dimensions");
          check(toastRect.left >= 0 && toastRect.right <= width + 0.5 && toastRect.top >= 0 && toastRect.bottom <= height + 0.5,
            "Toast escaped viewport: " + JSON.stringify(toastRect));
          check(compSecRect.height > 80 && inputRect.height >= 72,
            "Multiline composer expected taller height, got sec=" + compSecRect.height + " input=" + inputRect.height);

          // Must sit cleanly in upper viewport with >= 120px margin above #composerSection and 0px overlap.
          const gapAboveComposer = compSecRect.top - toastRect.bottom;
          check(gapAboveComposer >= 120, "Toast too close to #composerSection: gap=" + gapAboveComposer +
            " toastBottom=" + toastRect.bottom + " composerTop=" + compSecRect.top);
          check(compSecRect.top - containerRect.bottom >= 120,
            "#toastContainer too close to #composerSection: " + (compSecRect.top - containerRect.bottom));
          for (const [name, targetRect] of [
            ["#composerSection", compSecRect],
            ["#composerBox", compBoxRect],
            ["#promptInput", inputRect],
          ]) {
            check(overlapArea(toastRect, targetRect) === 0, "Toast overlaps " + name);
            check(overlapArea(containerRect, targetRect) === 0, "#toastContainer overlaps " + name);
          }

          if (width >= 861) {
            check(toastRect.top >= 50, "Desktop toast top must be >= 50px, got " + toastRect.top);
            check(toastRect.top >= tabbarRect.bottom, "Desktop toast overlaps #workspaceTabbar: " +
              toastRect.top + " vs " + tabbarRect.bottom);
            check(Math.abs((width - toastRect.right) - 20) <= 2,
              "Desktop toast should anchor 20px from right edge, got " + (width - toastRect.right));
          } else {
            check(toastRect.top >= 10 && toastRect.top <= 24, "Mobile toast top expected ~12px, got " + toastRect.top);
          }

          // Real coordinate hit-test on .toast-action-btn (verifies clicks are not intercepted or passed through).
          const ar = rect(actionBtn);
          const ax = ar.left + ar.width / 2;
          const ay = ar.top + ar.height / 2;
          const hitAction = d.elementFromPoint(ax, ay);
          check(hitAction === actionBtn || actionBtn.contains(hitAction),
            "Hit-test at .toast-action-btn returned " + (hitAction ? hitAction.tagName + "." + hitAction.className : "null"));
          hitAction.dispatchEvent(new w.MouseEvent("click", {
            bubbles: true, cancelable: true, clientX: ax, clientY: ay, view: w,
          }));
          check(actionClicks === 1, "Action click did not fire onClick");
          check(!toast.isConnected, "Toast was not removed after action click");

          // Verify .toast-close-btn immediately dismisses toast WITHOUT invoking action.onClick.
          let closeTestActionClicks = 0;
          const toast2 = api.showToast("Проверка закрытия крестиком", 5000, {
            label: "Открыть ↗",
            tone: "warn",
            onClick: () => { closeTestActionClicks += 1; },
          });
          const cBtn = toast2.querySelector(".toast-close-btn");
          const cr = rect(cBtn);
          const cx = cr.left + cr.width / 2;
          const cy = cr.top + cr.height / 2;
          const hitClose = d.elementFromPoint(cx, cy);
          check(hitClose === cBtn || cBtn.contains(hitClose),
            "Hit-test at .toast-close-btn returned " + (hitClose ? hitClose.tagName + "." + hitClose.className : "null"));
          hitClose.dispatchEvent(new w.MouseEvent("click", {
            bubbles: true, cancelable: true, clientX: cx, clientY: cy, view: w,
          }));
          check(!toast2.isConnected, "Toast was not removed after .toast-close-btn click");
          check(closeTestActionClicks === 0, "Close button must not trigger action.onClick");

          // Verify stack cap (5 toasts -> 3 remain, newest 3 kept, no horizontal overflow, no composer overlap).
          for (let i = 1; i <= 5; i++) {
            api.showToast("Фоновое уведомление #" + i + " · проверка стека", 5000, {
              label: "Открыть ↗",
              tone: "done",
              onClick: () => {},
            });
          }
          const stacked = [...container.querySelectorAll(".toast")];
          check(stacked.length === 3, "Expected exactly 3 visible toasts after 5 calls, got " + stacked.length);
          const texts = stacked.map(el => el.querySelector(".toast-text").textContent);
          check(texts[0].includes("#3") && texts[1].includes("#4") && texts[2].includes("#5"),
            "Expected oldest toasts (#1, #2) to be evicted, got: " + JSON.stringify(texts));
          const stackContainerRect = rect(container);
          check(overlapArea(stackContainerRect, compSecRect) === 0, "3-toast stack overlaps #composerSection");
          check(d.documentElement.scrollWidth <= w.innerWidth,
            "Horizontal document overflow with toast stack: " + d.documentElement.scrollWidth + " > " + w.innerWidth);

          container.replaceChildren();
          profiles.push(stage);
        }

        if (runHoverTimerCheck) {
          stage = width + "x" + height + "/hover-pause";
          const hoveredToast = api.showToast("Удержание при наведении курсора", 300);
          await sleep(80);
          check(hoveredToast.isConnected, "Toast disappeared too early before hover");
          hoveredToast.dispatchEvent(new w.MouseEvent("mouseenter", { bubbles: false }));
          await sleep(420);
          check(hoveredToast.isConnected, "Hovered toast auto-dismissed instead of pausing timer");
          hoveredToast.dispatchEvent(new w.MouseEvent("mouseleave", { bubbles: false }));
          await sleep(500);
          check(hoveredToast.isConnected, "Toast disappeared before 900ms minimum resume floor after mouseleave");
          await sleep(550);
          check(!hoveredToast.isConnected, "Toast did not auto-dismiss after mouseleave resume timer expired");
        }

        resolve(profiles);
      } catch (error) {
        reject(new Error(stage + ": " + error.message));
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
  result.push(...await exercise(1440, 900, true));
  result.push(...await exercise(1366, 768, false));
  result.push(...await exercise(390, 844, false));
  document.getElementById("report").textContent = JSON.stringify({ result });
})().catch(error => {
  document.getElementById("report").textContent = JSON.stringify({ error: error.message });
});
"""


NODE_TIMER_AND_STACK_CHECKS = r"""
const assert = require("node:assert/strict");
const fs = require("node:fs");
const vm = require("node:vm");
const noop = () => {};
const ids = JSON.parse(fs.readFileSync(0, "utf8"));

function makeEl(id = "") {
  const classes = new Set();
  const attrs = new Map();
  const listeners = new Map();
  const el = {
    id,
    tagName: "DIV",
    value: "",
    textContent: "",
    innerHTML: "",
    title: "",
    type: "",
    options: [],
    dataset: {},
    children: [],
    parentNode: null,
    style: { setProperty: noop, removeProperty: noop },
    get className() { return [...classes].join(" "); },
    set className(val) {
      classes.clear();
      for (const tok of String(val || "").split(/\s+/).filter(Boolean)) classes.add(tok);
    },
    classList: {
      add: (...names) => names.forEach(n => classes.add(n)),
      remove: (...names) => names.forEach(n => classes.delete(n)),
      toggle: (n, en) => (en === undefined ? (classes.has(n) ? classes.delete(n) : classes.add(n)) : (en ? classes.add(n) : classes.delete(n))),
      contains: n => classes.has(n),
    },
    setAttribute: (k, v) => attrs.set(k, String(v)),
    getAttribute: k => (attrs.has(k) ? attrs.get(k) : null),
    removeAttribute: k => attrs.delete(k),
    appendChild(child) {
      child.parentNode = el;
      el.children.push(child);
      return child;
    },
    removeChild(child) {
      const idx = el.children.indexOf(child);
      if (idx >= 0) el.children.splice(idx, 1);
      child.parentNode = null;
      return child;
    },
    remove() {
      if (el.parentNode) el.parentNode.removeChild(el);
    },
    contains(target) {
      if (target === el) return true;
      return el.children.some(c => c.contains(target));
    },
    querySelector(sel) {
      return el.querySelectorAll(sel)[0] || null;
    },
    querySelectorAll(sel) {
      const cls = sel.startsWith(".") ? sel.slice(1) : null;
      const out = [];
      const walk = (node) => {
        for (const ch of node.children) {
          if (cls && ch.classList.contains(cls)) out.push(ch);
          walk(ch);
        }
      };
      walk(el);
      return out;
    },
    addEventListener(type, fn) {
      if (!listeners.has(type)) listeners.set(type, []);
      listeners.get(type).push(fn);
    },
    removeEventListener: noop,
    dispatch(type, eventObj = {}) {
      for (const fn of listeners.get(type) || []) fn(eventObj);
    },
    focus: noop,
  };
  return el;
}

const nodes = new Map(ids.map(id => [id, makeEl(id)]));
let nowMs = 10_000;
let nextTimerId = 1;
const activeTimers = new Map();

function fakeSetTimeout(fn, ms) {
  const id = nextTimerId++;
  activeTimers.set(id, { id, fn, delay: ms, fireAt: nowMs + ms });
  return id;
}
function fakeClearTimeout(id) {
  activeTimers.delete(id);
}
function advanceBy(ms) {
  const target = nowMs + ms;
  while (true) {
    let next = null;
    for (const item of activeTimers.values()) {
      if (item.fireAt <= target && (!next || item.fireAt < next.fireAt)) next = item;
    }
    if (!next) break;
    nowMs = next.fireAt;
    activeTimers.delete(next.id);
    next.fn();
  }
  nowMs = target;
}

class FakeDate extends Date {
  static now() { return nowMs; }
}

const doc = {
  documentElement: makeEl("html"),
  body: makeEl("body"),
  hidden: false,
  getElementById: id => nodes.get(id) ?? null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => makeEl(""),
  addEventListener: noop,
};
const storage = { getItem: () => null, setItem: noop, removeItem: noop };
const ctx = {
  __AGY_EXPORT_ADVISOR_FOR_TESTS__: true,
  __AGY_SKIP_AUTO_INIT__: true,
  Date: FakeDate,
  document: doc,
  localStorage: storage,
  sessionStorage: storage,
  location: new URL("https://hub.invalid/"),
  URL, URLSearchParams,
  setTimeout: fakeSetTimeout,
  clearTimeout: fakeClearTimeout,
  setInterval: () => nextTimerId++,
  clearInterval: noop,
  requestAnimationFrame: noop,
  cancelAnimationFrame: noop,
  addEventListener: noop,
  removeEventListener: noop,
  innerWidth: 1440, innerHeight: 900,
  navigator: { userAgent: "Desktop" },
  matchMedia: () => ({ matches: false }),
  CSS: { escape: String },
  console,
};
ctx.window = ctx;
ctx.globalThis = ctx;

const sandbox = vm.createContext(ctx);
vm.runInContext(fs.readFileSync("app/static/app.js", "utf8"), sandbox, { filename: "app.js", timeout: 5000 });
const api = ctx.__AGY_ADVISOR_API__;
const container = nodes.get("toastContainer");

// 1) Hover pause & remainingMs preservation (> 900ms remaining)
{
  const t = api.showToast("Long hover test", 3000);
  assert.equal(container.children.length, 1);
  advanceBy(1000); // 2000ms remaining
  t.dispatch("mouseenter");
  assert.equal(activeTimers.size, 0, "Timer must be paused while hovered");
  advanceBy(5000); // wait well past original 3000ms
  assert.equal(container.children.length, 1, "Toast must stay visible while hovered");
  t.dispatch("mouseleave");
  assert.equal(activeTimers.size, 1, "Timer must resume on mouseleave");
  const resumed = [...activeTimers.values()][0];
  assert.equal(resumed.delay, 2000, "Remaining time 2000ms should be preserved");
  advanceBy(1999);
  assert.equal(container.children.length, 1);
  advanceBy(1);
  assert.equal(container.children.length, 0);
}

// 2) Hover pause enforces >= 900ms minimum resume floor when remaining time < 900ms
{
  const t = api.showToast("Short remaining floor", 1200);
  advanceBy(1000); // only 200ms left
  t.dispatch("mouseenter");
  advanceBy(3000);
  assert.equal(container.children.length, 1);
  t.dispatch("mouseleave");
  const resumed = [...activeTimers.values()][0];
  assert.equal(resumed.delay, 900, "Resume floor must be at least 900ms");
  advanceBy(899);
  assert.equal(container.children.length, 1);
  advanceBy(1);
  assert.equal(container.children.length, 0);
}

// 3) Focusin / focusout pause, internal focus move does NOT resume, mouseleave while focused does NOT resume
{
  const t = api.showToast("Focus pause test", 2000, { label: "Открыть ↗", onClick: noop });
  const actionBtn = t.querySelector(".toast-action-btn");
  const closeBtn = t.querySelector(".toast-close-btn");
  advanceBy(500); // 1500ms left
  t.dispatch("mouseenter");
  t.dispatch("focusin");
  t.dispatch("mouseleave");
  assert.equal(activeTimers.size, 0, "Must stay paused while focused even after mouseleave");
  t.dispatch("focusout", { relatedTarget: closeBtn });
  assert.equal(activeTimers.size, 0, "Moving focus between buttons inside toast must keep timer paused");
  t.dispatch("focusout", { relatedTarget: doc.body });
  assert.equal(activeTimers.size, 1, "Timer must resume once focus leaves toast");
  const resumed = [...activeTimers.values()][0];
  assert.equal(resumed.delay, 1500);
  advanceBy(1500);
  assert.equal(container.children.length, 0);
}

// 4) Close button clears timer and skips action.onClick
{
  let called = 0;
  const t = api.showToast("Dismissible", 4000, { label: "Открыть ↗", onClick: () => { called += 1; } });
  const closeBtn = t.querySelector(".toast-close-btn");
  assert.equal(closeBtn.getAttribute("aria-label"), "Закрыть уведомление");
  closeBtn.dispatch("click", { stopPropagation: noop });
  assert.equal(container.children.length, 0);
  assert.equal(activeTimers.size, 0, "Close button must clear timeout");
  assert.equal(called, 0, "Close button must not invoke action.onClick");
}

// 5) Stack cap MAX_VISIBLE_TOASTS = 3 evicts oldest and clears evicted timers
{
  for (let i = 1; i <= 5; i++) {
    api.showToast("Toast #" + i, 5000);
  }
  assert.equal(container.children.length, 3, "Stack must be capped at 3");
  assert.equal(activeTimers.size, 3, "Evicted toasts must have their timers cleared");
  const labels = container.children.map(el => el.querySelector(".toast-text").textContent);
  assert.deepEqual(labels, ["Toast #3", "Toast #4", "Toast #5"]);
  advanceBy(5000);
  assert.equal(container.children.length, 0);
  assert.equal(activeTimers.size, 0);
}
"""


def test_toast_non_blocking_static_contracts() -> None:
    # 1) styles.css is frozen: untouched vs HEAD and strictly 97 !important
    diff_styles = subprocess.run(
        ["git", "diff", "HEAD", "--", "app/static/styles.css"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        **subprocess_hidden_kwargs(),
    )
    assert diff_styles.returncode == 0 and diff_styles.stdout.strip() == "", (
        "app/static/styles.css is frozen and must not be modified"
    )
    styles_css = (STATIC / "styles.css").read_text(encoding="utf-8")
    styles_stripped = re.sub(r"/\*[\s\S]*?\*/", "", styles_css)
    styles_important = re.findall(r"!\s*important\b", styles_stripped, flags=re.IGNORECASE)
    assert len(styles_important) == 97, f"Expected 97 !important in styles.css, got {len(styles_important)}"

    # 2) ui-system.css has strictly 1 !important
    ui_css = (STATIC / "ui-system.css").read_text(encoding="utf-8")
    ui_stripped = re.sub(r"/\*[\s\S]*?\*/", "", ui_css)
    ui_important = re.findall(r"!\s*important\b", ui_stripped, flags=re.IGNORECASE)
    assert len(ui_important) == 1, f"Expected strictly 1 !important in ui-system.css, got {len(ui_important)}"

    # 3) CACHE_NAME in sw.js matches all ?v= assets in index.html & SHELL_ASSETS
    sw_text = (STATIC / "sw.js").read_text(encoding="utf-8")
    m_sw = re.search(r'CACHE_NAME\s*=\s*"agy-hub-v(\d+)"', sw_text)
    assert m_sw is not None and int(m_sw.group(1)) >= 173, sw_text[:120]
    ver = m_sw.group(1)

    parser = ShellParser()
    parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    parser.close()
    assert "toastContainer" in parser.ids
    for asset in ("styles.css", "ui-system.css", "ui-shell.js", "app.js"):
        assert f"/static/{asset}?v={ver}" in parser.assets, f"Missing ?v={ver} for {asset} in index.html"
        assert f"/static/{asset}?v={ver}" in sw_text, f"Missing ?v={ver} for {asset} in sw.js"


def test_toast_timer_hover_focus_and_stack_in_node() -> None:
    parser = ShellParser()
    parser.feed((STATIC / "index.html").read_text(encoding="utf-8"))
    parser.close()
    run_node("toast-timer-stack-v173", parser.ids, script=NODE_TIMER_AND_STACK_CHECKS)


def test_toast_non_blocking_geometry_and_clicks_in_chromium(tmp_path) -> None:
    report = run_workspace_chromium(tmp_path, BROWSER_CHECKS)
    assert report == [
        "1440x900/dark", "1440x900/light",
        "1366x768/dark", "1366x768/light",
        "390x844/dark", "390x844/light",
    ], report
