"""
ZeroHub Unified ChatGPT Voice Engine (`app/native_live_audio.py`, v=175).

Single clean OpenAI Speech-to-Speech (`24 kHz Int16LE PCM`) voice call system with
0% GPU on host, 0 extra pip packages, and automatic zero-setup transport routing:

1. **Priority 1 — Direct `OpenAIRealtimeSession` (`wss://api.openai.com/v1/realtime`):**
   Activated automatically when the user configures a personal `OPENAI_API_KEY` (or
   server `.env` `OPENAI_API_KEY` for `admin`). Uses `gpt-realtime` (fallback
   `gpt-4o-realtime-preview`) or `gpt-realtime-mini` (fallback `gpt-4o-mini-realtime-preview`),
   `semantic_vad`, fast NumPy `16 kHz -> 24 kHz` resampling, and instant server Barge-In.
2. **Priority 2 — Out-of-the-Box `OpenRouterAudioSession` (`openai/gpt-audio` / `openai/gpt-audio-mini`):**
   Activated automatically whenever no direct OpenAI key is set and the user's OpenRouter
   bridge is connected. Uses CPU `StreamingVoiceVad` (`voice.py`) for utterance boundary
   detection (`520 ms` pause after `>= 0.30 s` speech) and instant Barge-In (`>= 180 ms`
   user speech during playback), streams live WAV `input_audio` directly to OpenAI audio
   models with `modalities: ["text", "audio"]` and `audio.format = "pcm16"`, transcribes
   the user's WAV asynchronously in background (0 ms delay on reply), and logs billing to
   `openrouter_logs` (`purpose="live_voice"`) without applying text `provider.max_price`.
3. **Built-in Live Tools for BOTH transports:**
   - Current local date, weekday, time & timezone injected in system prompt;
   - `get_live_weather(location)` via Open-Meteo Geocoding + Forecast (~150 ms, 0 keys);
   - `web_search(query)` via DuckDuckGo HTML + Wikipedia REST fallback (4.5 s timeout);
   - `read_project_file` & `grep_project_files` in project chats strictly in-process via
     `workspace_mcp` Zero-Trust guards + outbound secret redaction.
4. **Zero-overhead binary browser protocol over `/ws/voice`:**
   `b"NA" + struct.pack(">H", turn_seq & 0xFFFF) + Int16LE 24000 Hz mono PCM`
   with automatic SQLite + chat WebSocket transcript sync without mutating `chat.model`.
"""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime
import html
import json
import logging
import os
import re
import struct
import time
import urllib.parse
import weakref
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

import aiohttp
import numpy as np
from fastapi import WebSocket, WebSocketDisconnect

from . import (
    brain_reader,
    config,
    database,
    openrouter_service,
    proxy_router,
    voice,
    workspace_mcp,
)
from .agy_engine import ActiveRun, build_project_pulse_block

logger = logging.getLogger("agy_hub.native_live_audio")

NATIVE_AUDIO_FRAME_MAGIC: bytes = b"NA"
NATIVE_OUTPUT_SAMPLE_RATE: int = 24000
NATIVE_INPUT_SAMPLE_RATE: int = 16000

OPENAI_REALTIME_DEFAULT_WS_URL = "wss://api.openai.com/v1/realtime"
OPENAI_REST_API_BASE = "https://api.openai.com/v1"
OPENROUTER_CHAT_COMPLETIONS_URL = f"{openrouter_service.OPENROUTER_API_BASE}/chat/completions"

WEATHER_GEOCODE_DEFAULT_URL = "https://geocoding-api.open-meteo.com/v1/search"
WEATHER_FORECAST_DEFAULT_URL = "https://api.open-meteo.com/v1/forecast"
WEB_SEARCH_DEFAULT_URL = "https://html.duckduckgo.com/html/"
WIKI_RU_SEARCH_DEFAULT_URL = "https://ru.wikipedia.org/w/api.php"
WIKI_EN_SEARCH_DEFAULT_URL = "https://en.wikipedia.org/w/api.php"

OPENAI_CHATGPT_VOICES: tuple[str, ...] = database.OPENAI_CHATGPT_VOICES
OPENAI_REALTIME_VOICES: tuple[str, ...] = OPENAI_CHATGPT_VOICES
DEFAULT_CHATGPT_VOICE: str = database.DEFAULT_OPENAI_CHATGPT_VOICE
VOICE_FALLBACK_ORDER: tuple[str, ...] = ("ash", "alloy")

CHATGPT_VOICE_TIERS: tuple[dict[str, Any], ...] = (
    {
        "id": "chatgpt_voice",
        "label": "🎙️ ChatGPT Voice",
        "openai_realtime_models": ("gpt-realtime", "gpt-4o-realtime-preview"),
        "openrouter_audio_models": ("openai/gpt-audio", "openai/gpt-4o-audio-preview"),
    },
    {
        "id": "chatgpt_voice_mini",
        "label": "⚡ ChatGPT Voice Mini",
        "openai_realtime_models": ("gpt-realtime-mini", "gpt-4o-mini-realtime-preview"),
        "openrouter_audio_models": ("openai/gpt-audio-mini",),
    },
)

LIVE_VOICE_BASE_SYSTEM_PROMPT = (
    "Ты живой голосовой собеседник ChatGPT Voice внутри ZeroHub. Отвечай естественно, "
    "по-человечески, дружелюбно и лаконично на языке пользователя (обычно русский).\n"
    "- Говори живо, без канцеляризмов, без Markdown-таблиц, без длинных нумерованных списков "
    "и без проговаривания вслух URL или длинных путей файлов.\n"
    "- Обычно укладывайся в 1–4 коротких естественных предложения, если пользователь сам не попросил подробный разбор.\n"
    "- Для актуальной погоды в любом городе вызывай инструмент `get_live_weather`.\n"
    "- Для свежих новостей, курсов валют, цен, событий и фактов вызывай инструмент `web_search`.\n"
    "- Если пользователь спрашивает про файлы открытого проекта и доступны инструменты проекта, "
    "используй `read_project_file` или `grep_project_files` и перескажи суть простыми словами."
)

# 80 ms of 16 kHz Int16LE mono PCM = 1280 samples = 2560 bytes
_PCM16K_COALESCE_TARGET_BYTES = 2560
_PCM16K_COALESCE_FLUSH_SEC = 0.075

_LIVE_PROXY_CACHE_TTL_SEC = 15.0
_MAX_PASSPORT_CHARS = 8000
_MAX_HISTORY_MESSAGES = 16
_MAX_HISTORY_CHARS = 18_000
_MAX_TOOL_RESULT_CHARS = 12_000
_MAX_TOOL_ROUNDS = 3

# OpenRouter audio VAD parameters (16 kHz)
_OR_MIN_SPEECH_SEC = 0.30
_OR_END_SILENCE_MS = 520.0
_OR_BARGE_IN_SPEECH_MS = 180.0
_OR_MAX_UTTERANCE_SEC = 30.0
_OR_PRE_ROLL_SAMPLES = 4000  # 250 ms
_OR_USER_PLACEHOLDER = "🎙️ Голосовое сообщение…"

_RU_WEEKDAYS: tuple[str, ...] = (
    "понедельник",
    "вторник",
    "среда",
    "четверг",
    "пятница",
    "суббота",
    "воскресенье",
)

_WMO_WEATHER_CODES_RU: dict[int, str] = {
    0: "ясно",
    1: "преимущественно ясно",
    2: "переменная облачность",
    3: "пасмурно",
    45: "туман",
    48: "изморозь и туман",
    51: "слабая морось",
    53: "умеренная морось",
    55: "сильная морось",
    56: "слабая ледяная морось",
    57: "ледяная морось",
    61: "небольшой дождь",
    63: "умеренный дождь",
    65: "сильный дождь",
    66: "слабый ледяной дождь",
    67: "сильный ледяной дождь",
    71: "небольшой снег",
    73: "умеренный снег",
    75: "сильный снегопад",
    77: "снежные зёрна",
    80: "небольшой ливневый дождь",
    81: "ливневый дождь",
    82: "сильный ливень",
    85: "небольшой снегопад",
    86: "сильный снегопад",
    95: "гроза",
    96: "гроза с небольшим градом",
    99: "сильная гроза с градом",
}

# Fallback coordinates for major cities in case geocoding API is unreachable
_FALLBACK_CITY_COORDS: dict[str, tuple[float, float, str]] = {
    "иркутск": (52.2869, 104.3050, "Иркутск, Россия"),
    "irkutsk": (52.2869, 104.3050, "Иркутск, Россия"),
    "москва": (55.7558, 37.6173, "Москва, Россия"),
    "moscow": (55.7558, 37.6173, "Москва, Россия"),
    "санкт-петербург": (59.9311, 30.3609, "Санкт-Петербург, Россия"),
    "петербург": (59.9311, 30.3609, "Санкт-Петербург, Россия"),
    "питер": (59.9311, 30.3609, "Санкт-Петербург, Россия"),
    "saint petersburg": (59.9311, 30.3609, "Санкт-Петербург, Россия"),
    "новосибирск": (55.0084, 82.9357, "Новосибирск, Россия"),
    "novosibirsk": (55.0084, 82.9357, "Новосибирск, Россия"),
    "екатеринбург": (56.8389, 60.6057, "Екатеринбург, Россия"),
    "yekaterinburg": (56.8389, 60.6057, "Екатеринбург, Россия"),
    "казань": (55.7963, 49.1088, "Казань, Россия"),
    "kazan": (55.7963, 49.1088, "Казань, Россия"),
    "красноярск": (56.0153, 92.8932, "Красноярск, Россия"),
    "krasnoyarsk": (56.0153, 92.8932, "Красноярск, Россия"),
    "владивосток": (43.1155, 131.8855, "Владивосток, Россия"),
    "vladivostok": (43.1155, 131.8855, "Владивосток, Россия"),
    "сочи": (43.5855, 39.7231, "Сочи, Россия"),
    "sochi": (43.5855, 39.7231, "Сочи, Россия"),
    "краснодар": (45.0355, 38.9753, "Краснодар, Россия"),
    "krasnodar": (45.0355, 38.9753, "Краснодар, Россия"),
    "омск": (54.9885, 73.3242, "Омск, Россия"),
    "самара": (53.1959, 50.1002, "Самара, Россия"),
    "уфа": (54.7388, 55.9721, "Уфа, Россия"),
    "нижний новгород": (56.3269, 44.0059, "Нижний Новгород, Россия"),
    "ростов-на-дону": (47.2357, 39.7015, "Ростов-на-Дону, Россия"),
    "пермь": (58.0105, 56.2502, "Пермь, Россия"),
    "воронеж": (51.6720, 39.1843, "Воронеж, Россия"),
    "волгоград": (48.7080, 44.5133, "Волгоград, Россия"),
    "калининград": (54.7104, 20.4522, "Калининград, Россия"),
    "улан-удэ": (51.8335, 107.5841, "Улан-Удэ, Россия"),
    "чита": (52.0336, 113.5010, "Чита, Россия"),
    "хабаровск": (48.4827, 135.0838, "Хабаровск, Россия"),
    "томск": (56.4977, 84.9744, "Томск, Россия"),
    "тюмень": (57.1522, 65.5272, "Тюмень, Россия"),
    "минск": (53.9006, 27.5590, "Минск, Беларусь"),
    "алматы": (43.2220, 76.8512, "Алматы, Казахстан"),
    "астана": (51.1694, 71.4491, "Астана, Казахстан"),
    "ташкент": (41.2995, 69.2401, "Ташкент, Узбекистан"),
    "лондон": (51.5072, -0.1276, "Лондон, Великобритания"),
    "london": (51.5072, -0.1276, "Лондон, Великобритания"),
    "нью-йорк": (40.7128, -74.0060, "Нью-Йорк, США"),
    "new york": (40.7128, -74.0060, "Нью-Йорк, США"),
    "токио": (35.6762, 139.6503, "Токио, Япония"),
    "tokyo": (35.6762, 139.6503, "Токио, Япония"),
    "дубай": (25.2048, 55.2708, "Дубай, ОАЭ"),
    "dubai": (25.2048, 55.2708, "Дубай, ОАЭ"),
    "париж": (48.8566, 2.3522, "Париж, Франция"),
    "paris": (48.8566, 2.3522, "Париж, Франция"),
    "берлин": (52.5200, 13.4050, "Берлин, Германия"),
    "berlin": (52.5200, 13.4050, "Берлин, Германия"),
    "стамбул": (41.0082, 28.9784, "Стамбул, Турция"),
    "istanbul": (41.0082, 28.9784, "Стамбул, Турция"),
    "бангкок": (13.7563, 100.5018, "Бангкок, Таиланд"),
    "bangkok": (13.7563, 100.5018, "Бангкок, Таиланд"),
}


# ---------------------------------------------------------------------------
# 1. Keep-Alive Async HTTP/TLS Pool + 15 s Proxy Cache
# ---------------------------------------------------------------------------


class _LiveHttpClientPool:
    """Per-event-loop Keep-Alive `aiohttp.ClientSession` pool with 15 s proxy resolution cache."""

    def __init__(self) -> None:
        self._sessions: weakref.WeakKeyDictionary[
            asyncio.AbstractEventLoop, aiohttp.ClientSession
        ] = weakref.WeakKeyDictionary()
        self._proxy_cache: dict[str, Any] = {"proxy": None, "ts": 0.0}

    def clear_proxy_cache(self) -> None:
        self._proxy_cache["proxy"] = None
        self._proxy_cache["ts"] = 0.0

    async def get_global_proxy(self) -> Optional[str]:
        now = time.monotonic()
        if (
            self._proxy_cache["ts"] > 0.0
            and (now - float(self._proxy_cache["ts"])) < _LIVE_PROXY_CACHE_TTL_SEC
        ):
            return self._proxy_cache["proxy"]
        proxy = await proxy_router.ensure_proxy_for_context("global")
        self._proxy_cache["proxy"] = proxy
        self._proxy_cache["ts"] = time.monotonic()
        return proxy

    async def get_session(self) -> aiohttp.ClientSession:
        loop = asyncio.get_running_loop()
        sess = self._sessions.get(loop)
        if sess is not None and not sess.closed:
            return sess
        connector = aiohttp.TCPConnector(
            limit=16,
            limit_per_host=8,
            keepalive_timeout=60.0,
            ttl_dns_cache=300,
            enable_cleanup_closed=True,
        )
        timeout = aiohttp.ClientTimeout(total=90.0, connect=12.0, sock_read=45.0)
        sess = aiohttp.ClientSession(connector=connector, timeout=timeout)
        self._sessions[loop] = sess
        return sess

    async def close_all(self) -> None:
        items = list(self._sessions.items())
        self._sessions.clear()
        for _loop, sess in items:
            if sess is not None and not sess.closed:
                try:
                    await sess.close()
                except Exception:
                    pass
        self.clear_proxy_cache()


LIVE_HTTP_POOL = _LiveHttpClientPool()


async def shutdown_native_live_audio() -> None:
    """Gracefully close Keep-Alive HTTP/WS sessions on server shutdown."""
    await LIVE_HTTP_POOL.close_all()


# ---------------------------------------------------------------------------
# 2. Tier / Voice Normalization, Binary Audio Protocol & PCM Resampling
# ---------------------------------------------------------------------------


def normalize_chatgpt_voice_tier(raw_tier: Optional[str]) -> str:
    clean = str(raw_tier or "").strip().lower()
    if clean in ("chatgpt_voice_mini", "mini") or "mini" in clean:
        return "chatgpt_voice_mini"
    return "chatgpt_voice"


def get_tier_spec(tier_id: Optional[str]) -> dict[str, Any]:
    norm = normalize_chatgpt_voice_tier(tier_id)
    for item in CHATGPT_VOICE_TIERS:
        if item["id"] == norm:
            return item
    return CHATGPT_VOICE_TIERS[0]


def get_chatgpt_voice_public_models() -> list[dict[str, str]]:
    return [{"id": item["id"], "label": item["label"]} for item in CHATGPT_VOICE_TIERS]


def normalize_chatgpt_voice(raw_voice: Optional[str]) -> str:
    clean = str(raw_voice or "").strip().lower()
    if clean in OPENAI_CHATGPT_VOICES:
        return clean
    return DEFAULT_CHATGPT_VOICE


def encode_native_audio_frame(turn_seq: int, pcm24k_bytes: bytes) -> bytes:
    """Pack raw Int16LE 24 kHz mono PCM into ZeroHub `b"NA"` binary WS frame."""
    return NATIVE_AUDIO_FRAME_MAGIC + struct.pack(">H", int(turn_seq) & 0xFFFF) + pcm24k_bytes


def decode_native_audio_frame(frame: bytes) -> tuple[int, bytes]:
    """Unpack ZeroHub `b"NA"` binary WS frame into `(turn_seq, pcm24k_bytes)`."""
    if not isinstance(frame, (bytes, bytearray)) or len(frame) < 4:
        raise ValueError("Слишком короткий бинарный фрейм ChatGPT Voice")
    if bytes(frame[:2]) != NATIVE_AUDIO_FRAME_MAGIC:
        raise ValueError("Некорректный заголовок бинарного фрейма ChatGPT Voice")
    turn_seq = struct.unpack(">H", frame[2:4])[0]
    return int(turn_seq), bytes(frame[4:])


def resample_pcm16le(pcm_bytes: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Fast streaming linear-interpolation PCM16LE resampler (`16000 -> 24000` in < 0.1 ms)."""
    if not pcm_bytes:
        return b""
    even_len = len(pcm_bytes) - (len(pcm_bytes) % 2)
    if even_len < 2:
        return b""
    if int(src_rate) == int(dst_rate) or src_rate <= 0 or dst_rate <= 0:
        return pcm_bytes[:even_len]
    arr = np.frombuffer(pcm_bytes[:even_len], dtype="<i2").astype(np.float32)
    if arr.size <= 1:
        return pcm_bytes[:even_len]
    out_len = max(1, int(round(arr.size * float(dst_rate) / float(src_rate))))
    x_old = np.linspace(0.0, float(arr.size - 1), num=arr.size, dtype=np.float32)
    x_new = np.linspace(0.0, float(arr.size - 1), num=out_len, dtype=np.float32)
    resampled = np.interp(x_new, x_old, arr)
    return np.clip(np.rint(resampled), -32768.0, 32767.0).astype("<i2").tobytes()


def _is_loopback_url(url: str) -> bool:
    try:
        host = (urllib.parse.urlsplit(url).hostname or "").strip().lower()
    except Exception:
        return False
    return host in ("127.0.0.1", "localhost", "::1")


async def _resolve_proxy_for_url(url: str) -> Optional[str]:
    if _is_loopback_url(url):
        return None
    return await LIVE_HTTP_POOL.get_global_proxy()


def _build_openai_realtime_ws_url(model: str) -> str:
    base = (os.getenv("HUB_OPENAI_REALTIME_WS_URL", "") or "").strip() or OPENAI_REALTIME_DEFAULT_WS_URL
    parsed = urllib.parse.urlsplit(base)
    qs = urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
    if "model" not in qs:
        sep = "&" if parsed.query else "?"
        return f"{base}{sep}model={urllib.parse.quote(model, safe='')}"
    return base


def _get_openrouter_audio_url() -> str:
    custom = (os.getenv("HUB_OPENROUTER_AUDIO_API_URL", "") or "").strip()
    return custom or OPENROUTER_CHAT_COMPLETIONS_URL


def _get_openai_rest_base() -> str:
    custom = (os.getenv("HUB_OPENAI_REST_API_BASE", "") or "").strip().rstrip("/")
    return custom or OPENAI_REST_API_BASE


def _append_transcript_piece(current: str, piece: str) -> tuple[str, str]:
    """Merge incremental or cumulative transcript fragments cleanly."""
    raw = str(piece or "")
    if not raw:
        return current, ""
    if not current:
        return raw, raw
    if len(raw) >= len(current) and raw.startswith(current):
        delta = raw[len(current) :]
        return raw, delta
    need_space = (
        not current[-1].isspace()
        and not raw[0].isspace()
        and current[-1] not in ("-", "—", "(", "[", "/", "\n")
        and raw[0] not in (".", ",", "!", "?", ":", ";", ")", "]", "…", "-", "—", "\n")
        and current[-1] in ".!?:;,"
    )
    delta = (" " + raw) if need_space else raw
    return current + delta, delta


def _redact_key_from_error(msg: str, api_key: str) -> str:
    text = str(msg or "")
    if api_key and api_key in text:
        text = text.replace(api_key, "[REDACTED]")
    sanitized, _ = openrouter_service.sanitize_outbound_openrouter_text(text)
    return sanitized[:300]


# ---------------------------------------------------------------------------
# 3. Fast In-Memory Context Builder, Local Time & Unified Live Tools
# ---------------------------------------------------------------------------


LIVE_COMMON_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "get_live_weather",
            "description": (
                "Получить актуальную погоду прямо сейчас и прогноз на сегодня/завтра "
                "для любого города мира (на русском или английском, например 'Иркутск', 'Москва', 'Tokyo')."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "location": {
                        "type": "string",
                        "description": "Название города (например: Иркутск, Москва, Санкт-Петербург, Токио).",
                    },
                },
                "required": ["location"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "web_search",
            "description": (
                "Быстрый живой поиск в интернете актуальных новостей, курсов валют, цен, "
                "событий, расписаний и свежих фактов."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Поисковый запрос на русском или английском языке.",
                    },
                },
                "required": ["query"],
            },
        },
    },
]

LIVE_PROJECT_READ_TOOLS_SCHEMA: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "read_project_file",
            "description": (
                "Быстрое безопасное read-only чтение диапазона строк текстового файла проекта "
                "(внутри рабочей папки, без запуска терминала)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "path": {
                        "type": "string",
                        "description": "Относительный путь к файлу внутри проекта (например app/main.py).",
                    },
                    "start_line": {
                        "type": "integer",
                        "description": "Начальная строка (1-based, по умолчанию 1).",
                    },
                    "end_line": {
                        "type": "integer",
                        "description": "Конечная строка (по умолчанию start_line + 150, макс. 400 строк).",
                    },
                },
                "required": ["path"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_project_files",
            "description": (
                "Быстрый read-only поиск подстроки или регулярного выражения по файлам проекта "
                "(возвращает путь:строка: фрагмент)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Искомая подстрока или регулярное выражение.",
                    },
                    "path": {
                        "type": "string",
                        "description": "Подпапка или файл для сужения поиска (по умолчанию '.').",
                    },
                    "include_glob": {
                        "type": "string",
                        "description": "Необязательный glob-фильтр имён файлов (например '*.py').",
                    },
                    "case_insensitive": {
                        "type": "boolean",
                        "description": "Регистронезависимый поиск.",
                    },
                    "max_results": {
                        "type": "integer",
                        "description": "Максимум совпадений (по умолчанию 40).",
                    },
                },
                "required": ["query"],
            },
        },
    },
]


def _build_chat_completions_tools_payload(allow_read_tools: bool) -> list[dict[str, Any]]:
    tools = list(LIVE_COMMON_TOOLS_SCHEMA)
    if allow_read_tools:
        tools.extend(LIVE_PROJECT_READ_TOOLS_SCHEMA)
    return tools


def _build_openai_realtime_tools_payload(allow_read_tools: bool) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for item in _build_chat_completions_tools_payload(allow_read_tools):
        fn = item.get("function") if isinstance(item, dict) else None
        if not isinstance(fn, dict):
            continue
        out.append(
            {
                "type": "function",
                "name": str(fn.get("name") or ""),
                "description": str(fn.get("description") or ""),
                "parameters": dict(fn.get("parameters") or {}),
            }
        )
    return out


def format_local_datetime_context() -> str:
    """Format current server local date, weekday, time, and timezone for voice system prompt."""
    now_local = datetime.now().astimezone()
    weekday_ru = _RU_WEEKDAYS[now_local.weekday()]
    tz_label = now_local.strftime("%Z").strip()
    utc_off = now_local.strftime("%z")
    if utc_off and len(utc_off) == 5:
        utc_off_fmt = f"UTC{utc_off[:3]}:{utc_off[3:]}"
    else:
        utc_off_fmt = utc_off or "local"
    tz_str = f"{tz_label} ({utc_off_fmt})" if tz_label and tz_label != utc_off_fmt else utc_off_fmt
    return (
        f"[Текущие дата и время сервера]\n"
        f"Сегодня: {now_local.strftime('%Y-%m-%d')} ({weekday_ru}), "
        f"локальное время: {now_local.strftime('%H:%M')}, часовой пояс: {tz_str}."
    )


def _format_in_memory_project_passport(proj_memory: Optional[dict[str, Any]]) -> str:
    if not isinstance(proj_memory, dict):
        return ""
    overview = str(proj_memory.get("passport_overview") or proj_memory.get("overview") or "").strip()
    file_map = str(proj_memory.get("passport_file_map") or proj_memory.get("file_map") or "").strip()
    rules = str(proj_memory.get("passport_rules") or proj_memory.get("rules") or "").strip()
    parts: list[str] = []
    if overview:
        parts.append(f"## Обзор проекта\n{overview}")
    if file_map:
        parts.append(f"## Карта файлов\n{file_map}")
    if rules:
        parts.append(f"## Правила проекта\n{rules}")
    if not parts:
        return ""
    joined = "\n\n".join(parts)
    if len(joined) > _MAX_PASSPORT_CHARS:
        joined = joined[: _MAX_PASSPORT_CHARS - 24].rstrip() + "\n… [паспорт усечён]"
    return joined


def build_live_voice_messages(
    *,
    prompt: str,
    kind: str = "chat",
    project_name: str = "",
    chat_id: str = "",
    proj_memory: Optional[dict[str, Any]] = None,
    project_changelog: Optional[list[dict[str, Any]]] = None,
    recent_project_chats: Optional[list[dict[str, Any]]] = None,
    prev_chat_updated_at: str = "",
    project_scope_key: str = "",
    compacted_summary: str = "",
    history_messages: Optional[list[dict[str, Any]]] = None,
    user_custom_rules: str = "",
    sanitize_secrets: bool = True,
) -> list[dict[str, Any]]:
    """Build compact OpenAI-compatible `messages` strictly in memory (< 2 ms, 0 disk I/O)."""
    sys_sections: list[str] = [LIVE_VOICE_BASE_SYSTEM_PROMPT, format_local_datetime_context()]

    if user_custom_rules and user_custom_rules.strip():
        sys_sections.append(f"[Личные правила пользователя]\n{user_custom_rules.strip()[:2000]}")

    if kind == "project" and project_name:
        passport_txt = _format_in_memory_project_passport(proj_memory)
        if passport_txt:
            sys_sections.append(f"[Паспорт проекта `{project_name}`]\n{passport_txt}")
        pulse_txt = build_project_pulse_block(
            project_name=project_name,
            chat_id=chat_id,
            is_first_turn=True,
            scope_key=project_scope_key,
            changelog=project_changelog,
            recent_chats=recent_project_chats,
            prev_chat_updated_at=prev_chat_updated_at,
        )
        if pulse_txt:
            sys_sections.append(pulse_txt.strip())

    if compacted_summary and compacted_summary.strip():
        sys_sections.append(
            f"[Сжатая память предыдущей части диалога]\n{compacted_summary.strip()[:4000]}"
        )

    system_content = "\n\n".join(s for s in sys_sections if s)

    raw_hist = [
        m
        for m in (history_messages or [])
        if isinstance(m, dict)
        and m.get("role") in ("user", "assistant")
        and m.get("status") != "compacted"
    ]
    if raw_hist and raw_hist[-1].get("role") == "user":
        last_u_txt = str(raw_hist[-1].get("content") or "").strip()
        if last_u_txt == str(prompt or "").strip():
            raw_hist = raw_hist[:-1]

    selected_hist: list[dict[str, str]] = []
    budget = _MAX_HISTORY_CHARS
    for msg in reversed(raw_hist[-_MAX_HISTORY_MESSAGES:]):
        role = str(msg.get("role") or "user")
        txt = database._strip_injected_prompt_tags(str(msg.get("content") or "")).strip()
        if not txt:
            continue
        if len(txt) > 2500:
            txt = txt[:2480].rstrip() + "…"
        if budget - len(txt) < 0 and selected_hist:
            break
        budget -= len(txt)
        selected_hist.append({"role": role, "content": txt})
    selected_hist.reverse()

    clean_prompt = str(prompt or "").strip()
    if sanitize_secrets:
        system_content, _ = openrouter_service.sanitize_outbound_openrouter_text(system_content)
        clean_prompt, _ = openrouter_service.sanitize_outbound_openrouter_text(clean_prompt)
        for item in selected_hist:
            item["content"], _ = openrouter_service.sanitize_outbound_openrouter_text(item["content"])

    messages: list[dict[str, Any]] = [{"role": "system", "content": system_content}]
    messages.extend(selected_hist)
    messages.append({"role": "user", "content": clean_prompt})
    return messages


def build_native_live_system_prompt(
    *,
    kind: str,
    project_name: str,
    chat_id: str,
    proj_memory: Optional[dict[str, Any]],
    project_changelog: Optional[list[dict[str, Any]]],
    recent_project_chats: Optional[list[dict[str, Any]]],
    prev_chat_updated_at: str,
    project_scope_key: str,
    compacted_summary: str,
    history_messages: list[dict[str, Any]],
    user_custom_rules: str,
) -> tuple[str, list[dict[str, str]]]:
    """
    Assemble compact, secret-sanitized system prompt AND recent history items
    for both `OpenAIRealtimeSession` and `OpenRouterAudioSession`.
    """
    messages = build_live_voice_messages(
        prompt="__chatgpt_voice_init__",
        kind=kind,
        project_name=project_name,
        chat_id=chat_id,
        proj_memory=proj_memory,
        project_changelog=project_changelog,
        recent_project_chats=recent_project_chats,
        prev_chat_updated_at=prev_chat_updated_at,
        project_scope_key=project_scope_key,
        compacted_summary=compacted_summary,
        history_messages=history_messages,
        user_custom_rules=user_custom_rules,
        sanitize_secrets=True,
    )
    sys_base = ""
    hist_items: list[dict[str, str]] = []
    hist_lines: list[str] = []
    for m in messages:
        role = str(m.get("role") or "")
        content = str(m.get("content") or "").strip()
        if not content or content == "__chatgpt_voice_init__":
            continue
        if role == "system":
            sys_base = content
        elif role in ("user", "assistant"):
            hist_items.append({"role": role, "content": content})
            who = "Пользователь" if role == "user" else "Ассистент"
            snippet = content if len(content) <= 500 else (content[:490].rstrip() + "…")
            hist_lines.append(f"- {who}: {snippet}")

    parts = [sys_base] if sys_base else [LIVE_VOICE_BASE_SYSTEM_PROMPT, format_local_datetime_context()]
    if hist_lines:
        recent_summary = "\n".join(hist_lines[-10:])
        parts.append(f"[Последние реплики открытого чата]\n{recent_summary}")

    combined = "\n\n".join(p for p in parts if p).strip()
    sanitized, _ = openrouter_service.sanitize_outbound_openrouter_text(combined)
    return sanitized, hist_items[-10:]


def _execute_in_process_read_tool_sync(
    *,
    tool_name: str,
    args: dict[str, Any],
    user: dict[str, Any],
    chat_id: str,
    run_state: ActiveRun,
    project_dir: Path,
) -> str:
    """Execute read-only project tool strictly in-process through `workspace_mcp` Zero-Trust guards."""
    ws_root = project_dir.resolve()
    files_ctx = workspace_mcp.ResolvedFilesRun(
        user=user,
        chat_id=chat_id,
        run_state=run_state,
        workspace_dir=ws_root,
        project_dir=ws_root,
        uploads_dir=None,
        can_write=False,
    )
    if tool_name == "read_project_file":
        raw_path = str(args.get("path") or "").strip()
        s_line = max(1, int(args.get("start_line") or 1))
        raw_end = args.get("end_line")
        e_line = int(raw_end) if raw_end is not None else (s_line + 150)
        e_line = max(s_line, min(s_line + 399, e_line))
        out = workspace_mcp._sync_read_file(
            files_ctx,
            path=raw_path,
            start_line=s_line,
            end_line=e_line,
        )
    elif tool_name == "grep_project_files":
        out = workspace_mcp._sync_grep_search(
            files_ctx,
            query=str(args.get("query") or ""),
            path=str(args.get("path") or "."),
            is_regex=bool(args.get("is_regex", False)),
            case_insensitive=bool(args.get("case_insensitive", True)),
            include_glob=str(args.get("include_glob") or ""),
            max_results=max(1, min(60, int(args.get("max_results") or 40))),
        )
    else:
        raise ValueError(f"Неизвестный инструмент чтения: {tool_name}")

    if len(out) > _MAX_TOOL_RESULT_CHARS:
        out = out[: _MAX_TOOL_RESULT_CHARS - 28].rstrip() + "\n… [результат усечён]"
    return out


# ---------------------------------------------------------------------------
# 4. Live Internet Tools: `get_live_weather` & `web_search`
# ---------------------------------------------------------------------------


def _describe_wmo_code(code: Any) -> str:
    try:
        c = int(code)
    except (TypeError, ValueError):
        return "переменная погода"
    return _WMO_WEATHER_CODES_RU.get(c, f"код погоды {c}")


def _lookup_fallback_city(location: str) -> Optional[tuple[float, float, str]]:
    clean = re.sub(r"\s+", " ", str(location or "").strip().lower()).strip(" ,.!?;:")
    if not clean:
        return None
    if clean in _FALLBACK_CITY_COORDS:
        return _FALLBACK_CITY_COORDS[clean]
    # Also match common Russian prepositional forms ("в иркутске" -> "иркутск", "в москве" -> "москва")
    stripped = re.sub(r"^(?:в|во|г\.?|город)\s+", "", clean).strip()
    if stripped in _FALLBACK_CITY_COORDS:
        return _FALLBACK_CITY_COORDS[stripped]
    for key, coords in _FALLBACK_CITY_COORDS.items():
        if len(key) >= 4 and (stripped.startswith(key[:-1]) or key.startswith(stripped)):
            return coords
    return None


async def execute_get_live_weather(location: str, *, timeout_sec: float = 4.5) -> str:
    """
    Fetch real-time weather & 2-day forecast for any city worldwide via Open-Meteo
    (0 API keys, ~150 ms through `LIVE_HTTP_POOL` + `proxy_router`).
    """
    raw_loc = re.sub(r"\s+", " ", str(location or "").strip())
    if not raw_loc:
        raise ValueError("Не указано название города для прогноза погоды.")

    geocode_base = (os.getenv("HUB_WEATHER_GEOCODE_URL", "") or "").strip() or WEATHER_GEOCODE_DEFAULT_URL
    forecast_base = (os.getenv("HUB_WEATHER_FORECAST_URL", "") or "").strip() or WEATHER_FORECAST_DEFAULT_URL
    session = await LIVE_HTTP_POOL.get_session()
    req_timeout = aiohttp.ClientTimeout(total=timeout_sec)

    lat: Optional[float] = None
    lon: Optional[float] = None
    place_label = raw_loc

    # 1. Geocode city name via Open-Meteo Geocoding API (fallback to built-in RF/world table)
    try:
        geo_qs = urllib.parse.urlencode(
            {"name": raw_loc, "count": 1, "language": "ru", "format": "json"}
        )
        geo_sep = "&" if "?" in geocode_base else "?"
        geo_url = f"{geocode_base}{geo_sep}{geo_qs}"
        geo_proxy = await _resolve_proxy_for_url(geo_url)
        async with session.get(geo_url, proxy=geo_proxy or None, timeout=req_timeout) as resp:
            if resp.status == 200:
                geo_data = await resp.json(content_type=None)
                results = geo_data.get("results") if isinstance(geo_data, dict) else None
                if isinstance(results, list) and results:
                    top = results[0] if isinstance(results[0], dict) else {}
                    if top.get("latitude") is not None and top.get("longitude") is not None:
                        lat = float(top["latitude"])
                        lon = float(top["longitude"])
                        city_n = str(top.get("name") or raw_loc).strip()
                        country_n = str(top.get("country") or "").strip()
                        place_label = f"{city_n}, {country_n}" if country_n else city_n
    except Exception as geo_exc:
        logger.debug("[live-weather] geocode fallback for '%s': %s", raw_loc, geo_exc)

    if lat is None or lon is None:
        fb = _lookup_fallback_city(raw_loc)
        if fb is not None:
            lat, lon, place_label = fb
        else:
            raise ValueError(f"Город «{raw_loc}» не найден в геокодере погоды.")

    # 2. Fetch live current conditions + 2-day forecast
    fc_qs = urllib.parse.urlencode(
        {
            "latitude": f"{lat:.4f}",
            "longitude": f"{lon:.4f}",
            "current": (
                "temperature_2m,apparent_temperature,"
                "relative_humidity_2m,weather_code,wind_speed_10m"
            ),
            "daily": "temperature_2m_max,temperature_2m_min",
            "timezone": "auto",
            "forecast_days": 2,
        }
    )
    fc_sep = "&" if "?" in forecast_base else "?"
    fc_url = f"{forecast_base}{fc_sep}{fc_qs}"
    fc_proxy = await _resolve_proxy_for_url(fc_url)
    async with session.get(fc_url, proxy=fc_proxy or None, timeout=req_timeout) as resp:
        if resp.status != 200:
            raise RuntimeError(f"Сервис погоды вернул HTTP {resp.status}")
        fc_data = await resp.json(content_type=None)

    if not isinstance(fc_data, dict):
        raise RuntimeError("Некорректный ответ сервиса погоды")

    cur = fc_data.get("current") if isinstance(fc_data.get("current"), dict) else {}
    daily = fc_data.get("daily") if isinstance(fc_data.get("daily"), dict) else {}

    temp = cur.get("temperature_2m")
    feels = cur.get("apparent_temperature")
    hum = cur.get("relative_humidity_2m")
    wind_kmh = cur.get("wind_speed_10m")
    wmo_desc = _describe_wmo_code(cur.get("weather_code"))

    parts: list[str] = [f"Погода ({place_label}):"]
    if temp is not None:
        parts.append(f"сейчас {float(temp):.1f}°C")
    if feels is not None:
        parts.append(f"(ощущается как {float(feels):.1f}°C)")
    parts.append(f"— {wmo_desc}.")
    if wind_kmh is not None:
        wk = float(wind_kmh)
        wms = wk / 3.6
        parts.append(f"Ветер {wk:.1f} км/ч ({wms:.1f} м/с).")
    if hum is not None:
        parts.append(f"Влажность {int(round(float(hum)))}%.")

    tmax = daily.get("temperature_2m_max") if isinstance(daily.get("temperature_2m_max"), list) else []
    tmin = daily.get("temperature_2m_min") if isinstance(daily.get("temperature_2m_min"), list) else []
    if tmin and tmax:
        parts.append(f"Сегодня: от {float(tmin[0]):.1f}°C до {float(tmax[0]):.1f}°C.")
    if len(tmin) >= 2 and len(tmax) >= 2:
        parts.append(f"Завтра: от {float(tmin[1]):.1f}°C до {float(tmax[1]):.1f}°C.")

    return " ".join(parts)


_HTML_TAG_RE = re.compile(r"<[^>]+>")
_DDG_LINK_RE = re.compile(
    r'<a[^>]*class="[^"]*result__a[^"]*"[^>]*href="([^"]*)"[^>]*>(.*?)</a>',
    re.IGNORECASE | re.DOTALL,
)
_DDG_SNIPPET_RE = re.compile(
    r'<(?:a|div|span)[^>]*class="[^"]*result__snippet[^"]*"[^>]*>(.*?)</(?:a|div|span)>',
    re.IGNORECASE | re.DOTALL,
)
_DDG_CAPTCHA_MARKERS = (
    "anomaly-modal",
    "bots use duckduckgo",
    "please complete the following challenge",
    "g-recaptcha",
    "cf-turnstile",
)


def _strip_html_clean(fragment: str) -> str:
    txt = _HTML_TAG_RE.sub(" ", str(fragment or ""))
    txt = html.unescape(txt)
    return re.sub(r"\s+", " ", txt).strip()


def _parse_duckduckgo_html_results(raw_html: str, *, max_items: int = 5) -> list[tuple[str, str]]:
    low = (raw_html or "").lower()
    if any(marker in low for marker in _DDG_CAPTCHA_MARKERS):
        return []
    links = _DDG_LINK_RE.findall(raw_html or "")
    snippets = _DDG_SNIPPET_RE.findall(raw_html or "")
    out: list[tuple[str, str]] = []
    for idx, (_href, raw_title) in enumerate(links[:max_items]):
        title = _strip_html_clean(raw_title)
        snip = _strip_html_clean(snippets[idx]) if idx < len(snippets) else ""
        if title or snip:
            out.append((title or "Результат", snip))
    return out


async def _search_wikipedia_fallback(
    query: str,
    *,
    session: aiohttp.ClientSession,
    timeout_sec: float,
) -> list[tuple[str, str]]:
    custom_wiki = (os.getenv("HUB_WIKI_SEARCH_URL", "") or "").strip()
    has_cyrillic = bool(re.search(r"[А-Яа-яЁё]", query))
    if custom_wiki:
        urls_to_try = [custom_wiki]
    elif has_cyrillic:
        urls_to_try = [WIKI_RU_SEARCH_DEFAULT_URL, WIKI_EN_SEARCH_DEFAULT_URL]
    else:
        urls_to_try = [WIKI_EN_SEARCH_DEFAULT_URL, WIKI_RU_SEARCH_DEFAULT_URL]

    req_timeout = aiohttp.ClientTimeout(total=timeout_sec)
    headers = {"User-Agent": "ZeroHub/1.0 (ChatGPTVoiceSearch)"}
    for wiki_base in urls_to_try:
        try:
            qs = urllib.parse.urlencode(
                {
                    "action": "query",
                    "list": "search",
                    "srsearch": query,
                    "srlimit": 3,
                    "utf8": 1,
                    "format": "json",
                }
            )
            sep = "&" if "?" in wiki_base else "?"
            url = f"{wiki_base}{sep}{qs}"
            proxy_url = await _resolve_proxy_for_url(url)
            async with session.get(
                url, headers=headers, proxy=proxy_url or None, timeout=req_timeout
            ) as resp:
                if resp.status != 200:
                    continue
                payload = await resp.json(content_type=None)
                hits = (
                    ((payload.get("query") or {}).get("search") or [])
                    if isinstance(payload, dict)
                    else []
                )
                results: list[tuple[str, str]] = []
                for h in hits[:3]:
                    if not isinstance(h, dict):
                        continue
                    title = _strip_html_clean(str(h.get("title") or ""))
                    snip = _strip_html_clean(str(h.get("snippet") or ""))
                    if title or snip:
                        results.append((title or "Wikipedia", snip))
                if results:
                    return results
        except Exception as exc:
            logger.debug("[live-web-search] wiki fallback failed (%s): %s", wiki_base, exc)
    return []


async def execute_web_search(query: str, *, timeout_sec: float = 4.5) -> str:
    """
    Live web search for facts, news, exchange rates, and current events (`timeout = 4.5 s`).
    Uses DuckDuckGo HTML endpoint (regex/html.unescape parser, 0 extra deps) with automatic
    Wikipedia Search API fallback if DuckDuckGo returns empty results or anti-bot HTML.
    """
    clean_q = re.sub(r"\s+", " ", str(query or "").strip())
    if not clean_q:
        raise ValueError("Пустой поисковый запрос.")

    search_base = (os.getenv("HUB_WEB_SEARCH_URL", "") or "").strip() or WEB_SEARCH_DEFAULT_URL
    session = await LIVE_HTTP_POOL.get_session()
    t_start = time.monotonic()
    results: list[tuple[str, str]] = []
    source_label = "DuckDuckGo"

    try:
        qs = urllib.parse.urlencode({"q": clean_q, "kl": "ru-ru"})
        sep = "&" if "?" in search_base else "?"
        url = f"{search_base}{sep}{qs}"
        proxy_url = await _resolve_proxy_for_url(url)
        headers = {
            "User-Agent": (
                "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
            ),
            "Accept-Language": "ru-RU,ru;q=0.9,en-US;q=0.8,en;q=0.7",
        }
        req_timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with session.get(
            url, headers=headers, proxy=proxy_url or None, timeout=req_timeout
        ) as resp:
            if resp.status == 200:
                raw_html = await resp.text(errors="replace")
                results = _parse_duckduckgo_html_results(raw_html, max_items=5)
    except Exception as exc:
        logger.debug("[live-web-search] DDG error for '%s': %s", clean_q, exc)

    if not results:
        rem_timeout = max(1.5, timeout_sec - (time.monotonic() - t_start))
        wiki_res = await _search_wikipedia_fallback(
            clean_q, session=session, timeout_sec=rem_timeout
        )
        if wiki_res:
            results = wiki_res
            source_label = "Wikipedia"

    if not results:
        return f"По запросу «{clean_q}» свежих результатов веб-поиска не найдено."

    lines = [f"Результаты поиска ({source_label}) по запросу «{clean_q}»:"]
    for idx, (title, snip) in enumerate(results[:5], start=1):
        entry = f"{idx}. {title}: {snip}" if snip else f"{idx}. {title}"
        lines.append(entry[:420])
    out = "\n".join(lines)
    sanitized, _ = openrouter_service.sanitize_outbound_openrouter_text(out)
    return sanitized[:3600]


# ---------------------------------------------------------------------------
# 5. Chat Context Resolution & SQLite/WS Transcript Synchronizer
# ---------------------------------------------------------------------------


async def _resolve_chat_context_for_native_call(
    ws_user: dict[str, Any],
    chat_id: str,
) -> dict[str, Any]:
    """Validate RBAC access to `chat_id` and gather project/memory/history context."""
    clean_cid = str(chat_id or "").strip()
    if not clean_cid:
        raise ValueError("Для ChatGPT Voice требуется активный chat_id")

    chat = await database.get_chat(clean_cid)
    if not chat:
        raise ValueError("Чат не найден")

    is_admin = str(ws_user.get("role") or "").strip().lower() == "admin"
    user_id = str(ws_user.get("id") or "admin").strip() or "admin"
    shared_proj: Optional[dict[str, Any]] = None
    shared_members: Optional[set[str]] = None

    if chat.get("kind") == "project" and chat.get("project_name"):
        sp = await database.get_shared_project_by_name(str(chat["project_name"]))
        if sp:
            allowed = is_admin or user_id in (sp.get("member_ids") or [])
            if not allowed:
                raise PermissionError("Нет доступа к этому общему проекту")
            shared_proj = sp
            shared_members = set(sp.get("member_ids") or [])
        else:
            if chat.get("owner_id", "admin") != user_id and not is_admin:
                raise PermissionError("Нет доступа к этому чату")
    else:
        if chat.get("owner_id", "admin") != user_id and not is_admin:
            raise PermissionError("Нет доступа к этому чату")

    resolved_project_dir: Optional[Path] = None
    proj_memory: Optional[dict[str, Any]] = None
    project_changelog: list[dict[str, Any]] = []
    recent_project_chats: list[dict[str, Any]] = []
    project_scope_key = ""

    kind = str(chat.get("kind") or "chat")
    project_name = str(chat.get("project_name") or "").strip()
    if kind == "project" and project_name:
        shared_projs = await database.list_shared_projects(
            for_user_id=user_id, is_admin=is_admin
        )
        resolved = await asyncio.to_thread(
            brain_reader.resolve_user_project,
            project_name,
            ws_user,
            shared_projs,
        )
        if resolved and resolved.get("path"):
            cand_dir = Path(resolved["path"])
            if cand_dir.is_dir():
                resolved_project_dir = cand_dir.resolve()
            proj_owner_id = str(chat.get("owner_id") or user_id or "admin")
            project_scope_key = database.build_project_memory_scope_key(
                str(resolved["name"]),
                proj_owner_id,
                is_shared=bool(resolved.get("is_shared")),
            )
            proj_memory = await database.get_project_memory(
                project_scope_key,
                project_name=str(resolved["name"]),
                owner_id=proj_owner_id,
            )
            if isinstance(proj_memory, dict) and isinstance(proj_memory.get("changelog"), list):
                project_changelog = list(proj_memory["changelog"])
            try:
                recent_project_chats = await database.list_chats(
                    kind="project",
                    project_name=str(resolved["name"]),
                    owner_id=None if (shared_proj or is_admin) else user_id,
                    limit=6,
                    include_context_pct=False,
                )
            except Exception:
                recent_project_chats = []

    history_messages = await database.get_messages(clean_cid, include_thinking=False)
    sys_prompt, hist_items = build_native_live_system_prompt(
        kind=kind,
        project_name=project_name,
        chat_id=clean_cid,
        proj_memory=proj_memory,
        project_changelog=project_changelog,
        recent_project_chats=recent_project_chats,
        prev_chat_updated_at=str(chat.get("updated_at") or ""),
        project_scope_key=project_scope_key,
        compacted_summary=str(chat.get("compacted_summary") or ""),
        history_messages=history_messages,
        user_custom_rules=str(ws_user.get("custom_rules") or ""),
    )

    return {
        "chat": chat,
        "chat_id": clean_cid,
        "kind": kind,
        "project_name": project_name,
        "shared_members": shared_members,
        "resolved_project_dir": resolved_project_dir,
        "project_scope_key": project_scope_key,
        "sys_prompt": sys_prompt,
        "history_items": hist_items,
    }


class _NativeTranscriptSync:
    """
    Coordinates atomic persistence of ChatGPT Voice turns into SQLite `messages`
    (WITHOUT ever mutating `chat.model`), unified tool execution, and real-time
    broadcasts via `ws_manager` + `/ws/voice`.
    """

    def __init__(
        self,
        *,
        user: dict[str, Any],
        chat: dict[str, Any],
        shared_members: Optional[set[str]],
        resolved_project_dir: Optional[Path],
        project_scope_key: str,
        transport: str,  # "openai_realtime" | "openrouter_audio"
        tier_id: str,
        resolved_model: str,
        ws_manager: Any,
        send_client_json: Callable[[dict[str, Any]], Awaitable[None]],
        send_client_bytes: Callable[[bytes], Awaitable[None]],
    ) -> None:
        self.user = user
        self.user_id = str(user.get("id") or "admin").strip() or "admin"
        self.chat = chat
        self.chat_id = str(chat["id"])
        self.kind = str(chat.get("kind") or "chat")
        self.project_name = str(chat.get("project_name") or "")
        self.shared_members = shared_members
        self.resolved_project_dir = resolved_project_dir
        self.project_scope_key = project_scope_key
        self.transport = transport
        self.contour_name = transport
        self.tier_id = normalize_chatgpt_voice_tier(tier_id)
        self.model_tag = self.tier_id
        self.resolved_model = resolved_model
        self.ws_manager = ws_manager
        self.send_client_json = send_client_json
        self.send_client_bytes = send_client_bytes

        self.turn_seq: int = 1
        self._pcm_odd_carry: bytes = b""
        self._state_lock = asyncio.Lock()

        # Per-turn transcript buffers
        self._user_text: str = ""
        self._user_msg: Optional[dict[str, Any]] = None
        self._assistant_msg: Optional[dict[str, Any]] = None
        self._assistant_text: str = ""
        self._assistant_tool_calls: list[dict[str, Any]] = []
        self._step_counter: int = 0
        self._delta_seq: int = 0
        self._turn_started_mono: float = 0.0

    def _bump_turn_seq(self) -> int:
        nxt = (self.turn_seq + 1) & 0xFFFF
        self.turn_seq = nxt if nxt > 0 else 1
        self._pcm_odd_carry = b""
        return self.turn_seq

    async def _broadcast_chat(self, payload: dict[str, Any]) -> None:
        if self.ws_manager is None:
            return
        try:
            await self.ws_manager.broadcast_for_chat(
                self.chat,
                payload,
                shared_member_ids=self.shared_members,
            )
        except Exception as exc:
            logger.debug("[chatgpt-voice] broadcast_for_chat skipped: %s", exc)

    async def start_pending_user_placeholder(self, placeholder: str = _OR_USER_PLACEHOLDER) -> dict[str, Any]:
        """Insert a user placeholder card immediately (0 ms wait before streaming audio reply)."""
        async with self._state_lock:
            self._user_text = placeholder
            user_msg = await database.add_message(
                self.chat_id,
                user_id=self.user_id,
                role="user",
                content=placeholder,
                model=self.model_tag,
                usage={"live_contour": self.contour_name, "resolved_model": self.resolved_model},
                status="done",
            )
            self._user_msg = user_msg
        await self._broadcast_chat(
            {"type": "user_message", "chat_id": self.chat_id, "message": user_msg}
        )
        return user_msg

    async def update_user_message_transcript(self, msg_id: int, transcript_text: str) -> None:
        """Smoothly replace placeholder text once background local ASR completes."""
        clean = str(transcript_text or "").strip()
        if not clean or not msg_id:
            return
        updated = await database.update_message(int(msg_id), content=clean)
        if not updated:
            return
        async with self._state_lock:
            if self._user_msg is not None and int(self._user_msg.get("id") or 0) == int(msg_id):
                self._user_msg = updated
                self._user_text = clean
        await self._broadcast_chat(
            {"type": "user_message_updated", "chat_id": self.chat_id, "message": updated}
        )
        await self.send_client_json(
            {
                "type": "native_user_transcript",
                "text": clean,
                "final": True,
                "turn_seq": self.turn_seq,
            }
        )

    async def _flush_user_message_locked(self) -> None:
        clean_u = self._user_text.strip()
        if not clean_u:
            return
        if self._user_msg is None:
            user_msg = await database.add_message(
                self.chat_id,
                user_id=self.user_id,
                role="user",
                content=clean_u,
                model=self.model_tag,
                usage={"live_contour": self.contour_name, "resolved_model": self.resolved_model},
                status="done",
            )
            self._user_msg = user_msg
            await self._broadcast_chat(
                {"type": "user_message", "chat_id": self.chat_id, "message": user_msg}
            )
        elif str(self._user_msg.get("content") or "") != clean_u:
            updated = await database.update_message(
                int(self._user_msg["id"]),
                content=clean_u,
            )
            if updated:
                self._user_msg = updated
                await self._broadcast_chat(
                    {"type": "user_message_updated", "chat_id": self.chat_id, "message": updated}
                )

    async def _ensure_assistant_started_locked(self) -> dict[str, Any]:
        if self._assistant_msg is not None:
            return self._assistant_msg
        await self._flush_user_message_locked()
        self._turn_started_mono = time.perf_counter()
        self._delta_seq = 0
        self._step_counter = 0
        self._assistant_text = ""
        self._assistant_tool_calls = []
        asst_msg = await database.add_message(
            self.chat_id,
            user_id=self.user_id,
            role="assistant",
            content="",
            thinking="",
            tool_calls=[],
            model=self.model_tag,
            usage={"live_contour": self.contour_name, "resolved_model": self.resolved_model},
            status="streaming",
        )
        self._assistant_msg = asst_msg
        await self._broadcast_chat(
            {
                "type": "assistant_start",
                "chat_id": self.chat_id,
                "gen_started_at_ms": int(time.time() * 1000),
                "message": asst_msg,
            }
        )
        await self.send_client_json(
            {"type": "native_state", "state": "speaking", "turn_seq": self.turn_seq}
        )
        return asst_msg

    async def on_user_transcript(self, text_piece: str, *, completed: bool = False) -> None:
        raw = str(text_piece or "")
        if not raw.strip():
            return
        async with self._state_lock:
            if completed and (not self._user_text or self._user_text == _OR_USER_PLACEHOLDER):
                self._user_text = raw.strip()
            else:
                self._user_text, _ = _append_transcript_piece(self._user_text, raw)
            display_u = self._user_text.strip()
            if completed or self._assistant_msg is not None:
                await self._flush_user_message_locked()
        if display_u:
            await self.send_client_json(
                {
                    "type": "native_user_transcript",
                    "text": display_u,
                    "final": bool(completed),
                    "turn_seq": self.turn_seq,
                }
            )

    async def on_assistant_audio_pcm24k(self, pcm_bytes: bytes) -> None:
        if not pcm_bytes:
            return
        async with self._state_lock:
            await self._ensure_assistant_started_locked()
            buf = self._pcm_odd_carry + pcm_bytes
            if len(buf) % 2 == 1:
                self._pcm_odd_carry = buf[-1:]
                buf = buf[:-1]
            else:
                self._pcm_odd_carry = b""
            seq = self.turn_seq
        if buf:
            await self.send_client_bytes(encode_native_audio_frame(seq, buf))

    async def on_assistant_transcript(self, text_piece: str) -> None:
        raw = str(text_piece or "")
        if not raw:
            return
        async with self._state_lock:
            asst_msg = await self._ensure_assistant_started_locked()
            new_full, delta = _append_transcript_piece(self._assistant_text, raw)
            if not delta:
                return
            self._assistant_text = new_full
            self._delta_seq += 1
            msg_id = int(asst_msg["id"])
            seq_val = self._delta_seq
            turn_seq = self.turn_seq
        await self._broadcast_chat(
            {
                "type": "text_delta",
                "chat_id": self.chat_id,
                "message_id": msg_id,
                "delta": delta,
                "seq": seq_val,
            }
        )
        await self.send_client_json(
            {
                "type": "native_assistant_transcript",
                "delta": delta,
                "text": new_full,
                "turn_seq": turn_seq,
            }
        )

    async def execute_tool(
        self,
        *,
        call_id: str,
        tool_name: str,
        args: dict[str, Any],
    ) -> dict[str, Any]:
        """Execute weather, web search, or Zero-Trust project read tools and emit `tool_step`."""
        clean_name = str(tool_name or "").strip()
        safe_args = dict(args) if isinstance(args, dict) else {}
        async with self._state_lock:
            asst_msg = await self._ensure_assistant_started_locked()
            msg_id = int(asst_msg["id"])
            self._step_counter += 1
            step_entry: dict[str, Any] = {
                "id": str(call_id or f"voice_tool_{self._step_counter}"),
                "step_index": self._step_counter,
                "name": clean_name,
                "parameters": safe_args,
                "state": "ACTIVE",
                "status": "running",
                "output": "",
            }
            self._assistant_tool_calls.append(step_entry)
            self._delta_seq += 1
            seq_start = self._delta_seq

        compact_start = database.compact_tool_calls_payload([step_entry])[0]
        await self._broadcast_chat(
            {
                "type": "tool_step",
                "chat_id": self.chat_id,
                "message_id": msg_id,
                "step": compact_start,
                "seq": seq_start,
            }
        )
        await self.send_client_json(
            {
                "type": "native_tool_call",
                "name": clean_name,
                "parameters": safe_args,
                "status": "running",
                "turn_seq": self.turn_seq,
            }
        )

        ok = False
        result_text = ""
        try:
            if clean_name == "get_live_weather":
                loc = str(safe_args.get("location") or safe_args.get("city") or "").strip()
                result_text = await execute_get_live_weather(loc)
                ok = True
            elif clean_name == "web_search":
                q = str(safe_args.get("query") or "").strip()
                result_text = await execute_web_search(q)
                ok = True
            elif clean_name in ("read_project_file", "grep_project_files"):
                if (
                    self.kind != "project"
                    or self.resolved_project_dir is None
                    or not self.resolved_project_dir.is_dir()
                ):
                    result_text = "Инструменты чтения файлов доступны только в проектном чате."
                    ok = False
                else:
                    run_state = ActiveRun(
                        chat_id=self.chat_id,
                        user_id=self.user_id,
                        project_name=self.project_name,
                        chat_title=str(self.chat.get("title") or ""),
                        access_mode="read_only",
                        scope_key=self.project_scope_key,
                        kind=self.kind,
                        project_dir=self.resolved_project_dir,
                        workspace_dir=self.resolved_project_dir,
                        model=self.model_tag,
                        engine=self.contour_name,
                    )
                    raw_out = await asyncio.to_thread(
                        _execute_in_process_read_tool_sync,
                        tool_name=clean_name,
                        args=safe_args,
                        user=self.user,
                        chat_id=self.chat_id,
                        run_state=run_state,
                        project_dir=self.resolved_project_dir,
                    )
                    result_text, _ = openrouter_service.sanitize_outbound_openrouter_text(raw_out)
                    ok = True
            else:
                result_text = f"Неизвестный инструмент: {clean_name}"
                ok = False
        except Exception as exc:
            err_sanitized, _ = openrouter_service.sanitize_outbound_openrouter_text(str(exc))
            result_text = f"Ошибка инструмента `{clean_name}`: {err_sanitized}"
            ok = False

        async with self._state_lock:
            step_entry["state"] = "DONE" if ok else "ERROR"
            step_entry["status"] = "done" if ok else "error"
            step_entry["output"] = result_text[:1200]
            self._delta_seq += 1
            seq_done = self._delta_seq

        compact_done = database.compact_tool_calls_payload([step_entry])[0]
        await self._broadcast_chat(
            {
                "type": "tool_step",
                "chat_id": self.chat_id,
                "message_id": msg_id,
                "step": compact_done,
                "seq": seq_done,
            }
        )
        await self.send_client_json(
            {
                "type": "native_tool_call",
                "name": clean_name,
                "status": "done" if ok else "error",
                "turn_seq": self.turn_seq,
            }
        )
        return {"ok": ok, "output": result_text}

    async def on_turn_complete(self) -> str:
        async with self._state_lock:
            await self._flush_user_message_locked()
            asst_msg = self._assistant_msg
            final_text = self._assistant_text.strip()
            tool_calls = list(self._assistant_tool_calls)
            dur_ms = (
                max(0, int(round((time.perf_counter() - self._turn_started_mono) * 1000.0)))
                if self._turn_started_mono > 0.0
                else 0
            )
            cur_turn_seq = self.turn_seq

            self._user_text = ""
            self._user_msg = None
            self._assistant_msg = None
            self._assistant_text = ""
            self._assistant_tool_calls = []
            self._step_counter = 0
            self._delta_seq = 0
            self._turn_started_mono = 0.0
            self._pcm_odd_carry = b""

        if asst_msg is not None:
            usage_done = {
                "live_contour": self.contour_name,
                "resolved_model": self.resolved_model,
                "duration_ms": dur_ms,
            }
            saved = await database.update_message(
                int(asst_msg["id"]),
                content=final_text,
                tool_calls=tool_calls,
                usage=usage_done,
                model=self.model_tag,
                status="done",
            )
            updated_chat = await database.get_chat(self.chat_id)
            ctx_stats = (
                await database.compute_single_chat_context_stats(updated_chat)
                if updated_chat
                else None
            )
            if isinstance(updated_chat, dict):
                updated_chat["is_generating"] = False
                updated_chat["is_shared_project"] = self.shared_members is not None
                updated_chat["context_stats"] = ctx_stats
                if ctx_stats:
                    updated_chat["context_pct"] = float(ctx_stats.get("pct") or 0.0)
                    updated_chat["context_used_tokens"] = int(ctx_stats.get("used_tokens") or 0)
                updated_chat.pop("compacted_summary", None)
            await self._broadcast_chat(
                {
                    "type": "turn_done",
                    "chat_id": self.chat_id,
                    "message": saved,
                    "chat": updated_chat,
                    "context_stats": ctx_stats,
                }
            )

        await self.send_client_json(
            {
                "type": "native_turn_done",
                "turn_seq": cur_turn_seq,
                "text": final_text,
            }
        )
        return final_text

    async def on_interrupted(self, *, emit_client_event: bool = True) -> int:
        async with self._state_lock:
            new_seq = self._bump_turn_seq()
            asst_msg = self._assistant_msg
            partial_text = self._assistant_text.strip()
            tool_calls = [
                {
                    **tc,
                    "state": "ERROR" if str(tc.get("state") or "") == "ACTIVE" else tc.get("state"),
                    "status": "interrupted" if str(tc.get("status") or "") == "running" else tc.get("status"),
                }
                for tc in self._assistant_tool_calls
            ]
            dur_ms = (
                max(0, int(round((time.perf_counter() - self._turn_started_mono) * 1000.0)))
                if self._turn_started_mono > 0.0
                else 0
            )
            self._user_text = ""
            self._user_msg = None
            self._assistant_msg = None
            self._assistant_text = ""
            self._assistant_tool_calls = []
            self._step_counter = 0
            self._delta_seq = 0
            self._turn_started_mono = 0.0

        if emit_client_event:
            await self.send_client_json(
                {"type": "native_interrupted", "turn_seq": new_seq}
            )

        if asst_msg is not None:
            usage_cancel = {
                "live_contour": self.contour_name,
                "resolved_model": self.resolved_model,
                "interrupted_by_voice": True,
                "duration_ms": dur_ms,
            }
            saved = await database.update_message(
                int(asst_msg["id"]),
                content=partial_text,
                tool_calls=tool_calls,
                usage=usage_cancel,
                model=self.model_tag,
                status="cancelled",
            )
            ctx_stats = await database.compute_single_chat_context_stats(
                {**self.chat, "is_generating": False}
            )
            await self._broadcast_chat(
                {
                    "type": "turn_cancelled",
                    "chat_id": self.chat_id,
                    "message": saved,
                    "context_stats": ctx_stats,
                }
            )
        return new_seq

    async def finalize_on_disconnect(self) -> None:
        """Ensure no assistant message stays stuck in `streaming` on disconnect."""
        async with self._state_lock:
            has_open = self._assistant_msg is not None
        if has_open:
            await self.on_interrupted(emit_client_event=False)


# ---------------------------------------------------------------------------
# 6. Transport 1: Direct OpenAI Realtime (`OpenAIRealtimeSession`)
# ---------------------------------------------------------------------------


class OpenAIRealtimeSession:
    """Full-duplex WebSocket bridge for OpenAI Realtime API (`semantic_vad`, 24 kHz PCM16)."""

    transport = "openai_realtime"

    def __init__(
        self,
        *,
        api_key: str,
        tier_id: str,
        voice_id: str,
        sys_prompt: str,
        allow_read_tools: bool,
        transcript_sync: _NativeTranscriptSync,
        custom_model: str = "",
    ) -> None:
        self.api_key = str(api_key or "").strip()
        self.tier_id = normalize_chatgpt_voice_tier(tier_id)
        self.custom_model = str(custom_model or "").strip()
        self.voice = normalize_chatgpt_voice(voice_id)
        self.sys_prompt = sys_prompt
        self.allow_read_tools = bool(allow_read_tools)
        self.sync = transcript_sync
        self.resolved_model = self._candidate_models()[0]

        self._ws: Optional[aiohttp.ClientWebSocketResponse] = None
        self._send_lock = asyncio.Lock()
        self._pcm_buf = bytearray()
        self._last_flush_mono = time.monotonic()
        self._closed = False
        self._active_response = False

    def _candidate_models(self) -> list[str]:
        spec = get_tier_spec(self.tier_id)
        ordered: list[str] = []
        if self.custom_model:
            ordered.append(self.custom_model)
        env_primary = (
            config.HUB_OPENAI_REALTIME_MINI_MODEL
            if self.tier_id == "chatgpt_voice_mini"
            else config.HUB_OPENAI_REALTIME_MODEL
        )
        if env_primary and env_primary not in ordered:
            ordered.append(env_primary)
        for m in spec["openai_realtime_models"]:
            if m not in ordered:
                ordered.append(m)
        return ordered

    def _build_session_update_payload(self, voice_name: Optional[str] = None) -> dict[str, Any]:
        sess_obj: dict[str, Any] = {
            "modalities": ["text", "audio"],
            "voice": voice_name or self.voice,
            "input_audio_format": "pcm16",
            "output_audio_format": "pcm16",
            "input_audio_transcription": {"model": "gpt-4o-mini-transcribe"},
            "turn_detection": {
                "type": "semantic_vad",
                "eagerness": "low",
                "create_response": True,
                "interrupt_response": True,
            },
            "instructions": self.sys_prompt,
            "tools": _build_openai_realtime_tools_payload(self.allow_read_tools),
            "tool_choice": "auto",
        }
        return {"type": "session.update", "session": sess_obj}

    async def _send_json(self, payload: dict[str, Any]) -> None:
        ws = self._ws
        if ws is None or ws.closed:
            return
        async with self._send_lock:
            if ws.closed:
                return
            await ws.send_json(payload)

    async def connect(self, *, timeout_sec: float = 12.0) -> str:
        session = await LIVE_HTTP_POOL.get_session()
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "OpenAI-Beta": "realtime=v1",
            "User-Agent": "ZeroHub/1.0 (ChatGPTVoice)",
        }

        candidates = self._candidate_models()
        last_err: Optional[Exception] = None
        for idx, cand_model in enumerate(candidates):
            ws_url = _build_openai_realtime_ws_url(cand_model)
            proxy_url = await _resolve_proxy_for_url(ws_url)
            ws: Optional[aiohttp.ClientWebSocketResponse] = None
            try:
                ws = await asyncio.wait_for(
                    session.ws_connect(
                        ws_url,
                        headers=headers,
                        proxy=proxy_url or None,
                        heartbeat=20.0,
                        max_msg_size=8 * 1024 * 1024,
                    ),
                    timeout=timeout_sec,
                )
                voice_try = self.voice
                await ws.send_json(self._build_session_update_payload(voice_try))

                deadline = time.monotonic() + timeout_sec
                ready = False
                err_msg = ""
                voice_fallback_tried = False
                while time.monotonic() < deadline:
                    rem = max(0.2, deadline - time.monotonic())
                    msg = await asyncio.wait_for(ws.receive(), timeout=rem)
                    if msg.type == aiohttp.WSMsgType.TEXT:
                        try:
                            parsed = json.loads(msg.data)
                        except Exception:
                            continue
                        if not isinstance(parsed, dict):
                            continue
                        etype = str(parsed.get("type") or "")
                        if etype == "error":
                            err_obj = parsed.get("error") if isinstance(parsed.get("error"), dict) else {}
                            err_msg = str(err_obj.get("message") or "OpenAI Realtime error during setup")
                            if (
                                not voice_fallback_tried
                                and voice_try not in VOICE_FALLBACK_ORDER
                                and "voice" in err_msg.lower()
                            ):
                                voice_fallback_tried = True
                                voice_try = VOICE_FALLBACK_ORDER[0]
                                self.voice = voice_try
                                await ws.send_json(self._build_session_update_payload(voice_try))
                                continue
                            break
                        if etype in ("session.updated", "session.created"):
                            ready = True
                            break
                    elif msg.type in (
                        aiohttp.WSMsgType.CLOSE,
                        aiohttp.WSMsgType.CLOSING,
                        aiohttp.WSMsgType.CLOSED,
                        aiohttp.WSMsgType.ERROR,
                    ):
                        err_msg = f"OpenAI Realtime закрыл соединение (code={ws.close_code})"
                        break

                if ready:
                    self._ws = ws
                    self.resolved_model = cand_model
                    self.sync.resolved_model = cand_model
                    return cand_model

                await ws.close()
                ws = None
                last_err = RuntimeError(err_msg or f"Таймаут инициализации OpenAI Realtime ({cand_model})")
                if idx + 1 < len(candidates):
                    logger.info(
                        "[openai-realtime] %s failed (%s), falling back to %s",
                        cand_model,
                        last_err,
                        candidates[idx + 1],
                    )
                    continue
                raise last_err
            except Exception as exc:
                if ws is not None and not ws.closed:
                    try:
                        await ws.close()
                    except Exception:
                        pass
                last_err = exc
                if idx + 1 < len(candidates):
                    logger.info(
                        "[openai-realtime] %s connect failed (%s), trying fallback %s",
                        cand_model,
                        exc,
                        candidates[idx + 1],
                    )
                    continue
                raise
        raise last_err or RuntimeError("Не удалось подключиться к OpenAI Realtime API")

    async def send_pcm16k(self, pcm16k_bytes: bytes, *, force_flush: bool = False) -> None:
        if self._closed or not self._ws or self._ws.closed:
            return
        if pcm16k_bytes:
            self._pcm_buf.extend(pcm16k_bytes)
        now_m = time.monotonic()
        should_flush = force_flush or (
            len(self._pcm_buf) >= _PCM16K_COALESCE_TARGET_BYTES
        ) or (
            len(self._pcm_buf) >= 320 and (now_m - self._last_flush_mono) >= _PCM16K_COALESCE_FLUSH_SEC
        )
        if not should_flush or not self._pcm_buf:
            return
        even_n = len(self._pcm_buf) - (len(self._pcm_buf) % 2)
        if even_n < 2:
            return
        chunk16k = bytes(self._pcm_buf[:even_n])
        del self._pcm_buf[:even_n]
        self._last_flush_mono = now_m
        chunk24k = resample_pcm16le(chunk16k, NATIVE_INPUT_SAMPLE_RATE, NATIVE_OUTPUT_SAMPLE_RATE)
        if not chunk24k:
            return
        await self._send_json(
            {
                "type": "input_audio_buffer.append",
                "audio": base64.b64encode(chunk24k).decode("ascii"),
            }
        )

    async def flush_pending_pcm(self) -> None:
        if self._pcm_buf and (time.monotonic() - self._last_flush_mono) >= _PCM16K_COALESCE_FLUSH_SEC:
            await self.send_pcm16k(b"", force_flush=True)

    async def commit_turn(self) -> None:
        await self.send_pcm16k(b"", force_flush=True)
        await self._send_json({"type": "input_audio_buffer.commit"})
        await self._send_json({"type": "response.create"})

    async def interrupt_active_turn(self) -> None:
        await self.sync.on_interrupted(emit_client_event=True)
        await self._send_json({"type": "response.cancel"})

    async def run_upstream_loop(self) -> None:
        ws = self._ws
        if ws is None:
            return
        async for msg in ws:
            if self._closed:
                break
            if msg.type == aiohttp.WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except Exception:
                    continue
                if not isinstance(data, dict):
                    continue
                await self._handle_upstream_message(data)
            elif msg.type in (
                aiohttp.WSMsgType.CLOSE,
                aiohttp.WSMsgType.CLOSING,
                aiohttp.WSMsgType.CLOSED,
                aiohttp.WSMsgType.ERROR,
            ):
                break

    async def _handle_upstream_message(self, data: dict[str, Any]) -> None:
        etype = str(data.get("type") or "")

        if etype == "input_audio_buffer.speech_started":
            self._active_response = False
            await self.sync.on_interrupted(emit_client_event=True)

        elif etype == "conversation.item.input_audio_transcription.completed":
            tr = str(data.get("transcript") or "").strip()
            if tr:
                await self.sync.on_user_transcript(tr, completed=True)

        elif etype == "response.created":
            self._active_response = True

        elif etype in ("response.audio.delta", "response.output_audio.delta"):
            b64 = str(data.get("delta") or "")
            if b64:
                self._active_response = True
                try:
                    raw_pcm = base64.b64decode(b64)
                except Exception:
                    raw_pcm = b""
                if raw_pcm:
                    await self.sync.on_assistant_audio_pcm24k(raw_pcm)

        elif etype in ("response.audio_transcript.delta", "response.output_audio_transcript.delta"):
            delta = str(data.get("delta") or "")
            if delta:
                self._active_response = True
                await self.sync.on_assistant_transcript(delta)

        elif etype == "response.function_call_arguments.done":
            call_id = str(data.get("call_id") or "")
            fn_name = str(data.get("name") or "").strip()
            raw_args = str(data.get("arguments") or "{}")
            try:
                parsed_args = json.loads(raw_args) if raw_args.strip() else {}
                if not isinstance(parsed_args, dict):
                    parsed_args = {}
            except Exception:
                parsed_args = {}
            res = await self.sync.execute_tool(
                call_id=call_id,
                tool_name=fn_name,
                args=parsed_args,
            )
            await self._send_json(
                {
                    "type": "conversation.item.create",
                    "item": {
                        "type": "function_call_output",
                        "call_id": call_id,
                        "output": res["output"],
                    },
                }
            )
            await self._send_json({"type": "response.create"})

        elif etype == "response.done":
            resp_obj = data.get("response") if isinstance(data.get("response"), dict) else {}
            status_str = str(resp_obj.get("status") or "completed").strip().lower()
            self._active_response = False
            if status_str == "cancelled":
                await self.sync.on_interrupted(emit_client_event=True)
            else:
                output_items = resp_obj.get("output") if isinstance(resp_obj.get("output"), list) else []
                only_fn_calls = bool(output_items) and all(
                    isinstance(it, dict) and it.get("type") == "function_call"
                    for it in output_items
                )
                if not only_fn_calls:
                    await self.sync.on_turn_complete()

        elif etype == "error":
            err_obj = data.get("error") if isinstance(data.get("error"), dict) else {}
            err_msg = str(err_obj.get("message") or "Ошибка OpenAI Realtime")
            logger.warning("[openai-realtime] upstream error: %s", err_msg)
            await self.sync.send_client_json(
                {"type": "native_error", "provider": "openai", "error": err_msg}
            )

    async def close(self) -> None:
        self._closed = True
        ws = self._ws
        self._ws = None
        if ws is not None and not ws.closed:
            try:
                await ws.close()
            except Exception:
                pass


# ---------------------------------------------------------------------------
# 7. Transport 2: Out-of-the-Box OpenRouter Audio (`OpenRouterAudioSession`)
# ---------------------------------------------------------------------------


async def _read_sse_line_cancellable(
    content_stream: Any,
    cancel_event: asyncio.Event,
) -> Optional[bytes]:
    if cancel_event.is_set():
        return None
    read_task = asyncio.create_task(content_stream.readline())
    cancel_task = asyncio.create_task(cancel_event.wait())
    try:
        done, pending = await asyncio.wait(
            {read_task, cancel_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for p in pending:
            p.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if cancel_task in done or cancel_event.is_set():
            return None
        return read_task.result()
    except asyncio.CancelledError:
        for t in (read_task, cancel_task):
            if not t.done():
                t.cancel()
        raise


def _decode_streaming_base64(carry: str, piece: str) -> tuple[bytes, str]:
    """Decode potentially unaligned streaming Base64 chunks cleanly without corrupting PCM."""
    cleaned = re.sub(r"\s+", "", str(piece or ""))
    if not cleaned:
        return b"", carry
    buf = carry + cleaned
    if "=" in buf:
        # Padded boundary — decode everything up to and including final '='
        end_eq = buf.rfind("=") + 1
        head = buf[:end_eq]
        tail = buf[end_eq:]
        try:
            decoded = base64.b64decode(head)
        except Exception:
            decoded = b""
        return decoded, tail
    usable = (len(buf) // 4) * 4
    if usable == 0:
        return b"", buf
    try:
        decoded = base64.b64decode(buf[:usable])
    except Exception:
        decoded = b""
    return decoded, buf[usable:]


class OpenRouterAudioSession:
    """
    Out-of-the-box Speech-to-Speech ChatGPT Voice over OpenRouter (`openai/gpt-audio` /
    `openai/gpt-audio-mini`) using CPU `StreamingVoiceVad`, live WAV `input_audio`,
    streaming `24 kHz PCM16` output, background local ASR for user card text,
    live tools (weather/web/project), and instant Barge-In.
    """

    transport = "openrouter_audio"

    def __init__(
        self,
        *,
        or_bundle: dict[str, Any],
        tier_id: str,
        voice_id: str,
        sys_prompt: str,
        history_items: list[dict[str, str]],
        allow_read_tools: bool,
        transcript_sync: _NativeTranscriptSync,
        language: str = "ru",
    ) -> None:
        self.or_bundle = dict(or_bundle)
        self.api_key = str(or_bundle.get("api_key") or "").strip()
        self.tier_id = normalize_chatgpt_voice_tier(tier_id)
        self.voice = normalize_chatgpt_voice(voice_id)
        self.sys_prompt = sys_prompt
        self.allow_read_tools = bool(allow_read_tools)
        self.sync = transcript_sync
        self.language = (language or "ru").strip().lower() or "ru"
        self.resolved_model = self._candidate_models()[0]

        # Multi-turn in-memory dialogue history (sanitized text pairs)
        self._history: list[dict[str, Any]] = [
            {"role": str(m["role"]), "content": str(m["content"])}
            for m in (history_items or [])
            if m.get("role") in ("user", "assistant") and str(m.get("content") or "").strip()
        ]

        self._vad = voice.StreamingVoiceVad(sample_rate=NATIVE_INPUT_SAMPLE_RATE)
        self._pcm_tail = bytearray()
        self._active_chunks: list[np.ndarray] = []
        self._active_samples: int = 0
        self._has_speech: bool = False
        self._speech_samples: int = 0
        self._trailing_silent_samples: int = 0

        # Barge-in speech detector state while AI is generating/speaking
        self._barge_in_chunks: list[np.ndarray] = []
        self._barge_in_speech_samples: int = 0
        self._ai_speaking_until_mono: float = 0.0

        self._turn_task: Optional[asyncio.Task[Any]] = None
        self._turn_cancel_event: Optional[asyncio.Event] = None
        self._bg_asr_tasks: set[asyncio.Task[Any]] = set()
        self._closed_event = asyncio.Event()
        self._closed = False

    def _candidate_models(self) -> list[str]:
        spec = get_tier_spec(self.tier_id)
        ordered: list[str] = []
        env_primary = (
            config.HUB_OPENROUTER_AUDIO_MINI_MODEL
            if self.tier_id == "chatgpt_voice_mini"
            else config.HUB_OPENROUTER_AUDIO_MODEL
        )
        if env_primary:
            ordered.append(env_primary)
        for m in spec["openrouter_audio_models"]:
            if m not in ordered:
                ordered.append(m)
        return ordered

    def _is_responding_or_speaking(self) -> bool:
        if self._turn_task is not None and not self._turn_task.done():
            return True
        return time.monotonic() < self._ai_speaking_until_mono

    def _snapshot_active_pcm(self) -> np.ndarray:
        if not self._active_chunks:
            return np.zeros(0, dtype=np.float32)
        if len(self._active_chunks) == 1:
            return self._active_chunks[0]
        return np.concatenate(self._active_chunks)

    def _reset_utterance_buffer(self) -> None:
        self._vad.reset()
        self._active_chunks = []
        self._active_samples = 0
        self._has_speech = False
        self._speech_samples = 0
        self._trailing_silent_samples = 0

    async def _check_openrouter_budget(self) -> Optional[str]:
        """Check daily spend limit and explicit zero balance (NEVER text `max_price_per_m`!)."""
        user_id = self.sync.user_id
        bundle = await database.get_user_openrouter_secret_bundle(user_id)
        if bundle:
            self.or_bundle = dict(bundle)
            self.api_key = str(bundle.get("api_key") or self.api_key).strip()
        if not self.api_key or not self.or_bundle.get("is_enabled", True):
            return "Шлюз OpenRouter отключён или ключ не задан."

        daily_limit = max(0.0, float(self.or_bundle.get("daily_spend_limit_usd") or 0.0))
        if daily_limit > 0.0:
            today_spend = await openrouter_service._compute_effective_today_spend_usd(self.or_bundle)
            if today_spend >= daily_limit:
                return (
                    f"Достигнут суточный лимит OpenRouter "
                    f"(${today_spend:.4f} из ${daily_limit:g})."
                )

        cached = self.or_bundle.get("cached_status")
        if isinstance(cached, dict):
            rem = cached.get("credits_remaining")
            tot = cached.get("total_credits")
            if rem is not None and tot is not None:
                try:
                    if float(tot) > 0.0 and float(rem) <= 0.0:
                        return "На балансе OpenRouter закончились средства."
                except (TypeError, ValueError):
                    pass
        return None

    async def connect(self, *, timeout_sec: float = 12.0) -> str:
        budget_err = await self._check_openrouter_budget()
        if budget_err:
            raise RuntimeError(budget_err)
        self.resolved_model = self._candidate_models()[0]
        self.sync.resolved_model = self.resolved_model
        return self.resolved_model

    async def run_upstream_loop(self) -> None:
        """Keep session alive until closed."""
        await self._closed_event.wait()

    async def flush_pending_pcm(self) -> None:
        return

    async def interrupt_active_turn(self) -> None:
        self._ai_speaking_until_mono = 0.0
        if self._turn_cancel_event is not None:
            self._turn_cancel_event.set()
        t = self._turn_task
        self._turn_task = None
        if t is not None and not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self.sync.on_interrupted(emit_client_event=True)

    async def _trigger_barge_in(self, carried_chunks: list[np.ndarray]) -> None:
        self._ai_speaking_until_mono = 0.0
        if self._turn_cancel_event is not None:
            self._turn_cancel_event.set()
        t = self._turn_task
        self._turn_task = None
        if t is not None and not t.done():
            t.cancel()
            try:
                await t
            except (asyncio.CancelledError, Exception):
                pass
        await self.sync.on_interrupted(emit_client_event=True)
        # Preserve the spoken barge-in audio as the start of the next utterance!
        self._reset_utterance_buffer()
        if carried_chunks:
            self._active_chunks = list(carried_chunks)
            total_n = int(sum(c.shape[0] for c in carried_chunks))
            self._active_samples = total_n
            self._has_speech = True
            self._speech_samples = total_n
            self._trailing_silent_samples = 0

    async def send_pcm16k(self, pcm16k_bytes: bytes, *, force_flush: bool = False) -> None:
        if self._closed or not pcm16k_bytes:
            return
        self._pcm_tail.extend(pcm16k_bytes)
        even_n = len(self._pcm_tail) - (len(self._pcm_tail) % 2)
        if even_n < 2:
            return
        raw_even = bytes(self._pcm_tail[:even_n])
        del self._pcm_tail[:even_n]

        chunk_f32 = (
            np.frombuffer(raw_even, dtype="<i2").astype(np.float32) / 32768.0
        )
        if chunk_f32.size == 0:
            return

        step = 1600  # 100 ms frames at 16 kHz
        for offset in range(0, chunk_f32.shape[0], step):
            sub = chunk_f32[offset : offset + step]
            if sub.size == 0:
                continue
            is_sp, _prob = self._vad.is_speech_frame(sub)

            if self._is_responding_or_speaking():
                if is_sp:
                    self._barge_in_chunks.append(sub)
                    self._barge_in_speech_samples += int(sub.shape[0])
                    barge_ms = (self._barge_in_speech_samples / float(NATIVE_INPUT_SAMPLE_RATE)) * 1000.0
                    if barge_ms >= _OR_BARGE_IN_SPEECH_MS:
                        carried = list(self._barge_in_chunks)
                        self._barge_in_chunks.clear()
                        self._barge_in_speech_samples = 0
                        await self._trigger_barge_in(carried)
                else:
                    self._barge_in_chunks.clear()
                    self._barge_in_speech_samples = 0
                continue

            self._barge_in_chunks.clear()
            self._barge_in_speech_samples = 0
            self._active_chunks.append(sub)
            self._active_samples += int(sub.shape[0])

            if is_sp:
                self._has_speech = True
                self._speech_samples += int(sub.shape[0])
                self._trailing_silent_samples = 0
            elif self._has_speech:
                self._trailing_silent_samples += int(sub.shape[0])

            # Keep pre-roll before speech onset compact (<= 250 ms)
            if not self._has_speech and self._active_samples > _OR_PRE_ROLL_SAMPLES:
                tail_pre = self._snapshot_active_pcm()[-_OR_PRE_ROLL_SAMPLES:].copy()
                self._active_chunks = [tail_pre]
                self._active_samples = int(tail_pre.shape[0])

            if self._has_speech:
                speech_dur = self._speech_samples / float(NATIVE_INPUT_SAMPLE_RATE)
                active_dur = self._active_samples / float(NATIVE_INPUT_SAMPLE_RATE)
                sil_ms = (self._trailing_silent_samples / float(NATIVE_INPUT_SAMPLE_RATE)) * 1000.0
                pause_ready = speech_dur >= _OR_MIN_SPEECH_SEC and sil_ms >= _OR_END_SILENCE_MS
                overflow_ready = active_dur >= _OR_MAX_UTTERANCE_SEC
                if pause_ready or overflow_ready:
                    full_pcm = self._snapshot_active_pcm()
                    if pause_ready:
                        trim_tail = max(0, self._trailing_silent_samples - 2880)  # keep ~180 ms tail
                        cut = max(3200, full_pcm.shape[0] - trim_tail)
                        utt_pcm = full_pcm[:cut].copy()
                    else:
                        utt_pcm = full_pcm.copy()
                    self._reset_utterance_buffer()
                    self._launch_audio_turn(utt_pcm)

    async def commit_turn(self) -> None:
        if self._closed or self._is_responding_or_speaking():
            return
        full_pcm = self._snapshot_active_pcm()
        dur_sec = full_pcm.shape[0] / float(NATIVE_INPUT_SAMPLE_RATE) if full_pcm.size else 0.0
        self._reset_utterance_buffer()
        if dur_sec >= 0.16:
            self._launch_audio_turn(full_pcm.copy())

    def _launch_audio_turn(self, utt_pcm: np.ndarray) -> None:
        cancel_ev = asyncio.Event()
        self._turn_cancel_event = cancel_ev
        task = asyncio.create_task(self._run_audio_turn(utt_pcm, cancel_ev))
        self._turn_task = task

    async def _background_transcribe_user_wav(
        self,
        utt_pcm: np.ndarray,
        user_msg_id: int,
        history_entry: dict[str, Any],
    ) -> None:
        """Transcribe user's spoken WAV locally in background (0 ms delay on AI reply)."""
        try:
            res = await voice.transcribe_pcm_window(
                utt_pcm,
                language=self.language,
                engine="gigaam",
                model_name="accurate",
                is_live=False,
                allow_groq=False,
            )
            raw_txt = str((res or {}).get("text") or "").strip()
            if not raw_txt or self._closed:
                return
            formatted = voice._format_speech_text_sync(
                raw_txt,
                language=self.language,
                is_partial=False,
                native_punct=bool((res or {}).get("native_punct", True)),
            )
            final_u = (formatted or raw_txt).strip()
            if final_u:
                san_u, _ = openrouter_service.sanitize_outbound_openrouter_text(final_u)
                history_entry["content"] = san_u
                await self.sync.update_user_message_transcript(user_msg_id, final_u)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("[openrouter-audio] background user ASR skipped: %s", exc)

    def _estimate_cached_catalog_cost(
        self, model_id: str, prompt_tokens: int, completion_tokens: int
    ) -> float:
        """Compute fallback USD cost strictly from in-memory catalog cache (0 network calls)."""
        by_id = openrouter_service._MODELS_CACHE.get("by_id")
        if not isinstance(by_id, dict):
            return 0.0
        cat = by_id.get(model_id)
        if not isinstance(cat, dict):
            return 0.0
        in_r = float(cat.get("prompt_price_per_m") or 0.0) / 1_000_000.0
        out_r = float(cat.get("completion_price_per_m") or 0.0) / 1_000_000.0
        return max(0.0, prompt_tokens * in_r + completion_tokens * out_r)

    async def _run_audio_turn(self, utt_pcm: np.ndarray, cancel_ev: asyncio.Event) -> None:
        t_started = time.perf_counter()
        budget_err = await self._check_openrouter_budget()
        if budget_err:
            await self.sync.send_client_json(
                {"type": "native_error", "provider": "openrouter", "error": budget_err}
            )
            return

        await self.sync.send_client_json(
            {"type": "native_state", "state": "thinking", "turn_seq": self.sync.turn_seq}
        )

        # 1. Immediately create user placeholder card & launch zero-delay background ASR
        user_msg = await self.sync.start_pending_user_placeholder(_OR_USER_PLACEHOLDER)
        user_msg_id = int(user_msg["id"])
        hist_user_entry: dict[str, Any] = {"role": "user", "content": _OR_USER_PLACEHOLDER}
        bg_asr = asyncio.create_task(
            self._background_transcribe_user_wav(utt_pcm, user_msg_id, hist_user_entry)
        )
        self._bg_asr_tasks.add(bg_asr)
        bg_asr.add_done_callback(self._bg_asr_tasks.discard)

        # 2. Encode live 16 kHz mono WAV in RAM -> Base64 `input_audio`
        wav_bytes = voice.pcm_float32_to_wav_bytes(utt_pcm, sample_rate=NATIVE_INPUT_SAMPLE_RATE)
        wav_b64 = base64.b64encode(wav_bytes).decode("ascii")

        turn_messages: list[dict[str, Any]] = [{"role": "system", "content": self.sys_prompt}]
        turn_messages.extend(self._history[-10:])
        turn_messages.append(
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {
                            "data": wav_b64,
                            "format": "wav",
                        },
                    }
                ],
            }
        )

        endpoint_url = _get_openrouter_audio_url()
        proxy_url = await _resolve_proxy_for_url(endpoint_url)
        session = await LIVE_HTTP_POOL.get_session()
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "HTTP-Referer": f"http://127.0.0.1:{config.HUB_PORT}",
            "X-Title": "ZeroHub ChatGPT Voice",
            "User-Agent": "ZeroHub/1.0 (ChatGPTVoice)",
        }

        tools_schema = _build_chat_completions_tools_payload(self.allow_read_tools)
        candidate_models = self._candidate_models()
        active_model_idx = 0
        chosen_voice = self.voice

        total_prompt_tokens = 0
        total_completion_tokens = 0
        total_cost_usd = 0.0
        resolved_remote_model = candidate_models[0]
        provider_name_reported = "openai"
        generation_id = ""
        finish_reason = ""
        status_for_log = "ok"
        error_for_log = ""
        logged_asst_text = ""

        try:
            for _round in range(_MAX_TOOL_ROUNDS + 1):
                if self._closed or cancel_ev.is_set():
                    return

                round_text = ""
                pending_tool_calls: dict[int, dict[str, Any]] = {}
                stream_error = ""
                b64_carry = ""

                # Retry loop strictly for HTTP 400 voice fallback (`marin`/`cedar` -> `ash`/`alloy`)
                # or HTTP 404/400 model fallback (`openai/gpt-audio` -> `openai/gpt-4o-audio-preview`)
                voice_attempts = [chosen_voice] + [
                    fb for fb in VOICE_FALLBACK_ORDER if fb != chosen_voice
                ]
                attempt_succeeded = False
                v_idx = 0

                while not attempt_succeeded:
                    if self._closed or cancel_ev.is_set():
                        return
                    cur_model = candidate_models[active_model_idx]
                    cur_voice = voice_attempts[v_idx]

                    req_body: dict[str, Any] = {
                        "model": cur_model,
                        "messages": turn_messages,
                        "modalities": ["text", "audio"],
                        "audio": {"voice": cur_voice, "format": "pcm16"},
                        "stream": True,
                        "usage": {"include": True},
                    }
                    # CRITICAL: NEVER include text `provider.max_price` in audio calls!
                    if _round < _MAX_TOOL_ROUNDS and tools_schema:
                        req_body["tools"] = tools_schema
                        req_body["tool_choice"] = "auto"

                    async with session.post(
                        endpoint_url,
                        json=req_body,
                        headers=headers,
                        proxy=proxy_url or None,
                    ) as resp:
                        if resp.status >= 400:
                            err_raw = (await resp.text(errors="replace"))[:500].strip()
                            try:
                                err_json = json.loads(err_raw)
                                err_msg = openrouter_service._extract_openrouter_error_message(
                                    resp.status, err_json
                                )
                            except Exception:
                                err_msg = err_raw or f"HTTP {resp.status}"

                            # Transparent voice fallback on HTTP 400 (e.g. `marin`/`cedar` rejected)
                            if resp.status == 400 and v_idx + 1 < len(voice_attempts):
                                logger.info(
                                    "[openrouter-audio] voice '%s' rejected (HTTP 400: %s), retrying with '%s'",
                                    cur_voice,
                                    err_msg[:120],
                                    voice_attempts[v_idx + 1],
                                )
                                v_idx += 1
                                continue

                            # Transparent model fallback (`openai/gpt-audio` -> `openai/gpt-4o-audio-preview`)
                            if resp.status in (400, 404) and active_model_idx + 1 < len(candidate_models):
                                logger.info(
                                    "[openrouter-audio] model '%s' failed (HTTP %d), retrying '%s'",
                                    cur_model,
                                    resp.status,
                                    candidate_models[active_model_idx + 1],
                                )
                                active_model_idx += 1
                                v_idx = 0
                                continue

                            stream_error = f"OpenRouter Audio: {err_msg}"
                            break

                        # Request accepted! Persist working voice & model for session
                        attempt_succeeded = True
                        chosen_voice = cur_voice
                        self.voice = cur_voice
                        resolved_remote_model = cur_model
                        self.resolved_model = cur_model
                        self.sync.resolved_model = cur_model

                        while True:
                            raw_line = await _read_sse_line_cancellable(resp.content, cancel_ev)
                            if raw_line is None or not raw_line:
                                break
                            line = raw_line.decode("utf-8", errors="replace").strip()
                            if not line or line.startswith(":") or not line.startswith("data:"):
                                continue
                            data_part = line[5:].strip()
                            if data_part == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data_part)
                            except Exception:
                                continue
                            if not isinstance(chunk, dict):
                                continue

                            if chunk.get("id") and not generation_id:
                                generation_id = str(chunk["id"])
                            if chunk.get("model"):
                                resolved_remote_model = str(chunk["model"])
                                self.sync.resolved_model = resolved_remote_model
                            if chunk.get("provider"):
                                provider_name_reported = str(chunk["provider"])

                            u_obj = chunk.get("usage")
                            if isinstance(u_obj, dict):
                                total_prompt_tokens += int(u_obj.get("prompt_tokens") or 0)
                                total_completion_tokens += int(u_obj.get("completion_tokens") or 0)
                                raw_c = (
                                    u_obj.get("cost")
                                    if u_obj.get("cost") is not None
                                    else u_obj.get("total_cost")
                                )
                                if raw_c is not None:
                                    try:
                                        total_cost_usd += max(0.0, float(raw_c))
                                    except (TypeError, ValueError):
                                        pass

                            if isinstance(chunk.get("error"), dict):
                                stream_error = str(
                                    chunk["error"].get("message") or "Ошибка аудиопотока OpenRouter"
                                )
                                break

                            choices = chunk.get("choices")
                            if not isinstance(choices, list) or not choices:
                                continue
                            c0 = choices[0] if isinstance(choices[0], dict) else {}
                            if c0.get("finish_reason"):
                                finish_reason = str(c0["finish_reason"])
                            delta = c0.get("delta") if isinstance(c0.get("delta"), dict) else {}

                            # 1. Audio delta (`delta.audio.data` + `delta.audio.transcript`)
                            audio_d = delta.get("audio")
                            if isinstance(audio_d, dict):
                                a_b64 = audio_d.get("data")
                                if isinstance(a_b64, str) and a_b64:
                                    pcm_bytes, b64_carry = _decode_streaming_base64(b64_carry, a_b64)
                                    if pcm_bytes:
                                        dur_add = len(pcm_bytes) / float(NATIVE_OUTPUT_SAMPLE_RATE * 2)
                                        now_m = time.monotonic()
                                        base_m = max(now_m, self._ai_speaking_until_mono)
                                        self._ai_speaking_until_mono = base_m + dur_add
                                        await self.sync.on_assistant_audio_pcm24k(pcm_bytes)
                                a_tr = audio_d.get("transcript")
                                if isinstance(a_tr, str) and a_tr:
                                    round_text += a_tr
                                    await self.sync.on_assistant_transcript(a_tr)

                            # 2. Fallback text delta if upstream emits plain `delta.content`
                            text_piece = delta.get("content")
                            if isinstance(text_piece, str) and text_piece and not isinstance(audio_d, dict):
                                round_text += text_piece
                                await self.sync.on_assistant_transcript(text_piece)

                            # 3. Tool call deltas
                            tc_deltas = delta.get("tool_calls")
                            if isinstance(tc_deltas, list):
                                for tc_d in tc_deltas:
                                    if not isinstance(tc_d, dict):
                                        continue
                                    t_idx = int(tc_d.get("index", 0))
                                    slot = pending_tool_calls.setdefault(
                                        t_idx,
                                        {
                                            "id": str(tc_d.get("id") or f"call_{_round}_{t_idx}"),
                                            "type": "function",
                                            "function": {"name": "", "arguments": ""},
                                        },
                                    )
                                    if tc_d.get("id"):
                                        slot["id"] = str(tc_d["id"])
                                    fn_d = tc_d.get("function")
                                    if isinstance(fn_d, dict):
                                        if fn_d.get("name"):
                                            slot["function"]["name"] += str(fn_d["name"])
                                        if fn_d.get("arguments"):
                                            slot["function"]["arguments"] += str(fn_d["arguments"])

                # Flush any residual padded base64 bytes
                if b64_carry and not cancel_ev.is_set() and not stream_error:
                    pad = "=" * ((4 - len(b64_carry) % 4) % 4)
                    try:
                        tail_pcm = base64.b64decode(b64_carry + pad)
                    except Exception:
                        tail_pcm = b""
                    if tail_pcm:
                        await self.sync.on_assistant_audio_pcm24k(tail_pcm)

                if self._closed or cancel_ev.is_set():
                    status_for_log = "cancelled"
                    return

                if stream_error:
                    status_for_log = "error"
                    error_for_log = stream_error
                    await self.sync.send_client_json(
                        {
                            "type": "native_error",
                            "provider": "openrouter",
                            "error": _redact_key_from_error(stream_error, self.api_key),
                        }
                    )
                    await self.sync.on_interrupted(emit_client_event=False)
                    return

                if pending_tool_calls and _round < _MAX_TOOL_ROUNDS:
                    ordered_calls = [pending_tool_calls[k] for k in sorted(pending_tool_calls.keys())]
                    turn_messages.append(
                        {
                            "role": "assistant",
                            "content": round_text or None,
                            "tool_calls": ordered_calls,
                        }
                    )
                    for tc in ordered_calls:
                        t_name = str((tc.get("function") or {}).get("name") or "").strip()
                        t_args_raw = str((tc.get("function") or {}).get("arguments") or "{}")
                        try:
                            t_args = json.loads(t_args_raw) if t_args_raw.strip() else {}
                            if not isinstance(t_args, dict):
                                t_args = {}
                        except Exception:
                            t_args = {}
                        res = await self.sync.execute_tool(
                            call_id=str(tc.get("id") or ""),
                            tool_name=t_name,
                            args=t_args,
                        )
                        turn_messages.append(
                            {
                                "role": "tool",
                                "tool_call_id": str(tc.get("id") or ""),
                                "content": res["output"],
                            }
                        )
                    continue

                break

            final_asst_text = await self.sync.on_turn_complete()
            logged_asst_text = final_asst_text
            self._history.append(hist_user_entry)
            if final_asst_text:
                san_a, _ = openrouter_service.sanitize_outbound_openrouter_text(final_asst_text)
                self._history.append({"role": "assistant", "content": san_a})
            if len(self._history) > 20:
                self._history = self._history[-20:]
        except asyncio.CancelledError:
            status_for_log = "cancelled"
            logged_asst_text = str(self.sync._assistant_text or "")
            raise
        except Exception as exc:
            status_for_log = "error"
            error_for_log = _redact_key_from_error(str(exc), self.api_key)
            logged_asst_text = str(self.sync._assistant_text or "")
            logger.warning("[openrouter-audio] turn error: %s", error_for_log)
            await self.sync.send_client_json(
                {
                    "type": "native_error",
                    "provider": "openrouter",
                    "error": error_for_log,
                }
            )
            await self.sync.on_interrupted(emit_client_event=False)
        finally:
            latency_ms = int((time.perf_counter() - t_started) * 1000)
            if total_cost_usd <= 0.0 and (total_prompt_tokens > 0 or total_completion_tokens > 0):
                total_cost_usd = self._estimate_cached_catalog_cost(
                    resolved_remote_model, total_prompt_tokens, total_completion_tokens
                )
            try:
                san_p, _ = openrouter_service.sanitize_outbound_openrouter_text(
                    str(hist_user_entry.get("content") or _OR_USER_PLACEHOLDER)
                )
                san_r, _ = openrouter_service.sanitize_outbound_openrouter_text(
                    logged_asst_text or str(self.sync._assistant_text or "")
                )
                log_row = await database.add_openrouter_log(
                    self.sync.user_id,
                    chat_id=self.sync.chat_id,
                    chat_title=str(self.sync.chat.get("title") or ""),
                    project_name=self.sync.project_name,
                    requested_model=candidate_models[active_model_idx],
                    resolved_model=resolved_remote_model,
                    provider_name=provider_name_reported,
                    generation_id=generation_id,
                    prompt_tokens=total_prompt_tokens,
                    completion_tokens=total_completion_tokens,
                    cost_usd=total_cost_usd,
                    latency_ms=latency_ms,
                    status=status_for_log,
                    finish_reason=finish_reason or ("stop" if status_for_log == "ok" else status_for_log),
                    prompt_preview=san_p[:240],
                    response_preview=san_r[:240],
                    error_text=error_for_log[:300],
                    purpose="live_voice",
                    items_count=1,
                )
                if total_cost_usd > 0.0:
                    await database.deduct_user_openrouter_cached_spend(
                        self.sync.user_id, total_cost_usd
                    )
                await openrouter_service.notify_openrouter_user(self.sync.user_id, log_entry=log_row)
            except Exception as log_exc:
                logger.debug("[openrouter-audio] usage log skipped: %s", log_exc)

    async def close(self) -> None:
        self._closed = True
        self._closed_event.set()
        self._ai_speaking_until_mono = 0.0
        if self._turn_cancel_event is not None:
            self._turn_cancel_event.set()
        if self._turn_task is not None and not self._turn_task.done():
            self._turn_task.cancel()
            try:
                await self._turn_task
            except (asyncio.CancelledError, Exception):
                pass
        for t in list(self._bg_asr_tasks):
            if not t.done():
                t.cancel()
        if self._bg_asr_tasks:
            await asyncio.gather(*list(self._bg_asr_tasks), return_exceptions=True)
            self._bg_asr_tasks.clear()


# ---------------------------------------------------------------------------
# 8. OpenAI Direct Connectivity Test (`POST /api/voice/native-config/test`)
# ---------------------------------------------------------------------------


async def test_native_provider_connection(
    user: dict[str, Any],
    *,
    provider: str = "openai",
    api_key_override: Optional[str] = None,
    model_override: Optional[str] = None,
    timeout_sec: float = 8.0,
) -> dict[str, Any]:
    """Quick 8 s connectivity & key validation for direct OpenAI Realtime API."""
    clean_prov = str(provider or "openai").strip().lower()
    if clean_prov != "openai":
        return {
            "ok": False,
            "provider": clean_prov or "openai",
            "latency_ms": 0,
            "detail": "Поддерживается только прямой ключ OpenAI API.",
        }

    bundle = await database.get_user_live_audio_secret_bundle(user)
    raw_override = str(api_key_override or "").strip()
    api_key = raw_override or str((bundle or {}).get("openai_api_key") or "").strip()
    target_model = (
        str(model_override or "").strip()
        or str((bundle or {}).get("effective_openai_model") or "")
        or str(config.HUB_OPENAI_REALTIME_MODEL or "gpt-realtime")
    )

    if not api_key:
        return {
            "ok": False,
            "provider": "openai",
            "latency_ms": 0,
            "detail": "API-ключ OpenAI не задан",
        }

    t0 = time.perf_counter()
    try:
        session = await LIVE_HTTP_POOL.get_session()
        custom_ws = (os.getenv("HUB_OPENAI_REALTIME_WS_URL", "") or "").strip()
        if custom_ws:
            ws_url = _build_openai_realtime_ws_url(target_model)
            proxy_url = await _resolve_proxy_for_url(ws_url)
            headers = {
                "Authorization": f"Bearer {api_key}",
                "OpenAI-Beta": "realtime=v1",
            }
            async with session.ws_connect(
                ws_url,
                headers=headers,
                proxy=proxy_url or None,
                timeout=aiohttp.ClientWSTimeout(ws_close=3.0, ws_receive=timeout_sec),
            ) as ws:
                await ws.send_json(
                    {"type": "session.update", "session": {"modalities": ["text", "audio"]}}
                )
                msg = await asyncio.wait_for(ws.receive(), timeout=timeout_sec)
                lat = round((time.perf_counter() - t0) * 1000)
                if msg.type == aiohttp.WSMsgType.TEXT:
                    parsed = json.loads(msg.data)
                    if isinstance(parsed, dict) and parsed.get("type") in (
                        "session.created",
                        "session.updated",
                    ):
                        return {
                            "ok": True,
                            "provider": "openai",
                            "latency_ms": lat,
                            "detail": f"OpenAI Realtime готов ({target_model})",
                        }
                return {
                    "ok": False,
                    "provider": "openai",
                    "latency_ms": lat,
                    "detail": "OpenAI Realtime не подтвердил handshake",
                }

        rest_base = _get_openai_rest_base()
        check_url = f"{rest_base}/models/{urllib.parse.quote(target_model, safe='')}"
        proxy_url = await _resolve_proxy_for_url(check_url)
        headers = {"Authorization": f"Bearer {api_key}"}
        req_timeout = aiohttp.ClientTimeout(total=timeout_sec)
        async with session.get(
            check_url, headers=headers, proxy=proxy_url or None, timeout=req_timeout
        ) as resp:
            lat = round((time.perf_counter() - t0) * 1000)
            if resp.status == 200:
                return {
                    "ok": True,
                    "provider": "openai",
                    "latency_ms": lat,
                    "detail": f"Ключ подтверждён · {target_model}",
                }
            if resp.status == 404:
                async with session.get(
                    f"{rest_base}/models",
                    headers=headers,
                    proxy=proxy_url or None,
                    timeout=req_timeout,
                ) as r2:
                    lat2 = round((time.perf_counter() - t0) * 1000)
                    if r2.status == 200:
                        return {
                            "ok": True,
                            "provider": "openai",
                            "latency_ms": lat2,
                            "detail": "Ключ OpenAI подтверждён",
                        }
                    return {
                        "ok": False,
                        "provider": "openai",
                        "latency_ms": lat2,
                        "detail": f"Ошибка ключа OpenAI (HTTP {r2.status})",
                    }
            if resp.status in (401, 403):
                return {
                    "ok": False,
                    "provider": "openai",
                    "latency_ms": lat,
                    "detail": f"Ключ OpenAI отклонён (HTTP {resp.status})",
                }
            return {
                "ok": False,
                "provider": "openai",
                "latency_ms": lat,
                "detail": f"OpenAI API вернул HTTP {resp.status}",
            }
    except asyncio.TimeoutError:
        return {
            "ok": False,
            "provider": "openai",
            "latency_ms": round((time.perf_counter() - t0) * 1000),
            "detail": f"Таймаут проверки ({int(timeout_sec)} с) — проверьте прокси/сеть",
        }
    except Exception as exc:
        return {
            "ok": False,
            "provider": "openai",
            "latency_ms": round((time.perf_counter() - t0) * 1000),
            "detail": _redact_key_from_error(f"Ошибка подключения: {exc}", api_key),
        }


# ---------------------------------------------------------------------------
# 9. Main `/ws/voice` Unified Runner (`run_native_voice_websocket`)
# ---------------------------------------------------------------------------


async def run_native_voice_websocket(
    *,
    websocket: WebSocket,
    ws_user: dict[str, Any],
    chat_id: str,
    tier_id: str = "chatgpt_voice",
    voice_override: str = "",
    model_override: str = "",
    sample_rate_in: int = 16000,
    language: str = "ru",
    ws_manager: Any = None,
) -> None:
    """
    Run a unified ChatGPT Voice session on an already-accepted `/ws/voice` WebSocket.
    Automatically picks:
      - Priority 1: Direct `OpenAIRealtimeSession` if an OpenAI key is configured;
      - Priority 2: Out-of-the-box `OpenRouterAudioSession` if OpenRouter is connected.
    """
    ws_closed = False
    ws_send_lock = asyncio.Lock()

    async def safe_send_json(payload: dict[str, Any]) -> None:
        nonlocal ws_closed
        if ws_closed:
            return
        async with ws_send_lock:
            if ws_closed:
                return
            try:
                await websocket.send_json(payload)
            except Exception:
                ws_closed = True

    async def safe_send_bytes(data: bytes) -> None:
        nonlocal ws_closed
        if ws_closed or not data:
            return
        async with ws_send_lock:
            if ws_closed:
                return
            try:
                await websocket.send_bytes(data)
            except Exception:
                ws_closed = True

    clean_tier = normalize_chatgpt_voice_tier(tier_id)
    user_id = str(ws_user.get("id") or "admin").strip() or "admin"

    native_bundle = await database.get_user_live_audio_secret_bundle(ws_user)
    or_bundle = await database.get_user_openrouter_secret_bundle(user_id)

    native_enabled = bool((native_bundle or {}).get("is_enabled", True))
    openai_api_key = str((native_bundle or {}).get("openai_api_key") or "").strip() if native_enabled else ""
    or_active = bool(
        or_bundle
        and or_bundle.get("has_key")
        and or_bundle.get("is_enabled", True)
        and str(or_bundle.get("api_key") or "").strip()
    )

    active_voice = normalize_chatgpt_voice(
        voice_override or str((native_bundle or {}).get("openai_voice") or DEFAULT_CHATGPT_VOICE)
    )

    if openai_api_key:
        chosen_transport = "openai_realtime"
        secret_to_redact = openai_api_key
    elif or_active and or_bundle is not None:
        chosen_transport = "openrouter_audio"
        secret_to_redact = str(or_bundle.get("api_key") or "").strip()
    else:
        await safe_send_json(
            {
                "type": "native_error",
                "code": "no_voice_provider",
                "provider": "openai",
                "error": (
                    "Голосовая система ChatGPT не настроена: подключите OpenRouter "
                    "или укажите прямой ключ OpenAI API в настройках ИИ."
                ),
            }
        )
        return

    try:
        ctx = await _resolve_chat_context_for_native_call(ws_user, chat_id)
    except Exception as exc:
        await safe_send_json(
            {"type": "native_error", "provider": chosen_transport, "error": str(exc)}
        )
        return

    allow_read_tools = bool(
        ctx["kind"] == "project"
        and ctx["resolved_project_dir"] is not None
        and ctx["resolved_project_dir"].is_dir()
    )

    sync = _NativeTranscriptSync(
        user=ws_user,
        chat=ctx["chat"],
        shared_members=ctx["shared_members"],
        resolved_project_dir=ctx["resolved_project_dir"],
        project_scope_key=ctx["project_scope_key"],
        transport=chosen_transport,
        tier_id=clean_tier,
        resolved_model="",
        ws_manager=ws_manager,
        send_client_json=safe_send_json,
        send_client_bytes=safe_send_bytes,
    )

    bridge: OpenAIRealtimeSession | OpenRouterAudioSession
    if chosen_transport == "openai_realtime":
        custom_oai_model = (
            str(model_override or "").strip()
            or str((native_bundle or {}).get("openai_model") or "").strip()
        )
        bridge = OpenAIRealtimeSession(
            api_key=openai_api_key,
            tier_id=clean_tier,
            voice_id=active_voice,
            sys_prompt=ctx["sys_prompt"],
            allow_read_tools=allow_read_tools,
            transcript_sync=sync,
            custom_model=custom_oai_model,
        )
    else:
        assert or_bundle is not None
        bridge = OpenRouterAudioSession(
            or_bundle=or_bundle,
            tier_id=clean_tier,
            voice_id=active_voice,
            sys_prompt=ctx["sys_prompt"],
            history_items=ctx["history_items"],
            allow_read_tools=allow_read_tools,
            transcript_sync=sync,
            language=language,
        )

    try:
        resolved_model = await bridge.connect()
    except Exception as exc:
        safe_err = _redact_key_from_error(str(exc), secret_to_redact)
        logger.warning("[chatgpt-voice:%s] connect failed: %s", chosen_transport, safe_err)
        await safe_send_json(
            {"type": "native_error", "provider": chosen_transport, "error": safe_err}
        )
        await bridge.close()
        return

    await safe_send_json(
        {
            "type": "ready",
            "engine": chosen_transport,
            "model": resolved_model,
            "tier": clean_tier,
            "live_call": True,
            "live_mode": "native_audio",
        }
    )
    await safe_send_json(
        {
            "type": "live_call_ready",
            "live_mode": "native_audio",
            "transport": chosen_transport,
            "provider": "openai" if chosen_transport == "openai_realtime" else "openrouter",
            "tier": clean_tier,
            "model": resolved_model,
            "voice": bridge.voice,
            "sample_rate_out": NATIVE_OUTPUT_SAMPLE_RATE,
            "turn_seq": sync.turn_seq,
        }
    )

    sr_in = int(sample_rate_in) if 8000 <= int(sample_rate_in or 16000) <= 96000 else 16000
    stop_event = asyncio.Event()

    async def _flush_loop() -> None:
        while not stop_event.is_set() and not ws_closed:
            await asyncio.sleep(_PCM16K_COALESCE_FLUSH_SEC)
            if stop_event.is_set() or ws_closed:
                break
            try:
                await bridge.flush_pending_pcm()
            except Exception:
                break

    async def _upstream_runner() -> None:
        try:
            await bridge.run_upstream_loop()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            safe_err = _redact_key_from_error(str(exc), secret_to_redact)
            logger.debug("[chatgpt-voice:%s] upstream loop ended: %s", chosen_transport, safe_err)
            if not stop_event.is_set() and not ws_closed:
                await safe_send_json(
                    {"type": "native_error", "provider": chosen_transport, "error": safe_err}
                )
        finally:
            stop_event.set()

    upstream_task = asyncio.create_task(_upstream_runner())
    flush_task = asyncio.create_task(_flush_loop())

    try:
        while not stop_event.is_set() and not ws_closed:
            recv_task = asyncio.create_task(websocket.receive())
            stop_task = asyncio.create_task(stop_event.wait())
            try:
                done, pending = await asyncio.wait(
                    {recv_task, stop_task},
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for p in pending:
                    p.cancel()
                if pending:
                    await asyncio.gather(*pending, return_exceptions=True)
            except asyncio.CancelledError:
                for t in (recv_task, stop_task):
                    if not t.done():
                        t.cancel()
                raise

            if stop_task in done and recv_task not in done:
                break
            msg = recv_task.result()
            mtype = msg.get("type")
            if mtype == "websocket.disconnect":
                ws_closed = True
                break

            raw_text = msg.get("text")
            if raw_text is not None:
                try:
                    data = json.loads(raw_text)
                except Exception:
                    continue
                ev = str(data.get("action") or data.get("type") or "").strip().lower()
                if ev in ("native_commit_turn", "flush_utterance"):
                    await bridge.commit_turn()
                elif ev == "interrupt":
                    await bridge.interrupt_active_turn()
                elif ev == "reset_buffer":
                    if isinstance(bridge, OpenRouterAudioSession):
                        bridge._reset_utterance_buffer()
                elif ev in ("cancel", "finish", "stop"):
                    break
                continue

            raw_bytes = msg.get("bytes")
            if raw_bytes:
                pcm16k = (
                    resample_pcm16le(raw_bytes, sr_in, NATIVE_INPUT_SAMPLE_RATE)
                    if sr_in != NATIVE_INPUT_SAMPLE_RATE
                    else raw_bytes
                )
                if pcm16k:
                    await bridge.send_pcm16k(pcm16k)
    except WebSocketDisconnect:
        ws_closed = True
    except Exception as exc:
        ws_closed = True
        logger.debug("[chatgpt-voice:%s] client loop closed: %s", chosen_transport, exc)
    finally:
        stop_event.set()
        flush_task.cancel()
        upstream_task.cancel()
        await asyncio.gather(flush_task, upstream_task, return_exceptions=True)
        await bridge.close()
        await sync.finalize_on_disconnect()
