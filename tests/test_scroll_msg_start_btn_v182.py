"""Regression suite v182: floating scroll-to-current-message-start button (#scrollMsgStartBtn)
and reading-mode guard during pre-text thinking/tool phases."""
from __future__ import annotations

import html
import json
import re
import subprocess
from pathlib import Path

import pytest

from app.config import subprocess_hidden_kwargs
from test_frontend_contracts import STATIC, ShellParser, run_node
from test_sidebar_badges_layout_v113 import _find_browser
from test_ui_foundation_v141 import top_level_blocks

ROOT = Path(__file__).resolve().parents[1]


BROWSER_CHECKS = r"""
function check(ok, message) {
  if (!ok) throw new Error(message);
}

function overlapArea(a, b) {
  if (!a || !b) return 0;
  const w = Math.min(a.right, b.right) - Math.max(a.left, b.left);
  const h = Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top);
  return w > 0.5 && h > 0.5 ? w * h : 0;
}

function makeLongMarkdown(prefix, count) {
  const parts = [];
  for (let i = 1; i <= count; i++) {
    parts.push(
      "### " + prefix + " section " + i + "\n\n" +
      ("Detailed explanation paragraph " + i + " with substantial readable text for scroll height verification. ").repeat(4)
    );
  }
  return parts.join("\n\n");
}

function runViewportScenario(width, height, isMobile) {
  return new Promise((resolve, reject) => {
    const iframe = document.createElement("iframe");
    iframe.style.cssText =
      "border:0;position:absolute;left:0;top:0;width:" + width + "px;height:" + height + "px";
    iframe.onload = () => {
      const w = iframe.contentWindow;
      const d = iframe.contentDocument;
      const pubApi = w.__AGY_ADVISOR_API__;
      const api = w.__AGY_V182_TEST__;
      const get = id => d.getElementById(id);
      const rect = el => el.getBoundingClientRect();
      let stage = width + "x" + height;

      try {
        check(Boolean(pubApi) && Boolean(api), "Test APIs missing");
        check(typeof pubApi.resolveMsgStartJumpTarget === "function", "resolveMsgStartJumpTarget not exported");
        check(typeof pubApi.updateScrollMsgStartBtnState === "function", "updateScrollMsgStartBtnState not exported");
        check(typeof pubApi.jumpToCurrentMessageStart === "function", "jumpToCurrentMessageStart not exported");

        const noAnim = d.createElement("style");
        noAnim.textContent = "*, *::before, *::after { transition: none !important; animation: none !important; }";
        d.head.appendChild(noAnim);

        api.state.currentUser = { id: "u-admin", username: "admin", role: "admin" };
        api.state.activeChatId = "c-v182";
        api.state.activeChat = {
          id: "c-v182",
          kind: "chat",
          title: "Scroll-to-start lab",
          model: "gemini-4-carbon-high",
          is_generating: false,
        };
        api.state.ws = { readyState: 1, OPEN: 1, send() {} };
        api.bindEvents();
        api.setupWorkspaceLayoutObservers();

        const c = get("messagesContainer");
        const startBtn = get("scrollMsgStartBtn");
        const bottomBtn = get("scrollBottomBtn");
        const composerSection = get("composerSection");
        const mobileOutlinePill = get("mobileOutlinePill");
        const workspace = get("mainWorkspace");
        const outlinePinBtn = get("outlinePinBtn");

        check(
          c && startBtn && bottomBtn && composerSection && mobileOutlinePill && workspace,
          "Missing core workspace DOM elements"
        );

        const origScrollTo = c.scrollTo.bind(c);
        const scrollToCalls = [];
        c.scrollTo = opts => {
          scrollToCalls.push(opts);
          return origScrollTo(opts);
        };

        const themeReports = [];
        for (const theme of ["dark", "light"]) {
          stage = width + "x" + height + "/" + theme;
          d.documentElement.dataset.theme = theme;
          d.documentElement.dataset.palette = "emerald";
          api.state.generatingChats.clear();
          api.applyWorkspaceLayoutMetrics();

          // -------------------------------------------------------------------------
          // 1) Short answer (< 200px): #scrollMsgStartBtn must stay hidden
          // -------------------------------------------------------------------------
          stage = width + "x" + height + "/" + theme + "/short";
          api.state.messages = [
            { id: 1, chat_id: "c-v182", role: "user", content: "Short question?", attachments: [], usage: {} },
            {
              id: 2,
              chat_id: "c-v182",
              role: "assistant",
              status: "done",
              model: "gemini-4-carbon-high",
              content: "Short reply.",
              thinking: "",
              has_thinking: false,
              tool_calls: [],
            },
          ];
          api.renderMessages(true);
          api.applyWorkspaceLayoutMetrics();
          const shortCard = d.querySelector('[data-msg-id="2"] .assistant-card');
          check(shortCard && rect(shortCard).height < 200, "Expected short answer < 200px, got " + (shortCard && rect(shortCard).height));
          api.updateScrollBottomBtnState();
          check(startBtn.classList.contains("hidden"), "#scrollMsgStartBtn must be hidden on short answer");

          // -------------------------------------------------------------------------
          // 2) Bottom of long answer (> 1200px): #scrollBottomBtn hidden,
          //    #scrollMsgStartBtn visible in lower slot without overlaps
          // -------------------------------------------------------------------------
          stage = width + "x" + height + "/" + theme + "/bottom-long";
          const longContent = makeLongMarkdown("Alpha", 18);
          api.state.messages = [
            { id: 10, chat_id: "c-v182", role: "user", content: "Explain architecture in depth", attachments: [], usage: {} },
            {
              id: 11,
              chat_id: "c-v182",
              role: "assistant",
              status: "done",
              model: "gemini-4-carbon-high",
              content: longContent,
              thinking: "",
              has_thinking: false,
              tool_calls: [],
            },
          ];
          api.renderMessages(true);
          api.applyWorkspaceLayoutMetrics();
          const longCard = d.querySelector('[data-msg-id="11"] .assistant-card');
          const longCardH = rect(longCard).height;
          check(longCardH > 1200, "Expected long answer > 1200px, got " + longCardH);

          c.scrollTop = c.scrollHeight;
          c.dispatchEvent(new w.Event("scroll"));

          check(bottomBtn.classList.contains("hidden"), "#scrollBottomBtn must be hidden at bottom");
          check(!startBtn.classList.contains("hidden"), "#scrollMsgStartBtn must be visible at bottom of long answer");
          check(!startBtn.classList.contains("is-stacked-above-bottom"), "Must NOT have stacked class when bottom btn is hidden");

          const compRect = rect(composerSection);
          const startSoloRect = rect(startBtn);
          check(
            startSoloRect.width >= 34 && startSoloRect.height >= 34,
            "Unexpected #scrollMsgStartBtn size: " + JSON.stringify(startSoloRect)
          );
          check(
            startSoloRect.bottom <= compRect.top + 0.5,
            "#scrollMsgStartBtn overlaps #composerSection: start=" + JSON.stringify(startSoloRect) + " composer=" + JSON.stringify(compRect)
          );
          check(
            overlapArea(startSoloRect, compRect) === 0,
            "Overlap area with #composerSection must be 0"
          );

          if (isMobile) {
            mobileOutlinePill.classList.remove("hidden");
            mobileOutlinePill.classList.add("is-visible");
            const pillRect = rect(mobileOutlinePill);
            check(
              overlapArea(startSoloRect, pillRect) === 0,
              "#scrollMsgStartBtn overlaps #mobileOutlinePill: start=" + JSON.stringify(startSoloRect) + " pill=" + JSON.stringify(pillRect)
            );
            mobileOutlinePill.classList.remove("is-visible");
            mobileOutlinePill.classList.add("hidden");
          } else if (width >= 1360 && outlinePinBtn) {
            workspace.classList.add("outline-open");
            outlinePinBtn.classList.add("is-pinned");
            const rightPinned = w.getComputedStyle(startBtn).right;
            check(rightPinned === "336px", "Expected right: 336px when outline pinned, got " + rightPinned);
            workspace.classList.remove("outline-open");
            outlinePinBtn.classList.remove("is-pinned");
          }

          // -------------------------------------------------------------------------
          // 3) Middle of long answer: both buttons visible, stacked with 8px gap & same right
          // -------------------------------------------------------------------------
          stage = width + "x" + height + "/" + theme + "/middle-stacked";
          const targetBeforeMid = api.resolveMsgStartJumpTarget();
          check(Boolean(targetBeforeMid), "Expected valid jump target on long answer");
          const midTop = Math.min(
            c.scrollHeight - c.clientHeight - 260,
            Math.max(targetBeforeMid.targetTop + 260, Math.round((c.scrollHeight - c.clientHeight) / 2))
          );
          c.scrollTop = midTop;
          c.dispatchEvent(new w.Event("scroll"));

          check(!bottomBtn.classList.contains("hidden"), "#scrollBottomBtn must be visible in middle");
          check(!startBtn.classList.contains("hidden"), "#scrollMsgStartBtn must be visible in middle");
          check(startBtn.classList.contains("is-stacked-above-bottom"), "Expected stacked class when both visible");

          const bottomMidRect = rect(bottomBtn);
          const startMidRect = rect(startBtn);
          const stackGap = bottomMidRect.top - startMidRect.bottom;
          check(
            Math.abs(stackGap - 8) <= 1.5,
            "Expected 8px (±1.5px) vertical gap between buttons, got " + stackGap.toFixed(2) + "px"
          );
          check(
            Math.abs(bottomMidRect.right - startMidRect.right) <= 0.5,
            "Right edge mismatch between stacked buttons: start=" + startMidRect.right + " bottom=" + bottomMidRect.right
          );
          check(
            Math.abs(startSoloRect.bottom - bottomMidRect.bottom) <= 1.5,
            "Solo #scrollMsgStartBtn must occupy lower slot matching #scrollBottomBtn: solo=" + startSoloRect.bottom + " bottom=" + bottomMidRect.bottom
          );

          // -------------------------------------------------------------------------
          // 4A) Click within <= 2.5 * clientHeight -> smooth scroll to cardTop - 18px
          // -------------------------------------------------------------------------
          stage = width + "x" + height + "/" + theme + "/click-smooth";
          const smoothOffset = Math.min(340, Math.floor(c.clientHeight * 0.9));
          c.scrollTop = targetBeforeMid.targetTop + smoothOffset;
          c.dispatchEvent(new w.Event("scroll"));
          check(!startBtn.classList.contains("hidden"), "#scrollMsgStartBtn must be visible before smooth click");

          const cardTopContent = Math.round(rect(longCard).top - rect(c).top + c.scrollTop);
          const expectedCardTarget = Math.max(0, cardTopContent - 18);
          scrollToCalls.length = 0;
          startBtn.click();
          check(
            scrollToCalls.length === 1 && scrollToCalls[0].behavior === "smooth",
            "Expected 1 smooth scrollTo call on short distance, got " + JSON.stringify(scrollToCalls)
          );
          check(
            Math.abs(scrollToCalls[0].top - expectedCardTarget) <= 2,
            "Smooth target mismatch: got " + scrollToCalls[0].top + " expected " + expectedCardTarget
          );
          check(longCard.classList.contains("outline-target-flash"), "Expected flash class on landing card");

          // Complete scroll arrival -> button hides
          c.scrollTop = scrollToCalls[0].top;
          c.dispatchEvent(new w.Event("scroll"));
          check(startBtn.classList.contains("hidden"), "#scrollMsgStartBtn must hide after landing at start");

          // -------------------------------------------------------------------------
          // 4B) Super-long message (> 2.5 * clientHeight) -> instant jump & button hides
          // -------------------------------------------------------------------------
          stage = width + "x" + height + "/" + theme + "/click-instant";
          const ultraContent = makeLongMarkdown("Mega", 46);
          api.state.messages = [
            { id: 20, chat_id: "c-v182", role: "user", content: "Ultra long spec?", attachments: [], usage: {} },
            {
              id: 21,
              chat_id: "c-v182",
              role: "assistant",
              status: "done",
              model: "gemini-4-carbon-high",
              content: ultraContent,
              thinking: "",
              has_thinking: false,
              tool_calls: [],
            },
          ];
          api.renderMessages(true);
          const ultraCard = d.querySelector('[data-msg-id="21"] .assistant-card');
          const ultraH = rect(ultraCard).height;
          check(ultraH > Math.max(3000, c.clientHeight * 3), "Expected ultra message > 3000px, got " + ultraH);

          c.scrollTop = c.scrollHeight;
          c.dispatchEvent(new w.Event("scroll"));
          const ultraTarget = api.resolveMsgStartJumpTarget();
          const smoothThreshold = Math.max(900, Math.round(c.clientHeight * 2.5));
          check(
            c.scrollTop - ultraTarget.targetTop > smoothThreshold,
            "Distance must exceed 2.5 * clientHeight: dist=" + (c.scrollTop - ultraTarget.targetTop) + " thr=" + smoothThreshold
          );

          const expectedUltraTop = Math.max(
            0,
            Math.round(rect(ultraCard).top - rect(c).top + c.scrollTop - 18)
          );
          scrollToCalls.length = 0;
          startBtn.click();
          check(
            scrollToCalls.length === 0,
            "Ultra-long jump must be instant (no smooth scrollTo), got " + JSON.stringify(scrollToCalls)
          );
          check(
            Math.abs(c.scrollTop - expectedUltraTop) <= 2,
            "Instant jump landed wrong: scrollTop=" + c.scrollTop + " expected=" + expectedUltraTop
          );
          check(startBtn.classList.contains("hidden"), "#scrollMsgStartBtn must hide immediately after instant jump");
          check(!bottomBtn.classList.contains("hidden"), "#scrollBottomBtn must appear immediately after instant jump");

          // -------------------------------------------------------------------------
          // 5) Open details.thinking-box[open] + non-empty answer -> land on .assistant-body-slot - 18px
          // -------------------------------------------------------------------------
          stage = width + "x" + height + "/" + theme + "/open-thinking";
          const longThinking = Array.from(
            { length: 28 },
            (_, idx) => "Thinking step " + (idx + 1) + ": carefully checking constraints and invariants."
          ).join("\n");
          api.state.messages = [
            { id: 30, chat_id: "c-v182", role: "user", content: "Think then answer", attachments: [], usage: {} },
            {
              id: 31,
              chat_id: "c-v182",
              role: "assistant",
              status: "done",
              model: "gemini-4-carbon-high",
              content: makeLongMarkdown("BodyAfterThink", 42),
              thinking: longThinking,
              has_thinking: true,
              tool_calls: [],
            },
          ];
          api.renderMessages(true);
          const thinkCard = d.querySelector('[data-msg-id="31"] .assistant-card');
          const thinkBox = thinkCard.querySelector("details.thinking-box");
          const bodySlot = thinkCard.querySelector(".assistant-body-slot");
          check(Boolean(thinkBox) && Boolean(bodySlot), "Expected thinking-box and assistant-body-slot");
          thinkBox.open = true;

          c.scrollTop = c.scrollHeight;
          c.dispatchEvent(new w.Event("scroll"));

          const cTopNow = rect(c).top;
          const thinkCardTopContent = Math.round(rect(thinkCard).top - cTopNow + c.scrollTop);
          const bodySlotTopContent = Math.round(rect(bodySlot).top - cTopNow + c.scrollTop);
          check(
            bodySlotTopContent - thinkCardTopContent >= 80,
            "Open thinking box should push bodySlot down by >=80px, delta=" + (bodySlotTopContent - thinkCardTopContent)
          );
          const expectedBodyTarget = Math.max(0, bodySlotTopContent - 18);
          const spoilerTarget = api.resolveMsgStartJumpTarget();
          check(spoilerTarget && spoilerTarget.anchorEl === bodySlot, "Anchor must be .assistant-body-slot when thinking-box is open");
          check(
            Math.abs(spoilerTarget.targetTop - expectedBodyTarget) <= 2,
            "Spoiler targetTop mismatch: got " + spoilerTarget.targetTop + " expected " + expectedBodyTarget
          );
          startBtn.click();
          check(
            Math.abs(c.scrollTop - expectedBodyTarget) <= 2,
            "Click with open thinking-box landed at " + c.scrollTop + ", expected " + expectedBodyTarget
          );

          // -------------------------------------------------------------------------
          // 6) Live streaming in follow_tail -> click pins start, deltas don't move scrollTop,
          //    #scrollBottomBtn shows .is-streaming-below
          // -------------------------------------------------------------------------
          stage = width + "x" + height + "/" + theme + "/live-streaming-lock";
          const streamId = 41;
          api.state.generatingChats.add("c-v182");
          api.state.messages = [
            { id: 40, chat_id: "c-v182", role: "user", content: "Stream a huge response", attachments: [], usage: {} },
            {
              id: streamId,
              chat_id: "c-v182",
              role: "assistant",
              status: "streaming",
              model: "gemini-4-carbon-high",
              content: makeLongMarkdown("Streaming", 45),
              thinking: "",
              has_thinking: false,
              tool_calls: [],
            },
          ];
          api.renderMessages(false);
          api.enterFollowTailScroll();
          c.scrollTop = c.scrollHeight;
          c.dispatchEvent(new w.Event("scroll"));

          check(!startBtn.classList.contains("hidden"), "#scrollMsgStartBtn must be visible during follow_tail streaming");
          check(
            startBtn.title === "В начало генерируемого ответа",
            "Expected streaming title on #scrollMsgStartBtn, got: " + startBtn.title
          );

          startBtn.click();
          check(api.scrollGuard.mode === "follow_answer_start", "Expected mode=follow_answer_start after click during streaming, got " + api.scrollGuard.mode);
          check(api.scrollGuard.lockedAtAnswerStart === true, "Expected lockedAtAnswerStart=true after click during streaming");
          check(api.state.autoScroll === false, "Expected autoScroll=false after click during streaming");
          check(api.scrollGuard.anchorMsgId === String(streamId), "Expected anchorMsgId=" + streamId + ", got " + api.scrollGuard.anchorMsgId);

          const lockedTop = c.scrollTop;
          for (let i = 1; i <= 5; i++) {
            api.applyLiveChatEventToCurrentState({
              type: "text_delta",
              chat_id: "c-v182",
              message_id: streamId,
              seq: 500 + i,
              delta: "\n\n### Streamed extra chunk " + i + "\n\n" + "Appended streaming content line. ".repeat(14),
            });
            api.updateSingleAssistantDom(api.findMsg(streamId));
            api.followBottomIfAllowed();
            api.updateScrollBottomBtnState();
          }

          check(
            c.scrollTop === lockedTop,
            "Subsequent text_delta moved locked scrollTop: before=" + lockedTop + " after=" + c.scrollTop
          );
          check(!bottomBtn.classList.contains("hidden"), "#scrollBottomBtn must be visible while streaming below");
          check(
            bottomBtn.classList.contains("is-streaming-below"),
            "#scrollBottomBtn must have .is-streaming-below during locked streaming"
          );

          // -------------------------------------------------------------------------
          // 7) Thinking phase (content === ""): scroll up (user_free) -> return to bottom (<72px)
          //    restores follow_answer_start (NOT follow_tail), so arriving long text stops at start
          // -------------------------------------------------------------------------
          stage = width + "x" + height + "/" + theme + "/thinking-guard-restore";
          api.state.generatingChats.clear();
          api.state.messages = [
            { id: 50, chat_id: "c-v182", role: "user", content: "Prior question 1", attachments: [], usage: {} },
            {
              id: 51,
              chat_id: "c-v182",
              role: "assistant",
              status: "done",
              model: "gemini-4-carbon-high",
              content: makeLongMarkdown("History", 14),
              thinking: "",
              has_thinking: false,
              tool_calls: [],
            },
            { id: 52, chat_id: "c-v182", role: "user", content: "New question expecting thinking first", attachments: [], usage: {} },
          ];
          api.renderMessages(true);

          const thinkMsgId = 53;
          api.state.generatingChats.add("c-v182");
          api.beginTurnScroll(null);
          api.applyLiveChatEventToCurrentState({
            type: "assistant_start",
            chat_id: "c-v182",
            message: {
              id: thinkMsgId,
              chat_id: "c-v182",
              role: "assistant",
              status: "streaming",
              model: "gemini-4-carbon-high",
              content: "",
              thinking: "Phase 1: reading files and planning...",
              has_thinking: true,
              tool_calls: [],
            },
          });
          api.updateSingleAssistantDom(api.findMsg(thinkMsgId));
          api.followBottomIfAllowed();
          check(api.scrollGuard.mode === "follow_answer_start", "Expected initial follow_answer_start");
          check(api.scrollGuard.anchorMsgId === String(thinkMsgId), "Expected anchorMsgId=" + thinkMsgId);

          // User scrolls up manually during Thinking phase -> user_free
          c.scrollTop = c.scrollHeight;
          api.scrollGuard.lastScrollTop = c.scrollTop;
          api.scrollGuard.programmaticUntil = 0;
          c.scrollTop = Math.max(0, c.scrollTop - 240);
          c.dispatchEvent(new w.Event("scroll"));
          check(api.scrollGuard.mode === "user_free", "Expected user_free after upward scroll during thinking, got " + api.scrollGuard.mode);
          check(api.state.autoScroll === false, "Expected autoScroll=false after upward scroll");

          // User scrolls back near bottom (< 72px) while content is still empty -> restores follow_answer_start!
          api.scrollGuard.userIntentPauseUntil = 0;
          c.scrollTop = Math.max(0, c.scrollHeight - c.clientHeight - 20);
          c.dispatchEvent(new w.Event("scroll"));
          check(api.state.autoScroll === true, "Expected autoScroll=true on return to bottom");
          check(
            api.scrollGuard.mode === "follow_answer_start",
            "Expected follow_answer_start restored during pre-text thinking phase, got " + api.scrollGuard.mode
          );

          // Now long text arrives -> reading controller pins the beginning of the new answer
          const arrivingChunks = makeLongMarkdown("FreshAnswer", 22).split("\n\n");
          let seqThink = 700;
          for (const chunk of arrivingChunks) {
            api.applyLiveChatEventToCurrentState({
              type: "text_delta",
              chat_id: "c-v182",
              message_id: thinkMsgId,
              seq: seqThink++,
              delta: chunk + "\n\n",
            });
            api.updateSingleAssistantDom(api.findMsg(thinkMsgId));
            api.followBottomIfAllowed();
          }
          api.updateScrollBottomBtnState();

          check(
            api.scrollGuard.lockedAtAnswerStart === true,
            "Long arriving answer must lock at its start (not scroll to tail): mode=" +
              api.scrollGuard.mode + " locked=" + api.scrollGuard.lockedAtAnswerStart
          );
          check(api.state.autoScroll === false, "autoScroll must stop once answer start is locked");
          const freshCard = d.querySelector('[data-msg-id="' + thinkMsgId + '"] .assistant-card');
          const freshTopInView = rect(freshCard).top - rect(c).top;
          const distRemaining = c.scrollHeight - c.scrollTop - c.clientHeight;
          check(
            Math.abs(freshTopInView - 18) <= 8,
            "Fresh answer start should sit ~18px from top, got " + freshTopInView.toFixed(1) + "px"
          );
          check(
            distRemaining > 300,
            "Expected answer NOT scrolled to tail (distRemaining=" + distRemaining + ")"
          );

          themeReports.push({
            theme,
            stackGap: Math.round(stackGap * 10) / 10,
            freshTopInView: Math.round(freshTopInView * 10) / 10,
            distRemaining: Math.round(distRemaining),
          });
        }

        resolve({ width, height, profiles: themeReports });
      } catch (err) {
        reject(new Error(stage + ": " + (err && err.message ? err.message : String(err))));
      } finally {
        iframe.remove();
      }
    };
    iframe.srcdoc = workspacePage;
    document.body.append(iframe);
  });
}

(async () => {
  const result = [];
  for (const [w, h, mobile] of [
    [390, 844, true],
    [360, 640, true],
    [1440, 900, false],
  ]) {
    result.push(await runViewportScenario(w, h, mobile));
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

function makeStubEl(id = "") {
  const classes = new Set(["hidden"]);
  return {
    id,
    title: "",
    value: "",
    textContent: "",
    innerHTML: "",
    scrollTop: 0,
    scrollHeight: 600,
    clientHeight: 600,
    clientWidth: 390,
    dataset: {},
    options: [],
    children: [],
    classList: {
      add: (...ns) => ns.forEach(n => classes.add(n)),
      remove: (...ns) => ns.forEach(n => classes.delete(n)),
      toggle: (n, f) => {
        const next = f === undefined ? !classes.has(n) : Boolean(f);
        if (next) classes.add(n);
        else classes.delete(n);
        return next;
      },
      contains: n => classes.has(n),
    },
    style: { setProperty: noop, removeProperty: noop, getPropertyValue: () => "" },
    addEventListener: noop,
    removeEventListener: noop,
    setAttribute: noop,
    removeAttribute: noop,
    getAttribute: () => null,
    querySelector: () => null,
    // Intentionally omit querySelectorAll / getBoundingClientRect to verify safe VM degradation.
  };
}

const nodes = new Map(ids.map(id => [id, makeStubEl(id)]));
const doc = {
  documentElement: makeStubEl("html"),
  body: makeStubEl("body"),
  getElementById: id => nodes.get(id) ?? null,
  querySelector: () => null,
  querySelectorAll: () => [],
  createElement: () => makeStubEl(),
  addEventListener: noop,
};

const ctx = {
  document: doc,
  console,
  setTimeout,
  clearTimeout,
  setInterval,
  clearInterval,
  URL,
  URLSearchParams,
  innerWidth: 390,
  innerHeight: 844,
  addEventListener: noop,
  removeEventListener: noop,
  requestAnimationFrame: noop,
  cancelAnimationFrame: noop,
  localStorage: { getItem: () => null, setItem: noop, removeItem: noop },
  navigator: { userAgent: "Mozilla/5.0 (Linux; Android 14; Mobile)", clipboard: {} },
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
assert.equal(typeof api.resolveMsgStartJumpTarget, "function");
assert.equal(typeof api.updateScrollMsgStartBtnState, "function");
assert.equal(typeof api.jumpToCurrentMessageStart, "function");
assert.ok(api.els.scrollMsgStartBtn, "els.scrollMsgStartBtn must be bound");

// Must degrade safely to null on minimal VM stubs without querySelectorAll/getBoundingClientRect
api.state.messages = [{ id: 1, role: "assistant", content: "Hello" }];
assert.equal(api.resolveMsgStartJumpTarget(), null);
assert.doesNotThrow(() => api.updateScrollMsgStartBtnState());
assert.ok(api.els.scrollMsgStartBtn.classList.contains("hidden"));
assert.doesNotThrow(() => api.jumpToCurrentMessageStart());
"""


def _run_v182_chromium(tmp_path: Path, checks: str):
    browser = _find_browser()
    if not browser:
        pytest.skip("Chromium required (set AGY_TEST_BROWSER)")

    page = (STATIC / "index.html").read_text(encoding="utf-8")
    page = re.sub(r"<script\b[^>]*>.*?</script>|<link\b[^>]*>", "", page, flags=re.S)
    page = page.replace('data-auth="checking"', 'data-auth="authenticated"', 1)

    styles = "".join(
        f'<style data-asset="{name}">{(STATIC / name).read_text(encoding="utf-8")}</style>'
        for name in ("styles.css", "ui-system.css")
    )

    app_src = (STATIC / "app.js").read_text(encoding="utf-8")
    anchor_str = "globalThis.__AGY_ADVISOR_API__ = exportedAdvisorApi;"
    assert anchor_str in app_src, "Could not locate advisor export anchor in app.js"
    injected_export = """globalThis.__AGY_ADVISOR_API__ = exportedAdvisorApi;
      globalThis.__AGY_V182_TEST__ = {
        bindEvents,
        scrollGuard,
        beginTurnScroll,
        enterUserFreeScroll,
        enterFollowTailScroll,
        followBottomIfAllowed,
        followTurnReadingPosition,
        finishTurnScroll,
        updateScrollBottomBtnState,
        updateScrollMsgStartBtnState,
        resolveMsgStartJumpTarget,
        jumpToCurrentMessageStart,
        applyLiveChatEventToCurrentState,
        updateSingleAssistantDom,
        renderMessages,
        setupWorkspaceLayoutObservers,
        applyWorkspaceLayoutMetrics,
        findMsg,
        state,
        els,
        ANSWER_READ_TOP_OFFSET,
      };"""
    app_src_test = app_src.replace(anchor_str, injected_export, 1).replace("</script", r"<\/script")
    ui_shell_src = (STATIC / "ui-shell.js").read_text(encoding="utf-8").replace("</script", r"<\/script")
    marked_src = (STATIC / "vendor" / "marked.min.js").read_text(encoding="utf-8").replace("</script", r"<\/script")

    scripts = (
        "<script>window.__AGY_EXPORT_ADVISOR_FOR_TESTS__=true;window.__AGY_SKIP_AUTO_INIT__=true;</script>"
        f"<script>{marked_src}</script>"
        f"<script>{ui_shell_src}</script>"
        f"<script>{app_src_test}</script>"
    )
    page = page.replace("</head>", styles + "</head>").replace("</body>", scripts + "</body>")
    payload = json.dumps(page).replace("<", r"\u003c")

    fixture = tmp_path / "v182_scroll_msg_start.html"
    fixture.write_text(
        '<!doctype html><meta charset="utf-8"><pre id="report">PENDING</pre>'
        f"<script>const workspacePage={payload};\n{checks}</script>",
        encoding="utf-8",
    )

    result = subprocess.run(
        [
            browser,
            "--headless=new",
            "--disable-gpu",
            "--no-first-run",
            "--disable-extensions",
            "--disable-background-networking",
            "--no-proxy-server",
            "--virtual-time-budget=12000",
            f"--user-data-dir={tmp_path / 'profile'}",
            "--dump-dom",
            fixture.as_uri(),
        ],
        capture_output=True,
        encoding="utf-8",
        errors="replace",
        timeout=45,
        **subprocess_hidden_kwargs(),
    )
    assert result.returncode == 0, result.stderr
    match = re.search(r'<pre id="report">(.*?)</pre>', result.stdout)
    assert match and match[1] != "PENDING", result.stderr[-3000:]
    report = json.loads(html.unescape(match[1]))
    assert "error" not in report, report
    return report["result"]


def test_v182_markup_css_cache_and_vm_safety():
    html_src = (STATIC / "index.html").read_text(encoding="utf-8")
    sw_src = (STATIC / "sw.js").read_text(encoding="utf-8")

    # Button exists directly before #scrollBottomBtn with shared base class
    idx_start = html_src.index('id="scrollMsgStartBtn"')
    idx_bottom = html_src.index('id="scrollBottomBtn"')
    assert idx_start < idx_bottom
    between = html_src[idx_start:idx_bottom]
    assert 'class="scroll-bottom-btn scroll-msg-start-btn hidden"' in between
    assert between.count("<button") == 1  # only the opening tag of #scrollBottomBtn itself

    # Cache version >= 182 and synchronized across sw.js and index.html
    m_cache = re.search(r'CACHE_NAME\s*=\s*"agy-hub-v(\d+)"', sw_src)
    assert m_cache and int(m_cache[1]) >= 182, sw_src[:200]
    ver = m_cache[1]
    for asset in ("styles.css", "ui-system.css", "ui-shell.js", "app.js"):
        assert f"/static/{asset}?v={ver}" in sw_src
        assert f"/static/{asset}?v={ver}" in html_src

    # CSS layers & !important budget strictly preserved
    ui_css, blocks = top_level_blocks("ui-system.css")
    assert blocks == [
        "@layer tokens",
        "@layer primitives",
        "@layer shell",
        "@layer components",
        "@layer utilities",
    ]
    cleaned = re.sub(r"/\*[\s\S]*?\*/", "", ui_css)
    assert len(re.findall(r"!\s*important\b", cleaned, flags=re.IGNORECASE)) <= 1
    assert "#scrollMsgStartBtn.scroll-msg-start-btn" in ui_css
    assert ":has(+ #scrollBottomBtn:not(.hidden))" in ui_css

    # Syntax check on app.js + VM safety check
    syntax = subprocess.run(
        ["node", "--check", str(STATIC / "app.js")],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        timeout=20,
        **subprocess_hidden_kwargs(),
    )
    assert syntax.returncode == 0, syntax.stderr

    parser = ShellParser()
    parser.feed(html_src)
    parser.close()
    run_node("v182-vm", parser.ids, script=NODE_VM_CHECKS)


def test_scroll_msg_start_btn_and_reading_guard_in_chromium(tmp_path):
    results = _run_v182_chromium(tmp_path, BROWSER_CHECKS)
    assert len(results) == 3
    for entry in results:
        assert len(entry["profiles"]) == 2
        for prof in entry["profiles"]:
            assert 6.5 <= prof["stackGap"] <= 9.5, (entry, prof)
            assert 10.0 <= prof["freshTopInView"] <= 26.0, (entry, prof)
            assert prof["distRemaining"] > 300, (entry, prof)
