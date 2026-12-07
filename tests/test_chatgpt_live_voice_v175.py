"""
Isolated automated test suite for ZeroHub v=175 — Unified ChatGPT Voice
(`OpenAI Speech-to-Speech`, 24 kHz PCM16, 0% GPU) with Live Weather, Web Search & Project Tools.

1. Legacy elimination & capabilities / RBAC / Fernet encryption:
   - `app/live_voice_engine.py` is deleted and not importable,
   - `GET /api/voice/live-capabilities` returns ONLY `chatgpt_voice` & `chatgpt_voice_mini`
     and the 8 native OpenAI ChatGPT voices led by `marin`,
   - Fernet encryption on disk (raw `sk-...` never appears in SQLite dump),
   - Server `.env` `OPENAI_API_KEY` is admin-only fallback and NEVER leaks to non-admin users,
   - `POST /api/voice/native-config/test` validates connectivity against loopback mock server.
2. E2E Scenario 1 (Out-of-the-Box via OpenRouter `openai/gpt-audio` + Live Weather in Irkutsk):
   - User configures ONLY OpenRouter (with `max_price_per_m = 2.0`, which MUST NOT block audio
     and MUST NOT appear in `provider.max_price`),
   - `/ws/voice` (`live_call=True`) runs CPU `StreamingVoiceVad` -> packages 16 kHz mono WAV
     `input_audio` -> mock OpenRouter triggers `get_live_weather({"location": "Иркутск"})` ->
     loopback Open-Meteo mock returns Irkutsk temperature -> mock OpenRouter streams SSE
     `delta.audio.data` (24 kHz PCM16) + `delta.audio.transcript`,
   - Client receives binary `b"NA"` frames, background local ASR updates user card in SQLite,
     assistant message saves `tool_step` `get_live_weather` + Irkutsk weather answer without
     mutating `chat.model`, and `openrouter_logs` records `purpose="live_voice"`.
3. OpenRouter Voice HTTP-400 fallback (`marin` -> `ash`) & Barge-In (`>= 180 ms` speech):
   - Verifies transparent fallback when `marin` is rejected with HTTP 400,
   - Verifies immediate stream cancellation + `native_interrupted` when user speaks over AI.
4. E2E Scenario 2 (Direct `OpenAI Realtime` + `web_search` + Zero-Trust `read_project_file` + Barge-In):
   - Direct key routes automatically to `wss://.../v1/realtime` (`gpt-realtime`, `marin`, `semantic_vad`),
   - Verifies `16 kHz -> 24 kHz` NumPy resampling, `web_search` (DDG + Wikipedia fallback),
     valid `read_project_file` (with secret redaction), blocked `../.env` traversal, binary `b"NA"`
     audio delivery, clean SQLite sync (without touching `chat.model`), and instant `native_interrupted`.
5. Headless Chromium UI & CSS / PWA contracts (`1440x900`, `390x844`, `dark` / `light`):
   - `#liveVoiceBar` has 2 ChatGPT Voice models, 8 voices starting with `Marin`, `#liveVoiceRateBtn`
     hidden, `b"NA"` decoder works and drops stale `turn_seq`, unconfigured toast shows settings action,
   - `#settingsNativeAudioCard` has zero Gemini inputs, accurate 3-state status badge, zero overflow,
   - `styles.css` untouched (`97` `!important`), `ui-system.css` strictly `1` `!important`, cache `v175`.

Runs 100% inside `tempfile.TemporaryDirectory()` on loopback `127.0.0.1` — NEVER touches live
`data/hub.db` or external internet.
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
import wave
from pathlib import Path
from typing import Any
from unittest.mock import patch

from aiohttp import web
import numpy as np

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.test_ui_workspace_minimal_v142 import run_workspace_chromium  # noqa: E402


def _unlink_test_junctions(root: Path) -> None:
    if not root.exists():
        return
    for p in sorted(root.rglob("*"), key=lambda x: len(x.parts), reverse=True):
        try:
            if hasattr(os.path, "isjunction") and os.path.isjunction(p):
                os.rmdir(p)
            elif p.is_symlink() and p.is_dir():
                os.rmdir(p)
        except Exception:
            pass


def _make_pcm16le_sine(sample_rate: int, duration_ms: int, freq_hz: float = 440.0, amp: float = 0.28) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    t = np.arange(n, dtype=np.float32) / float(sample_rate)
    sig = amp * np.sin(2.0 * np.pi * freq_hz * t)
    return np.clip(np.rint(sig * 32767.0), -32768.0, 32767.0).astype("<i2").tobytes()


def _make_pcm16le_silence(sample_rate: int, duration_ms: int) -> bytes:
    n = int(sample_rate * duration_ms / 1000)
    return b"\x00\x00" * n


class _BinaryAsgiWebSocketSession:
    """In-memory ASGI WebSocket client supporting both JSON and raw binary frames."""

    def __init__(self, app: Any, path_with_query: str) -> None:
        if "?" in path_with_query:
            self._path, self._query = path_with_query.split("?", 1)
        else:
            self._path, self._query = path_with_query, ""
        self._app = app
        self._in_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._out_q: asyncio.Queue[dict[str, Any]] = asyncio.Queue()
        self._task: asyncio.Task[Any] | None = None
        self.accepted = False
        self.close_code: int | None = None

    async def __aenter__(self) -> "_BinaryAsgiWebSocketSession":
        scope = {
            "type": "websocket",
            "asgi": {"version": "3.0"},
            "scheme": "ws",
            "path": self._path,
            "raw_path": self._path.encode("ascii"),
            "query_string": self._query.encode("ascii"),
            "headers": [(b"host", b"127.0.0.1:8080")],
            "client": ("127.0.0.1", 52701),
            "server": ("127.0.0.1", 8080),
            "subprotocols": [],
        }
        await self._in_q.put({"type": "websocket.connect"})

        async def _receive() -> dict[str, Any]:
            return await self._in_q.get()

        async def _send(msg: dict[str, Any]) -> None:
            await self._out_q.put(msg)

        self._task = asyncio.create_task(self._app(scope, _receive, _send))
        first = await asyncio.wait_for(self._out_q.get(), timeout=5.0)
        if first.get("type") == "websocket.accept":
            self.accepted = True
        elif first.get("type") == "websocket.close":
            self.close_code = int(first.get("code") or 1000)
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        await self.close()

    async def send_json(self, data: dict[str, Any]) -> None:
        await self._in_q.put({"type": "websocket.receive", "text": json.dumps(data)})

    async def send_bytes(self, raw: bytes) -> None:
        await self._in_q.put({"type": "websocket.receive", "bytes": raw})

    async def recv_any(self, timeout: float = 5.0) -> tuple[str, Any]:
        msg = await asyncio.wait_for(self._out_q.get(), timeout=timeout)
        if msg["type"] == "websocket.send":
            if msg.get("bytes") is not None:
                return "bytes", bytes(msg["bytes"])
            return "json", json.loads(msg.get("text") or "{}")
        if msg["type"] == "websocket.close":
            self.close_code = int(msg.get("code") or 1000)
            return "close", msg
        raise AssertionError(f"Unexpected ASGI WS message: {msg}")

    async def close(self) -> None:
        if self._task and not self._task.done():
            await self._in_q.put({"type": "websocket.disconnect", "code": 1000})
            try:
                await asyncio.wait_for(self._task, timeout=3.0)
            except Exception:
                self._task.cancel()


async def _start_loopback_app(app: web.Application) -> tuple[web.AppRunner, str]:
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = int(site._server.sockets[0].getsockname()[1])
    return runner, f"http://127.0.0.1:{port}"


BROWSER_CHATGPT_VOICE_CHECKS = r"""
function check(ok, message) { if (!ok) throw new Error(message); }

async function runProfile(width, height) {
  const frame = document.createElement("iframe");
  frame.style.cssText = "position:absolute;border:0;width:" + width + "px;height:" + height + "px";
  const ready = new Promise(resolve => { frame.onload = resolve; });
  frame.srcdoc = workspacePage;
  document.body.append(frame);
  await ready;
  let profile = width + "x" + height;
  try {
    const w = frame.contentWindow, d = frame.contentDocument;
    try { w.localStorage.clear(); } catch {}
    const api = w.__AGY_ADVISOR_API__;
    const get = id => d.getElementById(id);

    // 1. Verify legacy Gemini elements are completely gone from DOM
    for (const removedId of [
      "nativeGeminiKeyInput",
      "nativeGeminiMaskPill",
      "nativeGeminiVoiceSelect",
      "testNativeGeminiBtn",
      "clearNativeGeminiKeyBtn",
    ]) {
      check(get(removedId) === null, "Legacy Gemini element still exists: " + removedId);
    }

    // 2. Verify #liveVoiceBar controls: 2 ChatGPT models, 8 voices starting with Marin, hidden rate button
    api.populateLiveVoiceModelSelect();
    api.syncLiveVoiceControlsUI();
    const modelSel = get("liveVoiceModelSelect");
    const optVals = Array.from(modelSel.options).map(o => o.value);
    check(
      optVals.length === 2 && optVals[0] === "chatgpt_voice" && optVals[1] === "chatgpt_voice_mini",
      "Expected exactly 2 ChatGPT Voice models, got: " + JSON.stringify(optVals)
    );
    check(get("liveVoiceVoiceBtn").textContent.includes("Marin"), "Default voice button must be Marin");
    check(get("liveVoiceRateBtn").classList.contains("hidden"), "#liveVoiceRateBtn must remain hidden");

    // 3. Verify unconfigured toast with settings action when neither OpenRouter nor OpenAI is set
    api.state.token = "offline-token";
    api.state.liveCall.nativeCapabilities.loaded = true;
    api.state.liveCall.nativeCapabilities.voiceReady = false;
    api.state.liveCall.nativeCapabilities.openaiRealtime = false;
    api.state.liveCall.nativeCapabilities.openrouterAudio = false;
    w.navigator.mediaDevices = { getUserMedia: async () => { throw new Error("should not call gUM"); } };
    await api.startLiveVoiceCall();
    const toastAction = d.querySelector("#toastContainer .toast-action-btn");
    check(Boolean(toastAction), "Missing settings action button on unconfigured ChatGPT Voice toast");

    // 4. Verify binary "NA" frame parser (24 kHz) and stale turn_seq rejection after native_interrupted
    const sampleRatesSeen = [];
    const startedSources = [];
    const stoppedSources = [];
    const fakeGain = { gain: { value: 1 }, connect() {} };
    const fakeCtx = {
      state: "running",
      currentTime: 1.0,
      resume: async () => {},
      createBuffer(channels, length, sampleRate) {
        sampleRatesSeen.push({ channels, length, sampleRate });
        const arr = new Float32Array(length);
        return {
          duration: length / sampleRate,
          getChannelData: () => arr,
          _data: arr,
        };
      },
      createBufferSource() {
        const src = {
          buffer: null,
          onended: null,
          connect() {},
          start(when) { startedSources.push({ when, len: src.buffer ? src.buffer.getChannelData(0).length : 0 }); },
          stop() { stoppedSources.push(true); },
          disconnect() {},
        };
        return src;
      },
    };

    api.state.liveCall.active = true;
    api.state.liveCall.turboModel = "chatgpt_voice";
    api.state.liveCall.playbackCtx = fakeCtx;
    api.state.liveCall.playbackGain = fakeGain;
    api.state.liveCall.nativeMinTurnSeq = 1;
    api.state.liveCall.nativeFirstChunkOfTurn = true;
    api.state.liveCall.nextStartTime = 0;

    function makeNaFrame(turnSeq, int16Values) {
      const buf = new ArrayBuffer(4 + int16Values.length * 2);
      const dv = new DataView(buf);
      dv.setUint8(0, 0x4e);
      dv.setUint8(1, 0x41);
      dv.setUint16(2, turnSeq, false);
      for (let i = 0; i < int16Values.length; i++) {
        dv.setInt16(4 + i * 2, int16Values[i], true);
      }
      return buf;
    }

    const frame1 = makeNaFrame(1, [0, 16384, -16384, 32767]);
    const parsed1 = api.parseNativeAudioBinaryFrame(frame1);
    check(parsed1 && parsed1.turnSeq === 1 && parsed1.samples.length === 4, "binary NA frame parse failed");
    check(Math.abs(parsed1.samples[1] - 0.5) < 0.002, "PCM Int16LE scaling mismatch");

    check(api.handleNativeAudioBinaryFrame(frame1) === true, "valid turn_seq=1 frame rejected");
    check(sampleRatesSeen.length === 1 && sampleRatesSeen[0].sampleRate === 24000, "24 kHz sample rate expected");
    check(startedSources.length === 1 && startedSources[0].when >= 1.03, "35 ms micro-buffer missing");

    // Weather tool call status label
    api.handleNativeVoiceJsonMessage({ type: "native_tool_call", name: "get_live_weather", status: "running" });
    check(get("liveVoiceSubtitle").textContent.includes("погод"), "Weather tool status subtitle missing");

    // Native Barge-In interrupts turn 1 -> raises nativeMinTurnSeq to 2
    api.handleNativeVoiceJsonMessage({ type: "native_interrupted", turn_seq: 2 });
    check(stoppedSources.length >= 1, "active source was not stopped on native_interrupted");
    check(api.state.liveCall.nativeMinTurnSeq === 2, "nativeMinTurnSeq did not advance to 2");
    check(api.state.liveCall.status === "listening", "status did not return to listening");

    // Stale frame dropped, fresh turn_seq=2 played
    check(api.handleNativeAudioBinaryFrame(makeNaFrame(1, [1000, 2000])) === false, "stale turn_seq=1 not dropped");
    check(api.handleNativeAudioBinaryFrame(makeNaFrame(2, [4000, -4000])) === true, "fresh turn_seq=2 not played");

    api.state.liveCall.active = false;
    api.state.liveCall.playbackCtx = null;
    api.state.liveCall.playbackGain = null;

    // 5. Verify #settingsNativeAudioCard 3 badge states, 8 OpenAI voices, save flow & zero overflow
    let putBodySeen = null;
    w.fetch = async (url, opts) => {
      if (url === "/api/voice/native-config" && opts && opts.method === "PUT") {
        putBodySeen = JSON.parse(opts.body || "{}");
        return new Response(JSON.stringify({
          ok: true,
          config: {
            is_enabled: true,
            has_openai_key: true,
            has_personal_openai_key: true,
            using_server_openai_env: false,
            has_openrouter_fallback: true,
            active_transport: "openai_realtime",
            openai_key_mask: "sk-••••7788",
            openai_voice: putBodySeen.openai_voice || "cedar",
          },
        }), { headers: { "Content-Type": "application/json" } });
      }
      return new Response("{}", { headers: { "Content-Type": "application/json" } });
    };

    api.state.currentUser = { id: "admin", username: "admin", display_name: "Admin", role: "admin" };
    api.bindSettingsTabs();
    api.applyRoleUI();

    const settings = get("settingsModal");
    const card = get("settingsNativeAudioCard");
    const body = settings.querySelector(".modal-body");
    const paneAi = get("settingsPaneAi");
    check(Boolean(card), "#settingsNativeAudioCard missing");
    check(card.textContent.includes("Голосовая система ChatGPT"), "Card title mismatch");

    // Check 4 .settings-or-card invariant
    check(
      get("settingsProvidersList").querySelectorAll(":scope > .settings-or-card").length === 4,
      "Expected strictly 4 .settings-or-card cards in #settingsProvidersList"
    );

    // Check voice dropdown has all 8 ChatGPT voices starting with marin
    const voiceOpts = Array.from(get("nativeOpenaiVoiceSelect").options).map(o => o.value);
    check(
      JSON.stringify(voiceOpts) === JSON.stringify(["marin", "cedar", "ash", "coral", "sage", "verse", "shimmer", "alloy"]),
      "Unexpected OpenAI voices in select: " + JSON.stringify(voiceOpts)
    );

    settings.classList.remove("hidden");
    api.switchSettingsTab("ai");

    // Badge state 1: Not configured
    api.renderNativeAudioSettingsCard({ is_enabled: true, has_openai_key: false, has_openrouter_fallback: false });
    check(get("nativeAudioStatusBadge").textContent === "Не настроен", "Expected 'Не настроен' badge");

    // Badge state 2: Ready via OpenRouter
    api.renderNativeAudioSettingsCard({ is_enabled: true, has_openai_key: false, has_openrouter_fallback: true });
    check(get("nativeAudioStatusBadge").textContent === "Готов (через OpenRouter)", "Expected OpenRouter ready badge");

    // Badge state 3: Save direct OpenAI key -> Direct OpenAI Realtime
    get("nativeOpenaiKeyInput").value = "sk-proj-" + "FakeUiOpenAiKey00007788";
    get("nativeOpenaiVoiceSelect").value = "cedar";
    await api.saveNativeAudioSettingsConfig();
    check(putBodySeen && putBodySeen.openai_voice === "cedar", "PUT /api/voice/native-config not sent");
    check(get("nativeOpenaiMaskPill").textContent.includes("sk-••••7788"), "OpenAI mask pill not updated");
    check(get("nativeAudioStatusBadge").textContent === "OpenAI Realtime (прямой)", "Expected direct OpenAI badge");
    check(get("nativeOpenaiKeyInput").value === "", "OpenAI key input not cleared after save");
    check(get("liveVoiceVoiceBtn").textContent.includes("Cedar"), "Voice button did not sync to Cedar");

    for (const theme of ["dark", "light"]) {
      profile = width + "x" + height + " " + theme;
      d.documentElement.dataset.theme = theme;
      check(body.scrollWidth <= body.clientWidth + 1, "settings body horizontal overflow");
      check(paneAi.scrollWidth <= paneAi.clientWidth + 1, "settingsPaneAi horizontal overflow");
      check(card.scrollWidth <= card.clientWidth + 1, "settingsNativeAudioCard horizontal overflow");
      check(d.documentElement.scrollWidth <= w.innerWidth, "document horizontal overflow");
    }
    return [width, height];
  } catch (err) {
    throw new Error(profile + ": " + err.message);
  } finally {
    frame.remove();
  }
}

(async () => {
  const out = [];
  for (const [w, h] of [[1440, 900], [390, 844]]) {
    out.push(await runProfile(w, h));
  }
  document.getElementById("report").textContent = JSON.stringify({ result: out });
})().catch(err => {
  document.getElementById("report").textContent = JSON.stringify({ error: err.message });
});
"""


class TestChatGptLiveVoiceV175(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hub_chatgpt_voice_v175_")
        self.tmp_root = Path(self._tmp.name).resolve()

        import app.config as config
        import app.database as database
        import app.native_live_audio as native_live_audio

        self._orig = {
            "DATA_DIR": config.DATA_DIR,
            "DB_PATH": config.DB_PATH,
            "USERS_DIR": config.USERS_DIR,
            "USER_WORKSPACES_DIR": config.USER_WORKSPACES_DIR,
            "PROJECTS_ROOT": config.PROJECTS_ROOT,
            "SHARED_PROJECTS_DIR": config.SHARED_PROJECTS_DIR,
            "CLI_HOMES_DIR": config.CLI_HOMES_DIR,
            "OPENAI_API_KEY": config.OPENAI_API_KEY,
            "db_DB_PATH": database.DB_PATH,
        }

        data_dir = self.tmp_root / "data"
        users_dir = self.tmp_root / "users"
        shared_dir = self.tmp_root / "shared_projects"
        admin_projs = users_dir / "admin" / "projects"
        for d in (data_dir, users_dir, shared_dir, admin_projs, data_dir / "cli_homes"):
            d.mkdir(parents=True, exist_ok=True)

        config.DATA_DIR = data_dir
        config.DB_PATH = data_dir / "hub.db"
        config.USERS_DIR = users_dir
        config.USER_WORKSPACES_DIR = users_dir
        config.PROJECTS_ROOT = admin_projs
        config.SHARED_PROJECTS_DIR = shared_dir
        config.CLI_HOMES_DIR = data_dir / "cli_homes"
        config.OPENAI_API_KEY = ""
        database.DB_PATH = config.DB_PATH
        database.invalidate_user_cache(None)
        database.invalidate_chat_list_cache(None)
        native_live_audio.LIVE_HTTP_POOL.clear_proxy_cache()

    async def asyncTearDown(self) -> None:
        import app.config as config
        import app.database as database
        import app.native_live_audio as native_live_audio

        await native_live_audio.LIVE_HTTP_POOL.close_all()
        config.DATA_DIR = self._orig["DATA_DIR"]
        config.DB_PATH = self._orig["DB_PATH"]
        config.USERS_DIR = self._orig["USERS_DIR"]
        config.USER_WORKSPACES_DIR = self._orig["USER_WORKSPACES_DIR"]
        config.PROJECTS_ROOT = self._orig["PROJECTS_ROOT"]
        config.SHARED_PROJECTS_DIR = self._orig["SHARED_PROJECTS_DIR"]
        config.CLI_HOMES_DIR = self._orig["CLI_HOMES_DIR"]
        config.OPENAI_API_KEY = self._orig["OPENAI_API_KEY"]
        database.DB_PATH = self._orig["db_DB_PATH"]
        database.invalidate_user_cache(None)
        database.invalidate_chat_list_cache(None)
        _unlink_test_junctions(self.tmp_root)
        self._tmp.cleanup()

    async def test_01_legacy_removed_capabilities_crypto_and_rbac(self) -> None:
        import app.config as config
        import app.database as database
        import app.main as main

        # 1) Legacy `app/live_voice_engine.py` must be physically deleted
        self.assertFalse((ROOT_DIR / "app" / "live_voice_engine.py").exists())
        self.assertFalse(hasattr(config, "GEMINI_API_KEY"))

        await database.init_db()
        admin_user = await database.get_user_by_id("admin")
        self.assertIsNotNone(admin_user)
        dev_user = await database.create_user(
            username="dev_cgpt_voice",
            display_name="Dev Voice",
            password="pass1234",
            role="developer",
        )

        server_oai_key = "sk-proj-" + "ServerAdminOnlyOpenAIKey99990001"
        personal_oai_key = "sk-proj-" + "PersonalDevOpenAIKey999900027788"
        or_key = "sk-or-v1-" + "0123456789abcdef0123456789abcdef"

        # 2) Admin-only .env fallback must NEVER leak to developer user
        with patch.object(config, "OPENAI_API_KEY", server_oai_key):
            adm_caps = await main.api_voice_live_capabilities(current_user=admin_user)
            self.assertTrue(adm_caps["voice_ready"])
            self.assertEqual(adm_caps["active_transport"], "openai_realtime")
            self.assertEqual([m["id"] for m in adm_caps["models"]], ["chatgpt_voice", "chatgpt_voice_mini"])
            self.assertEqual(
                adm_caps["voices"],
                ["marin", "cedar", "ash", "coral", "sage", "verse", "shimmer", "alloy"],
            )
            self.assertEqual(adm_caps["default_voice"], "marin")
            self.assertEqual(adm_caps["native_config"]["openai_key_mask"], "sk-••••0001")
            self.assertNotIn(server_oai_key, json.dumps(adm_caps))

            dev_caps = await main.api_voice_live_capabilities(current_user=dev_user)
            self.assertFalse(dev_caps["voice_ready"])
            self.assertEqual(dev_caps["active_transport"], "none")
            self.assertFalse(dev_caps["native_config"]["has_openai_key"])
            self.assertEqual(dev_caps["native_config"]["openai_key_mask"], "")

        # 3) Connecting OpenRouter alone makes ChatGPT Voice ready out-of-the-box!
        await database.upsert_user_openrouter_config(
            dev_user["id"],
            new_api_key=or_key,
            is_enabled=True,
            max_price_per_m=2.0,
        )
        dev_or_caps = await main.api_voice_live_capabilities(current_user=dev_user)
        self.assertTrue(dev_or_caps["voice_ready"])
        self.assertEqual(dev_or_caps["active_transport"], "openrouter_audio")
        self.assertTrue(dev_or_caps["contours"]["openrouter_audio"])
        self.assertFalse(dev_or_caps["contours"]["openai_realtime"])

        # 4) Saving personal OpenAI key encrypts it with Fernet & promotes to openai_realtime
        put_res = await main.api_put_voice_native_config(
            body=main.UpdateNativeLiveAudioConfigRequest(
                openai_api_key=personal_oai_key,
                openai_voice="cedar",
            ),
            current_user=dev_user,
        )
        self.assertTrue(put_res["ok"])
        self.assertEqual(put_res["openai_key_mask"], "sk-••••7788")
        self.assertEqual(put_res["openai_voice"], "cedar")
        self.assertEqual(put_res["active_transport"], "openai_realtime")
        self.assertNotIn(personal_oai_key, json.dumps(put_res))

        raw_db_bytes = config.DB_PATH.read_bytes()
        self.assertNotIn(personal_oai_key.encode("utf-8"), raw_db_bytes)
        conn = sqlite3.connect(config.DB_PATH)
        try:
            row = conn.execute(
                "SELECT openai_key_encrypted FROM user_live_audio_configs WHERE user_id = ?",
                (dev_user["id"],),
            ).fetchone()
            self.assertIsNotNone(row)
            self.assertTrue(row[0].startswith("gAAAA"))
        finally:
            conn.close()

        # 5) Connectivity test against local loopback mock OpenAI Realtime WS
        mock_app = web.Application()

        async def _probe_ws(request: web.Request) -> web.WebSocketResponse:
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            _ = await ws.receive_json()
            await ws.send_json({"type": "session.updated"})
            await ws.close()
            return ws

        mock_app.router.add_get("/v1/realtime", _probe_ws)
        runner, base_url = await _start_loopback_app(mock_app)
        try:
            ws_url = base_url.replace("http://", "ws://") + "/v1/realtime"
            with patch.dict(os.environ, {"HUB_OPENAI_REALTIME_WS_URL": ws_url}):
                probe_res = await main.api_test_voice_native_config(
                    body=main.TestNativeLiveAudioRequest(provider="openai"),
                    current_user=dev_user,
                )
            self.assertTrue(probe_res["ok"], f"Probe failed: {probe_res}")
            self.assertEqual(probe_res["provider"], "openai")
        finally:
            await runner.cleanup()

        # 6) Clearing personal OpenAI key seamlessly falls back to OpenRouter
        cleared = await main.api_put_voice_native_config(
            body=main.UpdateNativeLiveAudioConfigRequest(clear_openai_key=True),
            current_user=dev_user,
        )
        self.assertFalse(cleared["has_openai_key"])
        self.assertEqual(cleared["active_transport"], "openrouter_audio")

    async def test_02_openrouter_audio_e2e_irkutsk_weather_and_billing(self) -> None:
        import app.auth as auth
        import app.database as database
        import app.main as main
        import app.native_live_audio as native_live_audio
        import app.voice as voice

        await database.init_db()
        admin_user = await database.get_user_by_id("admin")
        self.assertIsNotNone(admin_user)

        # Configure ONLY OpenRouter with a tight text max_price_per_m=2.0 that MUST NOT block audio!
        or_key = "sk-or-v1-" + "fedcba9876543210fedcba9876543210"
        await database.upsert_user_openrouter_config(
            admin_user["id"],
            new_api_key=or_key,
            is_enabled=True,
            max_price_per_m=2.0,
            daily_spend_limit_usd=10.0,
        )

        chat = await database.create_chat(
            owner_id=admin_user["id"],
            kind="chat",
            title="Погода в Иркутске",
            model="gemini-4-carbon-high",
        )

        expected_pcm24k = _make_pcm16le_sine(24000, 120, freq_hz=520.0)
        b64_pcm = base64.b64encode(expected_pcm24k).decode("ascii")
        b64_part1 = b64_pcm[: len(b64_pcm) // 2 + 1]  # Deliberately unaligned Base64 split!
        b64_part2 = b64_pcm[len(b64_pcm) // 2 + 1 :]

        observed: dict[str, Any] = {
            "requests": [],
            "geocode_queries": [],
            "forecast_queries": [],
        }

        mock_app = web.Application()

        async def _mock_geocode(request: web.Request) -> web.Response:
            observed["geocode_queries"].append(dict(request.query))
            return web.json_response(
                {
                    "results": [
                        {
                            "name": "Иркутск",
                            "country": "Россия",
                            "latitude": 52.2869,
                            "longitude": 104.3050,
                        }
                    ]
                }
            )

        async def _mock_forecast(request: web.Request) -> web.Response:
            observed["forecast_queries"].append(dict(request.query))
            return web.json_response(
                {
                    "current": {
                        "temperature_2m": -4.5,
                        "apparent_temperature": -8.2,
                        "relative_humidity_2m": 78,
                        "weather_code": 71,
                        "wind_speed_10m": 14.4,
                    },
                    "daily": {
                        "temperature_2m_min": [-9.0, -11.0],
                        "temperature_2m_max": [-2.0, -4.0],
                    },
                }
            )

        async def _mock_openrouter_completions(request: web.Request) -> web.StreamResponse:
            body = await request.json()
            observed["requests"].append(body)
            resp = web.StreamResponse(
                status=200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
            )
            await resp.prepare(request)

            if len(observed["requests"]) == 1:
                # Round 1: invoke `get_live_weather` for Иркутск
                sse_events = [
                    {
                        "id": "gen_or_live_1",
                        "model": "openai/gpt-audio",
                        "provider": "OpenAI",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "tool_calls": [
                                        {
                                            "index": 0,
                                            "id": "call_weather_irk",
                                            "type": "function",
                                            "function": {
                                                "name": "get_live_weather",
                                                "arguments": '{"location": "Иркутск"}',
                                            },
                                        }
                                    ]
                                },
                                "finish_reason": "tool_calls",
                            }
                        ],
                        "usage": {"prompt_tokens": 120, "completion_tokens": 20, "cost": 0.004},
                    }
                ]
            else:
                # Round 2: speak the weather answer in 24 kHz PCM16 + transcript
                sse_events = [
                    {
                        "id": "gen_or_live_2",
                        "model": "openai/gpt-audio",
                        "provider": "OpenAI",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "audio": {
                                        "data": b64_part1,
                                        "transcript": "В Иркутске сейчас минус четыре с половиной градуса ",
                                    }
                                },
                            }
                        ],
                    },
                    {
                        "id": "gen_or_live_2",
                        "model": "openai/gpt-audio",
                        "provider": "OpenAI",
                        "choices": [
                            {
                                "index": 0,
                                "delta": {
                                    "audio": {
                                        "data": b64_part2,
                                        "transcript": "и идёт небольшой снег.",
                                    }
                                },
                                "finish_reason": "stop",
                            }
                        ],
                        "usage": {"prompt_tokens": 180, "completion_tokens": 60, "cost": 0.0085},
                    },
                ]

            for ev in sse_events:
                await resp.write(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n".encode("utf-8"))
            await resp.write(b"data: [DONE]\n\n")
            await resp.write_eof()
            return resp

        mock_app.router.add_get("/geocode", _mock_geocode)
        mock_app.router.add_get("/forecast", _mock_forecast)
        mock_app.router.add_post("/v1/chat/completions", _mock_openrouter_completions)

        runner, base_url = await _start_loopback_app(mock_app)
        try:
            async def _fake_local_asr(pcm: Any, **_kwargs: Any) -> dict[str, Any]:
                return {
                    "text": "какая погода в иркутске",
                    "engine": "gigaam",
                    "model": "gigaam-v3-e2e-rnnt",
                    "native_punct": False,
                }

            token = auth.create_user_session_token(
                admin_user["id"], int(admin_user.get("session_version", 1))
            )
            env_patch = {
                "HUB_OPENROUTER_AUDIO_API_URL": f"{base_url}/v1/chat/completions",
                "HUB_WEATHER_GEOCODE_URL": f"{base_url}/geocode",
                "HUB_WEATHER_FORECAST_URL": f"{base_url}/forecast",
            }
            with (
                patch.dict(os.environ, env_patch),
                patch.object(voice, "transcribe_pcm_window", side_effect=_fake_local_asr),
            ):
                async with _BinaryAsgiWebSocketSession(main.app, f"/ws/voice?token={token}") as ws:
                    await ws.send_json(
                        {
                            "action": "start",
                            "live_call": True,
                            "voice_model": "chatgpt_voice",
                            "chat_id": chat["id"],
                            "sample_rate": 16000,
                        }
                    )
                    ready_evt = None
                    for _ in range(5):
                        k, p = await ws.recv_any(timeout=5.0)
                        if k == "json" and p.get("type") == "live_call_ready":
                            ready_evt = p
                            break
                    self.assertIsNotNone(ready_evt)
                    self.assertEqual(ready_evt["transport"], "openrouter_audio")
                    self.assertEqual(ready_evt["model"], "openai/gpt-audio")
                    self.assertEqual(ready_evt["voice"], "marin")
                    self.assertEqual(ready_evt["sample_rate_out"], 24000)

                    # Stream 500 ms of vocal-band speech (440 Hz) + 700 ms silence to trigger VAD end-of-turn!
                    await ws.send_bytes(_make_pcm16le_sine(16000, 500, freq_hz=440.0, amp=0.35))
                    await ws.send_bytes(_make_pcm16le_silence(16000, 700))

                    got_pcm = b""
                    got_tool_names: list[str] = []
                    got_turn_done = False
                    for _ in range(30):
                        k, p = await ws.recv_any(timeout=5.0)
                        if k == "bytes":
                            t_seq, pcm_chunk = native_live_audio.decode_native_audio_frame(p)
                            self.assertEqual(t_seq, 1)
                            got_pcm += pcm_chunk
                        elif k == "json":
                            if p.get("type") == "native_tool_call":
                                got_tool_names.append(str(p.get("name")))
                            elif p.get("type") == "native_turn_done":
                                got_turn_done = True
                                break

                    self.assertTrue(got_turn_done)
                    self.assertEqual(got_pcm, expected_pcm24k)
                    self.assertIn("get_live_weather", got_tool_names)
                    # Give background local ASR a tiny tick to flush user card update
                    await asyncio.sleep(0.08)
                    await ws.send_json({"action": "cancel"})

            # 1) Verify OpenRouter request contract: NO provider.max_price, valid WAV input_audio, live date/time
            self.assertEqual(len(observed["requests"]), 2)
            req1, req2 = observed["requests"][0], observed["requests"][1]
            self.assertNotIn("provider", req1, "Text provider.max_price must NEVER be sent for audio calls!")
            self.assertEqual(req1["model"], "openai/gpt-audio")
            self.assertEqual(req1["modalities"], ["text", "audio"])
            self.assertEqual(req1["audio"], {"voice": "marin", "format": "pcm16"})
            self.assertTrue(req1["stream"])
            self.assertEqual(req1["usage"], {"include": True})
            self.assertIn("[Текущие дата и время сервера]", req1["messages"][0]["content"])

            # Verify valid RIFF/WAVE 16 kHz mono WAV inside `input_audio`
            user_content = req1["messages"][-1]["content"]
            self.assertIsInstance(user_content, list)
            self.assertEqual(user_content[0]["type"], "input_audio")
            wav_raw = base64.b64decode(user_content[0]["input_audio"]["data"])
            with wave.open(io.BytesIO(wav_raw), "rb") as wf:
                self.assertEqual(wf.getnchannels(), 1)
                self.assertEqual(wf.getsampwidth(), 2)
                self.assertEqual(wf.getframerate(), 16000)
                self.assertGreater(wf.getnframes(), 3000)

            # Verify weather API called for Иркутск & tool result passed to Round 2
            self.assertEqual(len(observed["geocode_queries"]), 1)
            self.assertEqual(observed["geocode_queries"][0].get("name"), "Иркутск")
            self.assertEqual(len(observed["forecast_queries"]), 1)
            tool_msg = [m for m in req2["messages"] if m.get("role") == "tool"][0]
            self.assertIn("Иркутск", tool_msg["content"])
            self.assertIn("-4.5°C", tool_msg["content"])
            self.assertIn("небольшой снег", tool_msg["content"])

            # 2) Verify SQLite chat persistence: user text updated by bg ASR, assistant saved with tool_step, chat.model intact
            msgs = await database.get_messages(chat["id"])
            self.assertEqual(len(msgs), 2)
            self.assertEqual(msgs[0]["role"], "user")
            self.assertIn("погода в иркутске", msgs[0]["content"].lower())
            self.assertEqual(msgs[1]["role"], "assistant")
            self.assertEqual(msgs[1]["status"], "done")
            self.assertIn("Иркутске", msgs[1]["content"])
            self.assertEqual((msgs[1].get("usage") or {}).get("live_contour"), "openrouter_audio")
            tcalls = msgs[1].get("tool_calls") or []
            self.assertEqual(len(tcalls), 1)
            self.assertEqual(tcalls[0]["name"], "get_live_weather")
            self.assertEqual(tcalls[0]["status"], "done")

            fresh_chat = await database.get_chat(chat["id"])
            self.assertEqual(fresh_chat["model"], "gemini-4-carbon-high")

            # 3) Verify `openrouter_logs` recorded `purpose="live_voice"`
            logs = await database.list_openrouter_logs(admin_user["id"], limit=10)
            live_logs = [lg for lg in logs if lg.get("purpose") == "live_voice"]
            self.assertEqual(len(live_logs), 1)
            self.assertEqual(live_logs[0]["resolved_model"], "openai/gpt-audio")
            self.assertAlmostEqual(float(live_logs[0]["cost_usd"]), 0.0125, places=5)
        finally:
            await runner.cleanup()

    async def test_03_openrouter_voice_fallback_400_and_barge_in(self) -> None:
        import app.auth as auth
        import app.database as database
        import app.main as main
        import app.voice as voice

        await database.init_db()
        admin_user = await database.get_user_by_id("admin")
        await database.upsert_user_openrouter_config(
            admin_user["id"],
            new_api_key="sk-or-v1-" + "aaaa1111bbbb2222cccc3333dddd4444",
            is_enabled=True,
        )
        chat = await database.create_chat(
            owner_id=admin_user["id"],
            kind="chat",
            title="Voice Fallback & Barge-In",
            model="gemini-4-carbon-high",
        )

        voices_tried: list[str] = []
        long_pcm = base64.b64encode(_make_pcm16le_sine(24000, 120)).decode("ascii")

        mock_app = web.Application()

        async def _mock_or(request: web.Request) -> web.StreamResponse:
            body = await request.json()
            v_req = str((body.get("audio") or {}).get("voice") or "")
            voices_tried.append(v_req)
            if v_req == "marin":
                return web.json_response(
                    {"error": {"message": "Voice 'marin' is not supported by upstream"}},
                    status=400,
                )
            resp = web.StreamResponse(
                status=200,
                headers={"Content-Type": "text/event-stream; charset=utf-8"},
            )
            await resp.prepare(request)
            ev1 = {
                "id": "gen_bi_1",
                "model": "openai/gpt-audio-mini",
                "choices": [
                    {
                        "index": 0,
                        "delta": {"audio": {"data": long_pcm, "transcript": "Начинаю длинный ответ…"}},
                    }
                ],
            }
            await resp.write(f"data: {json.dumps(ev1, ensure_ascii=False)}\n\n".encode("utf-8"))
            # Hold stream open so user speech triggers Barge-In!
            try:
                await asyncio.sleep(2.5)
            except asyncio.CancelledError:
                pass
            return resp

        mock_app.router.add_post("/v1/chat/completions", _mock_or)
        runner, base_url = await _start_loopback_app(mock_app)
        try:
            async def _fake_asr(_pcm: Any, **_kw: Any) -> dict[str, Any]:
                return {"text": "расскажи длинно", "native_punct": False}

            token = auth.create_user_session_token(
                admin_user["id"], int(admin_user.get("session_version", 1))
            )
            with (
                patch.dict(os.environ, {"HUB_OPENROUTER_AUDIO_API_URL": f"{base_url}/v1/chat/completions"}),
                patch.object(voice, "transcribe_pcm_window", side_effect=_fake_asr),
            ):
                async with _BinaryAsgiWebSocketSession(main.app, f"/ws/voice?token={token}") as ws:
                    await ws.send_json(
                        {
                            "action": "start",
                            "live_call": True,
                            "voice_model": "chatgpt_voice_mini",
                            "chat_id": chat["id"],
                            "sample_rate": 16000,
                        }
                    )
                    for _ in range(5):
                        k, p = await ws.recv_any(timeout=5.0)
                        if k == "json" and p.get("type") == "live_call_ready":
                            self.assertEqual(p["model"], "openai/gpt-audio-mini")
                            break

                    # Utterance 1 -> marin gets HTTP 400 -> transparently retries with ash -> starts speaking
                    await ws.send_bytes(_make_pcm16le_sine(16000, 400, freq_hz=440.0, amp=0.35))
                    await ws.send_bytes(_make_pcm16le_silence(16000, 650))

                    # Wait until first binary audio chunk arrives
                    got_audio = False
                    for _ in range(15):
                        k, _p = await ws.recv_any(timeout=5.0)
                        if k == "bytes":
                            got_audio = True
                            break
                    self.assertTrue(got_audio)
                    self.assertEqual(voices_tried[:2], ["marin", "ash"])

                    # Speak >= 200 ms during AI playback -> immediate Barge-In (`native_interrupted`)!
                    await ws.send_bytes(_make_pcm16le_sine(16000, 300, freq_hz=500.0, amp=0.4))
                    interrupted_evt = None
                    for _ in range(15):
                        k, p = await ws.recv_any(timeout=5.0)
                        if k == "json" and p.get("type") == "native_interrupted":
                            interrupted_evt = p
                            break
                    self.assertIsNotNone(interrupted_evt)
                    self.assertEqual(interrupted_evt["turn_seq"], 2)
                    await ws.send_json({"action": "cancel"})

            await asyncio.sleep(0.05)
            msgs = await database.get_messages(chat["id"])
            asst_msgs = [m for m in msgs if m["role"] == "assistant"]
            self.assertEqual(len(asst_msgs), 1)
            self.assertEqual(asst_msgs[0]["status"], "cancelled")
            self.assertTrue((asst_msgs[0].get("usage") or {}).get("interrupted_by_voice"))
        finally:
            await runner.cleanup()

    async def test_04_openai_realtime_e2e_web_search_project_tools_and_barge_in(self) -> None:
        import app.auth as auth
        import app.config as config
        import app.database as database
        import app.main as main
        import app.native_live_audio as native_live_audio

        await database.init_db()
        admin_user = await database.get_user_by_id("admin")
        self.assertIsNotNone(admin_user)

        # Prepare temporary project with a secret token and an outside `.env`
        proj_dir = config.PROJECTS_ROOT / "demo_voice_proj"
        (proj_dir / "src").mkdir(parents=True, exist_ok=True)
        leaked_secret = "sk-or-v1-" + "1234567890abcdef1234567890abcdef"
        (proj_dir / "src" / "service.py").write_text(
            f"APP_TAG = 'CHATGPT_VOICE_V175'\n# secret={leaked_secret}\n",
            encoding="utf-8",
        )
        (config.PROJECTS_ROOT / ".env").write_text("TOP_SECRET_OUTSIDE=SHOULD_NEVER_READ\n", encoding="utf-8")

        chat = await database.create_chat(
            owner_id=admin_user["id"],
            kind="project",
            project_name="demo_voice_proj",
            title="OpenAI Realtime E2E",
            model="claude-sonnet-5-5-high",
        )
        scope_key = database.build_project_memory_scope_key("demo_voice_proj", admin_user["id"], is_shared=False)
        await database.save_project_memory(
            scope_key,
            project_name="demo_voice_proj",
            owner_id=admin_user["id"],
            passport_overview=f"Паспорт проекта ChatGPT Voice. Утечка: {leaked_secret}",
        )

        # Configure BOTH OpenRouter AND direct OpenAI key -> Priority 1 MUST pick direct OpenAI Realtime!
        oai_key = "sk-proj-" + "MockOpenAIRealtimeDirect99887766"
        await database.upsert_user_openrouter_config(
            admin_user["id"],
            new_api_key="sk-or-v1-" + "99998888777766665555444433332222",
            is_enabled=True,
        )
        await database.upsert_user_live_audio_config(
            admin_user,
            openai_api_key=oai_key,
            openai_voice="marin",
        )

        expected_pcm24k = _make_pcm16le_sine(24000, 100, freq_hz=660.0)
        captured: dict[str, Any] = {
            "headers": {},
            "query": {},
            "session_update": None,
            "appended_pcm_bytes": 0,
            "tool_outputs": {},
            "ddg_queries": [],
        }

        mock_app = web.Application()

        async def _mock_ddg(request: web.Request) -> web.Response:
            captured["ddg_queries"].append(request.query.get("q", ""))
            html_body = (
                '<html><body>'
                '<div class="result">'
                '<a class="result__a" href="https://example.test/usd">Курс доллара ЦБ РФ</a>'
                '<a class="result__snippet">Официальный курс доллара сегодня составляет 92.50 рубля.</a>'
                '</div>'
                '</body></html>'
            )
            return web.Response(text=html_body, content_type="text/html")

        async def _mock_openai_ws(request: web.Request) -> web.WebSocketResponse:
            captured["headers"] = {k.lower(): v for k, v in request.headers.items()}
            captured["query"] = dict(request.query)
            ws = web.WebSocketResponse()
            await ws.prepare(request)

            upd = await ws.receive_json()
            captured["session_update"] = upd
            await ws.send_json({"type": "session.updated"})

            # Receive client's resampled 24 kHz audio buffer append
            audio_ev = await ws.receive_json()
            if audio_ev.get("type") == "input_audio_buffer.append":
                captured["appended_pcm_bytes"] += len(base64.b64decode(audio_ev["audio"]))

            await ws.send_json(
                {
                    "type": "conversation.item.input_audio_transcription.completed",
                    "transcript": "Проверь курс доллара и тег в src/service.py",
                }
            )
            await ws.send_json({"type": "response.created"})

            # Trigger 3 tool calls: web_search, valid read_project_file, and blocked ../.env!
            for cid, fname, fargs in (
                ("fc_web", "web_search", {"query": "курс доллара сегодня"}),
                ("fc_read_ok", "read_project_file", {"path": "src/service.py", "start_line": 1, "end_line": 10}),
                ("fc_read_deny", "read_project_file", {"path": "../.env", "start_line": 1, "end_line": 5}),
            ):
                await ws.send_json(
                    {
                        "type": "response.function_call_arguments.done",
                        "call_id": cid,
                        "name": fname,
                        "arguments": json.dumps(fargs, ensure_ascii=False),
                    }
                )
                # Collect tool output + response.create
                while True:
                    m = await ws.receive_json()
                    if m.get("type") == "conversation.item.create":
                        item = m.get("item") or {}
                        captured["tool_outputs"][item.get("call_id")] = str(item.get("output") or "")
                        break

            # Stream 24 kHz PCM + transcript + done
            await ws.send_json(
                {
                    "type": "response.audio.delta",
                    "delta": base64.b64encode(expected_pcm24k).decode("ascii"),
                }
            )
            await ws.send_json(
                {
                    "type": "response.audio_transcript.delta",
                    "delta": "Доллар 92.50, а тег в проекте CHATGPT_VOICE_V175.",
                }
            )
            await ws.send_json({"type": "response.done", "response": {"status": "completed", "output": []}})

            # Turn 2 -> start speaking, then emit server `speech_started` Barge-In!
            await asyncio.sleep(0.05)
            await ws.send_json({"type": "response.created"})
            await ws.send_json(
                {
                    "type": "response.audio.delta",
                    "delta": base64.b64encode(expected_pcm24k).decode("ascii"),
                }
            )
            await ws.send_json(
                {
                    "type": "response.audio_transcript.delta",
                    "delta": "Продолжаю рассказывать",
                }
            )
            await asyncio.sleep(0.04)
            await ws.send_json({"type": "input_audio_buffer.speech_started"})

            async for _ in ws:
                pass
            return ws

        mock_app.router.add_get("/ddg", _mock_ddg)
        mock_app.router.add_get("/v1/realtime", _mock_openai_ws)
        runner, base_url = await _start_loopback_app(mock_app)
        try:
            ws_url = base_url.replace("http://", "ws://") + "/v1/realtime"
            token = auth.create_user_session_token(
                admin_user["id"], int(admin_user.get("session_version", 1))
            )
            with patch.dict(
                os.environ,
                {
                    "HUB_OPENAI_REALTIME_WS_URL": ws_url,
                    "HUB_WEB_SEARCH_URL": f"{base_url}/ddg",
                },
            ):
                async with _BinaryAsgiWebSocketSession(main.app, f"/ws/voice?token={token}") as ws:
                    await ws.send_json(
                        {
                            "action": "start",
                            "live_call": True,
                            "voice_model": "chatgpt_voice",
                            "chat_id": chat["id"],
                            "sample_rate": 16000,
                        }
                    )
                    ready_evt = None
                    for _ in range(5):
                        k, p = await ws.recv_any(timeout=5.0)
                        if k == "json" and p.get("type") == "live_call_ready":
                            ready_evt = p
                            break
                    self.assertIsNotNone(ready_evt)
                    self.assertEqual(ready_evt["transport"], "openai_realtime")
                    self.assertEqual(ready_evt["model"], "gpt-realtime")
                    self.assertEqual(ready_evt["voice"], "marin")

                    # Send 100 ms of 16 kHz PCM (3200 bytes) -> must resample 1.5x to 4800 bytes at 24 kHz!
                    await ws.send_bytes(_make_pcm16le_sine(16000, 100, freq_hz=440.0))

                    turn1_pcm = b""
                    got_turn1_done = False
                    got_barge_in = None
                    for _ in range(40):
                        k, p = await ws.recv_any(timeout=5.0)
                        if k == "bytes":
                            t_seq, pcm_out = native_live_audio.decode_native_audio_frame(p)
                            if not got_turn1_done:
                                self.assertEqual(t_seq, 1)
                                turn1_pcm += pcm_out
                        elif k == "json":
                            if p.get("type") == "native_turn_done":
                                got_turn1_done = True
                            elif p.get("type") == "native_interrupted":
                                got_barge_in = p
                                break

                    self.assertTrue(got_turn1_done)
                    self.assertEqual(turn1_pcm, expected_pcm24k)
                    self.assertIsNotNone(got_barge_in)
                    self.assertEqual(got_barge_in["turn_seq"], 2)
                    await ws.send_json({"action": "cancel"})

            # Verify Realtime handshake, headers, semantic_vad, 4 tools, and 16->24 kHz resample
            self.assertEqual(captured["headers"].get("authorization"), f"Bearer {oai_key}")
            self.assertEqual(captured["headers"].get("openai-beta"), "realtime=v1")
            self.assertEqual(captured["query"].get("model"), "gpt-realtime")
            sess = captured["session_update"]["session"]
            self.assertEqual(sess["voice"], "marin")
            self.assertEqual(sess["turn_detection"]["type"], "semantic_vad")
            self.assertIn("[Текущие дата и время сервера]", sess["instructions"])
            self.assertNotIn(leaked_secret, sess["instructions"])
            self.assertIn("[REDACTED_SECRET]", sess["instructions"])
            tool_names = [t["name"] for t in sess["tools"]]
            self.assertEqual(
                tool_names,
                ["get_live_weather", "web_search", "read_project_file", "grep_project_files"],
            )
            self.assertEqual(captured["appended_pcm_bytes"], 4800)

            # Verify web_search + Zero-Trust project tools outputs
            self.assertIn("92.50", captured["tool_outputs"]["fc_web"])
            self.assertIn("CHATGPT_VOICE_V175", captured["tool_outputs"]["fc_read_ok"])
            self.assertNotIn(leaked_secret, captured["tool_outputs"]["fc_read_ok"])
            self.assertNotIn("SHOULD_NEVER_READ", captured["tool_outputs"]["fc_read_deny"])
            self.assertIn("Ошибка инструмента", captured["tool_outputs"]["fc_read_deny"])

            # Verify SQLite persistence & intact `chat.model`
            await asyncio.sleep(0.05)
            msgs = await database.get_messages(chat["id"])
            asst_msgs = [m for m in msgs if m["role"] == "assistant"]
            self.assertEqual(len(asst_msgs), 2)
            self.assertEqual(asst_msgs[0]["status"], "done")
            self.assertIn("CHATGPT_VOICE_V175", asst_msgs[0]["content"])
            self.assertEqual(len(asst_msgs[0].get("tool_calls") or []), 3)
            self.assertEqual(asst_msgs[1]["status"], "cancelled")
            self.assertTrue((asst_msgs[1].get("usage") or {}).get("interrupted_by_voice"))

            fresh_chat = await database.get_chat(chat["id"])
            self.assertEqual(fresh_chat["model"], "claude-sonnet-5-5-high")
        finally:
            await runner.cleanup()

    def test_05_chromium_ui_chatgpt_voice_and_css_contracts(self) -> None:
        static_dir = ROOT_DIR / "app" / "static"

        # 1) Headless Chromium checks across 1440x900 & 390x844 in dark & light themes
        res = run_workspace_chromium(self.tmp_root, BROWSER_CHATGPT_VOICE_CHECKS)
        self.assertEqual(res, [[1440, 900], [390, 844]])

        # 2) CSS !important budgets & frozen styles.css
        styles_src = (static_dir / "styles.css").read_text(encoding="utf-8")
        ui_src = (static_dir / "ui-system.css").read_text(encoding="utf-8")
        styles_clean = re.sub(r"/\*[\s\S]*?\*/", "", styles_src)
        ui_clean = re.sub(r"/\*[\s\S]*?\*/", "", ui_src)
        self.assertEqual(len(re.findall(r"!\s*important\b", styles_clean, flags=re.I)), 97)
        self.assertEqual(len(re.findall(r"!\s*important\b", ui_clean, flags=re.I)), 1)

        diff_styles = subprocess.run(
            ["git", "diff", "--", "app/static/styles.css"],
            cwd=ROOT_DIR,
            capture_output=True,
            text=True,
            encoding="utf-8",
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        self.assertEqual(diff_styles.stdout.strip(), "", "Frozen app/static/styles.css must have 0 edits!")

        # 3) Synchronized PWA cache >= v175
        sw_src = (static_dir / "sw.js").read_text(encoding="utf-8")
        html_src = (static_dir / "index.html").read_text(encoding="utf-8")
        m_cache = re.search(r'CACHE_NAME\s*=\s*"agy-hub-v(\d+)"', sw_src)
        self.assertIsNotNone(m_cache)
        ver = int(m_cache.group(1))
        self.assertGreaterEqual(ver, 175)
        self.assertIn(f"/static/app.js?v={ver}", sw_src)
        self.assertIn(f"/static/app.js?v={ver}", html_src)
        self.assertIn(f"/static/ui-system.css?v={ver}", html_src)


if __name__ == "__main__":
    unittest.main()
