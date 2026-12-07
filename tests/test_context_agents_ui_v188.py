"""Regression suite v188: Context Agents (`hub_agents`) composer button, popover opacity,
Variant 6 design tokens and desktop/mobile geometry."""
from __future__ import annotations

import html
import json
import re
import subprocess
from pathlib import Path

import pytest

from app.config import subprocess_hidden_kwargs
from test_frontend_contracts import STATIC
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

function parseColorAlpha(colorStr) {
  const s = String(colorStr || "").trim().toLowerCase();
  if (!s || s === "transparent") return 0;
  const mRgba = s.match(/^rgba\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*,\s*([\d.]+)\s*\)$/);
  if (mRgba) return parseFloat(mRgba[1]);
  if (/^rgb\(\s*[\d.]+\s*,\s*[\d.]+\s*,\s*[\d.]+\s*\)$/.test(s)) return 1;
  const mModern = s.match(/^rgba?\([^/]+\/\s*([\d.]+)(%?)\s*\)$/);
  if (mModern) {
    const val = parseFloat(mModern[1]);
    return mModern[2] === "%" ? val / 100 : val;
  }
  return 0;
}

function flushLayout(win, doc) {
  void doc.body.offsetHeight;
  return new Promise(resolve => win.setTimeout(resolve, 16));
}

function runViewportScenario(width, height, isMobile) {
  return new Promise((resolve, reject) => {
    const iframe = document.createElement("iframe");
    iframe.style.cssText =
      "border:0;position:absolute;left:0;top:0;width:" + width + "px;height:" + height + "px";
    iframe.onload = async () => {
      const w = iframe.contentWindow;
      const d = iframe.contentDocument;
      const api = w.__AGY_ADVISOR_API__;
      const get = id => d.getElementById(id);
      const rect = el => el.getBoundingClientRect();
      let stage = width + "x" + height;

      try {
        check(Boolean(api), "Missing __AGY_ADVISOR_API__");
        for (const fn of [
          "toggleChatAgentsPopover",
          "closeChatAgentsPopover",
          "renderChatAgentsPopover",
          "repositionChatAgentsPopover",
          "renderActiveAgentsBar",
          "bindHubAgentsEvents",
        ]) {
          check(typeof api[fn] === "function", "Missing exported helper: " + fn);
        }

        const noAnim = d.createElement("style");
        noAnim.textContent = "*, *::before, *::after { transition: none !important; animation: none !important; }";
        d.head.appendChild(noAnim);

        api.bindHubAgentsEvents();

        const composerSection = get("composerSection");
        const composerBox = get("composerBox");
        const leftTools = composerBox.querySelector(".composer-left-tools");
        const attachBtn = get("attachFileBtn");
        const mentionBtn = get("mentionChatBtn");
        const agentsBtn = get("chatAgentsBtn");
        const agentsCount = get("chatAgentsBtnCount");
        const activeAgentsBar = get("activeAgentsBar");
        const promptInput = get("promptInput");
        const voiceBtn = get("voiceBtn");
        const liveVoiceBtn = get("liveVoiceBtn");
        const sendBtn = get("sendBtn");
        const popover = get("chatAgentsPopover");
        const modelPickerMenu = get("modelPickerMenu");

        check(
          composerSection && composerBox && leftTools && attachBtn && mentionBtn &&
          agentsBtn && agentsCount && activeAgentsBar && promptInput &&
          voiceBtn && liveVoiceBtn && sendBtn && popover,
          "Missing core composer or context-agents DOM elements"
        );

        composerSection.classList.remove("hidden");
        mentionBtn.classList.remove("hidden");
        agentsBtn.classList.remove("hidden");
        liveVoiceBtn.classList.remove("hidden");
        get("welcomeState")?.classList.add("hidden");

        const svgIco = agentsBtn.querySelector("svg.chat-agents-ico");
        check(Boolean(svgIco), "#chatAgentsBtn must render monochrome vector SVG icon");
        check(!agentsBtn.textContent.includes("\uD83E\uDDE9"), "#chatAgentsBtn must not contain emoji glyph");

        const themeReports = [];
        for (const theme of ["dark", "light"]) {
          stage = width + "x" + height + "/" + theme;
          d.documentElement.dataset.theme = theme;
          d.documentElement.dataset.palette = "emerald";

          api.closeChatAgentsPopover();
          api.state.activeChatId = "c-chat-1";
          api.state.activeChat = { id: "c-chat-1", kind: "chat", title: "Agents layout check", active_agent_ids: [] };
          api.state.hubAgents.loaded = true;
          api.state.hubAgents.list = [];
          api.renderActiveAgentsBar();

          await flushLayout(w, d);

          // 1) Composer buttons geometry
          stage = width + "x" + height + "/" + theme + "/composer-geometry";
          check(
            d.documentElement.scrollWidth <= w.innerWidth,
            "Horizontal document overflow: " + d.documentElement.scrollWidth + " > " + w.innerWidth
          );
          const boxR = rect(composerBox);
          const leftR = rect(leftTools);
          const attachR = rect(attachBtn);
          const mentionR = rect(mentionBtn);
          const agentsR = rect(agentsBtn);
          const inputR = rect(promptInput);
          const voiceR = rect(voiceBtn);
          const liveR = rect(liveVoiceBtn);
          const sendR = rect(sendBtn);

          const assertInside = (label, r, bounds) => {
            check(
              r.width > 0 && r.height > 0 &&
              r.left >= bounds.left - 0.5 && r.right <= bounds.right + 0.5 &&
              r.top >= bounds.top - 0.5 && r.bottom <= bounds.bottom + 0.5,
              label + " outside bounds: rect=" + JSON.stringify(r) + " bounds=" + JSON.stringify(bounds)
            );
          };

          if (!isMobile) {
            for (const [label, r] of [
              ["attachFileBtn", attachR],
              ["mentionChatBtn", mentionR],
              ["chatAgentsBtn", agentsR],
              ["promptInput", inputR],
            ]) {
              assertInside(label, r, boxR);
            }
            const midA = attachR.top + attachR.height / 2;
            const midM = mentionR.top + mentionR.height / 2;
            const midG = agentsR.top + agentsR.height / 2;
            check(
              Math.abs(midA - midM) <= 1.5 && Math.abs(midA - midG) <= 1.5,
              "Desktop left buttons misaligned vertically: " + [midA, midM, midG].join(", ")
            );
            check(
              attachR.right <= mentionR.left + 0.5 && mentionR.right <= agentsR.left + 0.5,
              "Desktop left buttons overlap horizontally"
            );
            check(
              agentsR.right <= inputR.left + 0.1,
              "#chatAgentsBtn overlaps #promptInput: agents.right=" + agentsR.right + " input.left=" + inputR.left
            );
            check(
              leftR.width < 106,
              ".composer-left-tools must be narrower than 106px on desktop, got " + leftR.width
            );
          } else {
            const mobileRowButtons = [
              ["attachFileBtn", attachR],
              ["mentionChatBtn", mentionR],
              ["chatAgentsBtn", agentsR],
              ["voiceBtn", voiceR],
              ["liveVoiceBtn", liveR],
              ["sendBtn", sendR],
            ];
            const vpBounds = { left: 0, top: 0, right: width, bottom: height };
            const baseMid = attachR.top + attachR.height / 2;
            let prevRight = -1;
            for (const [label, r] of mobileRowButtons) {
              assertInside(label, r, boxR);
              assertInside(label + "(vp)", r, vpBounds);
              const mid = r.top + r.height / 2;
              check(
                Math.abs(mid - baseMid) <= 1.5,
                "Mobile button wrapped onto another row (" + label + "): mid=" + mid + " baseMid=" + baseMid
              );
              check(
                Math.abs(r.height - attachR.height) <= 1.0,
                "Mobile button height mismatch (" + label + "): " + r.height + " vs " + attachR.height
              );
              check(
                r.left >= prevRight - 0.5,
                "Mobile button overlap at " + label + ": left=" + r.left + " prevRight=" + prevRight
              );
              prevRight = r.right;
            }
          }

          // 2) Open empty popover -> check opacity, border, scope, icons, position above button
          stage = width + "x" + height + "/" + theme + "/popover-empty";
          if (modelPickerMenu) modelPickerMenu.classList.remove("hidden");
          await api.toggleChatAgentsPopover();
          await flushLayout(w, d);

          check(!popover.classList.contains("hidden"), "#chatAgentsPopover failed to open");
          check(agentsBtn.getAttribute("aria-expanded") === "true", "aria-expanded must be true when open");
          if (modelPickerMenu) {
            check(modelPickerMenu.classList.contains("hidden"), "Opening agents popover must close #modelPickerMenu");
          }

          const popStyle = w.getComputedStyle(popover);
          const bgAlpha = parseColorAlpha(popStyle.backgroundColor);
          const borderTop = parseFloat(popStyle.borderTopWidth || "0");
          check(
            popStyle.backgroundColor !== "rgba(0, 0, 0, 0)" &&
            popStyle.backgroundColor !== "transparent" &&
            bgAlpha === 1,
            "#chatAgentsPopover background must be fully opaque, got: " + popStyle.backgroundColor + " (alpha=" + bgAlpha + ")"
          );
          check(
            borderTop >= 1,
            "#chatAgentsPopover borderTopWidth must be >= 1px, got: " + popStyle.borderTopWidth
          );
          check(
            popStyle.opacity === "1",
            "#chatAgentsPopover opacity must be 1, got: " + popStyle.opacity
          );

          const emptyScope = popover.querySelector(".cap-pop-scope");
          check(emptyScope && emptyScope.textContent.trim() === "Для чата", "Expected concise scope 'Для чата'");
          check(Boolean(emptyScope.getAttribute("title")), "Scope badge must have descriptive title");
          check(Boolean(popover.querySelector(".cap-pop-title svg.ui-ico")), "Popover title must use SVG icon");
          check(Boolean(popover.querySelector('[data-agents-pop-studio="1"] svg.ui-ico')), "Studio button must use SVG icon");
          check(Boolean(popover.querySelector(".cap-pop-empty")), "Empty hint box missing");

          const emptyPopR = rect(popover);
          const btnR1 = rect(agentsBtn);
          check(
            emptyPopR.bottom <= btnR1.top + 0.5,
            "Empty popover overlaps or sits below #chatAgentsBtn: pop.bottom=" + emptyPopR.bottom + " btn.top=" + btnR1.top
          );
          check(overlapArea(emptyPopR, btnR1) === 0, "Empty popover overlapArea with #chatAgentsBtn must be 0");
          check(
            emptyPopR.left >= -0.5 && emptyPopR.right <= width + 0.5 &&
            emptyPopR.top >= -0.5 && emptyPopR.bottom <= height + 0.5,
            "Empty popover escaped viewport: " + JSON.stringify(emptyPopR)
          );

          // 3) Re-render popover with agents list + project override reset button -> auto-reposition
          stage = width + "x" + height + "/" + theme + "/popover-populated";
          api.state.hubAgents.list = [
            { id: "ag-tg", name: "Telegram Bot API", icon: "✈️", docs_chunks_count: 142, has_external_mcp: false, mcp_mode: "none" },
            { id: "ag-aio", name: "Aiogram 3", icon: "🤖", docs_chunks_count: 88, has_external_mcp: false, mcp_mode: "none" },
            { id: "ag-ctx7", name: "Context7 Docs", icon: "📚", docs_chunks_count: 0, has_external_mcp: true, mcp_mode: "http" },
          ];
          api.state.activeChatId = "c-proj-1";
          api.state.activeChat = {
            id: "c-proj-1",
            kind: "project",
            project_name: "DemoProj",
            title: "Project tab",
            active_agent_ids: ["ag-tg"],
          };
          api.renderActiveAgentsBar();
          api.renderChatAgentsPopover();
          await flushLayout(w, d);

          check(agentsBtn.classList.contains("has-active-agents"), "#chatAgentsBtn must have .has-active-agents");
          check(!agentsCount.classList.contains("hidden") && agentsCount.textContent.trim() === "1", "Count badge must show 1");
          check(!activeAgentsBar.classList.contains("hidden"), "#activeAgentsBar must be visible");

          const projScope = popover.querySelector(".cap-pop-scope");
          check(projScope && projScope.textContent.trim() === "Свой набор", "Expected concise scope 'Свой набор'");
          check(Boolean(popover.querySelector('[data-agents-pop-reset="1"]')), "Reset button missing for explicit override");
          check(popover.querySelectorAll(".cap-pop-item").length === 3, "Expected 3 agent items in popover");

          const fullPopR = rect(popover);
          const btnR2 = rect(agentsBtn);
          check(
            fullPopR.height > emptyPopR.height,
            "Populated popover should be taller than empty popover"
          );
          check(
            fullPopR.bottom <= btnR2.top + 0.5,
            "Populated popover overlaps #chatAgentsBtn after re-render: pop.bottom=" + fullPopR.bottom + " btn.top=" + btnR2.top
          );
          check(overlapArea(fullPopR, btnR2) === 0, "Populated popover overlapArea with #chatAgentsBtn must be 0");
          check(
            fullPopR.left >= -0.5 && fullPopR.right <= width + 0.5 &&
            fullPopR.top >= -0.5 && fullPopR.bottom <= height + 0.5,
            "Populated popover escaped viewport: " + JSON.stringify(fullPopR)
          );

          // 4) Escape closes popover and resets aria-expanded + focus
          stage = width + "x" + height + "/" + theme + "/escape-close";
          d.dispatchEvent(new w.KeyboardEvent("keydown", { key: "Escape", bubbles: true, cancelable: true }));
          check(popover.classList.contains("hidden"), "Escape did not hide #chatAgentsPopover");
          check(agentsBtn.getAttribute("aria-expanded") === "false", "Escape did not reset aria-expanded to false");
          check(api.state.hubAgents.popoverOpen === false, "Escape did not reset state.hubAgents.popoverOpen");
          check(d.activeElement === agentsBtn, "Escape did not restore focus to #chatAgentsBtn");

          themeReports.push({
            theme,
            bg: popStyle.backgroundColor,
            borderTop,
            leftToolsWidth: Math.round(leftR.width * 10) / 10,
            btnGapToInput: Math.round((inputR.left - agentsR.right) * 10) / 10,
            popGapAboveBtn: Math.round((btnR2.top - fullPopR.bottom) * 10) / 10,
          });
        }

        resolve({ viewport: width + "x" + height, profiles: themeReports });
      } catch (err) {
        reject(new Error(stage + ": " + (err && err.message ? err.message : String(err))));
      } finally {
        iframe.remove();
      }
    };
    iframe.srcdoc = workspacePage;
    document.body.appendChild(iframe);
  });
}

(async () => {
  const result = [];
  result.push(await runViewportScenario(1440, 900, false));
  result.push(await runViewportScenario(390, 844, true));
  document.getElementById("report").textContent = JSON.stringify({ result });
})().catch(err => {
  document.getElementById("report").textContent = JSON.stringify({ error: err && err.message ? err.message : String(err) });
});
"""


def _run_v188_chromium(tmp_path, checks):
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
    scripts = (
        "<script>"
        "window.__AGY_EXPORT_ADVISOR_FOR_TESTS__=true;"
        "window.__AGY_SKIP_AUTO_INIT__=true;"
        "</script>"
    )
    for name in ("ui-shell.js", "app.js"):
        code = (STATIC / name).read_text(encoding="utf-8").replace("</script", r"<\/script")
        scripts += f"<script>{code}</script>"

    page = page.replace("</head>", styles + "</head>").replace("</body>", scripts + "</body>")
    payload = json.dumps(page).replace("<", r"\u003c")
    fixture = tmp_path / "v188_agents_ui.html"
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
            "--virtual-time-budget=8000",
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


def test_v188_css_tokens_layers_markup_and_cache():
    ui_css, blocks = top_level_blocks("ui-system.css")
    assert blocks == [
        "@layer tokens",
        "@layer primitives",
        "@layer shell",
        "@layer components",
        "@layer utilities",
    ]
    cleaned_css = re.sub(r"/\*[\s\S]*?\*/", "", ui_css)
    assert len(re.findall(r"!\s*important\b", cleaned_css, flags=re.IGNORECASE)) <= 1

    # Nonexistent design-system tokens must be completely absent from ui-system.css
    for forbidden in (
        "var(--surface",
        "var(--bg-panel",
        "var(--surface-2",
        "var(--bg-soft",
        "var(--border)",
        "var(--text)",
    ):
        assert forbidden not in cleaned_css, f"Forbidden CSS variable found in ui-system.css: {forbidden}"

    assert "#chatAgentsPopover.chat-agents-popover" in cleaned_css
    assert "#composerBox .composer-left-tools" in cleaned_css

    html_src = (STATIC / "index.html").read_text(encoding="utf-8")
    idx_left = html_src.index('<div class="composer-left-tools">')
    idx_prompt = html_src.index('id="promptInput"')
    assert idx_left < idx_prompt
    left_block = html_src[idx_left:idx_prompt]
    for elem_id in ("fileUploadInput", "attachFileBtn", "mentionChatBtn", "chatAgentsBtn", "chatAgentsBtnCount"):
        assert f'id="{elem_id}"' in left_block, f"{elem_id} must be inside .composer-left-tools"
    assert "chat-agents-ico" in left_block
    assert "🧩" not in left_block

    m_settings_btn = re.search(
        r'<button[^>]*id="openAgentsModalFromSettingsBtn"[^>]*>(.*?)</button>',
        html_src,
        flags=re.S,
    )
    assert m_settings_btn, "Missing #openAgentsModalFromSettingsBtn"
    assert "btn-sm" in m_settings_btn.group(0)
    assert m_settings_btn.group(1).strip() == "Настроить агентов →"

    # Cache version >= 188 synchronized across sw.js and index.html
    sw_src = (STATIC / "sw.js").read_text(encoding="utf-8")
    m_cache = re.search(r'CACHE_NAME\s*=\s*"agy-hub-v(\d+)"', sw_src)
    assert m_cache and int(m_cache[1]) >= 188, sw_src[:200]
    ver = m_cache[1]
    for asset in ("styles.css", "ui-system.css", "ui-shell.js", "app.js"):
        assert f"/static/{asset}?v={ver}" in sw_src
        assert f"/static/{asset}?v={ver}" in html_src

    syntax = subprocess.run(
        ["node", "--check", str(STATIC / "app.js")],
        cwd=ROOT,
        capture_output=True,
        encoding="utf-8",
        timeout=20,
        **subprocess_hidden_kwargs(),
    )
    assert syntax.returncode == 0, syntax.stderr


def test_context_agents_ui_geometry_and_popover_in_chromium(tmp_path):
    results = _run_v188_chromium(tmp_path, BROWSER_CHECKS)
    assert len(results) == 2
    by_vp = {entry["viewport"]: entry["profiles"] for entry in results}
    assert set(by_vp.keys()) == {"1440x900", "390x844"}
    for vp, profiles in by_vp.items():
        assert len(profiles) == 2, (vp, profiles)
        for prof in profiles:
            assert prof["borderTop"] >= 1, (vp, prof)
            assert prof["popGapAboveBtn"] >= 4, (vp, prof)
            if vp == "1440x900":
                assert prof["leftToolsWidth"] < 106, prof
                assert prof["btnGapToInput"] >= 0, prof
