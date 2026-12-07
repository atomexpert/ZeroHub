"""
Context Agents Service, Documentation Indexer & Loopback MCP Gateway (`hub_agents`) — v186.

Provides:
- 6 built-in domain presets (`telegram_bot_api`, `aiogram_v3`, `bitget_api_v2`,
  `bybit_api_v5`, `binance_api`, `context7_mcp`) with rich offline reference manuals
  and live doc URLs;
- SSRF-safe, Xray-routed documentation fetcher & smart chunker (HTML with Markdown tables,
  Markdown / `llms.txt` respecting fenced code blocks, and OpenAPI / JSON API schemas);
- Loopback Streamable HTTP MCP gateway (`/mcp/agents/{mcp_token}`) strictly isolated to
  the active context agents of the current turn (`agent_docs_search`, `agent_docs_read`,
  `agent_docs_list_sections`, `agent_mcp_call`);
- External HTTP Streamable-HTTP MCP client (via global proxy/Xray) and admin-only `stdio`
  MCP runner;
- Idempotent CLI config / lazy tool schema / skill synchronization for `agy`.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import html as html_lib
import json
import logging
import os
import re
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Optional
from urllib.parse import urljoin, urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from . import config, database, proxy_router
from .agy_engine import ACTIVE_RUNS, ActiveRun
from .sandbox_service import is_loopback_mcp_request

logger = logging.getLogger("agy_hub.agents")

# ---------------------------------------------------------------------------
# 1. Constants & Limits
# ---------------------------------------------------------------------------

MCP_AGENTS_SERVER_NAME = "hub_agents"
USER_SCOPED_AGENTS_CHAT_ID = "_user"
MCP_PROTOCOL_VERSION = "2025-03-26"
_SUPPORTED_MCP_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}

MAX_DOC_URL_BYTES = 8 * 1024 * 1024  # 8 MB per URL
MAX_CHUNKS_PER_AGENT = 2500
CHUNK_TARGET_MIN_CHARS = 1500
CHUNK_TARGET_MAX_CHARS = 3500
HTTP_FETCH_TIMEOUT_SEC = 25
MAX_HTTP_REDIRECTS = 5
EXTERNAL_MCP_TIMEOUT_SEC = 25
MAX_EXTERNAL_MCP_RESPONSE_BYTES = 2 * 1024 * 1024

_HUB_AGENTS_INSTRUCTIONS_MD = (
    "# Шлюз контекстных агентов и документации (`hub_agents`)\n\n"
    "Этот MCP-сервер доступен только когда в текущем диалоге подключён хотя бы один контекстный агент.\n"
    "- `agent_docs_search(query, agent_id=\"\", limit=6)` — полнотекстовый поиск FTS5 по базе знаний активных агентов.\n"
    "- `agent_docs_read(chunk_id=0, section_key=\"\", agent_id=\"\")` — чтение полного раздела документации и таблиц параметров.\n"
    "- `agent_docs_list_sections(agent_id=\"\", filter_query=\"\", limit=80)` — оглавление разделов и методов.\n"
    "- `agent_mcp_call(agent_id, action=\"list_tools\"|\"call_tool\", tool_name=\"\", arguments={})` — "
    "вызов внешнего MCP-сервера (например, Context7 Live Docs), если он привязан к активному агенту.\n"
)

_CONTEXT_AGENTS_SKILL_MD = (
    "---\n"
    "name: context-agents\n"
    "description: Работа с подключёнными контекстными агентами API и документации (hub_agents): "
    "поиск актуальных эндпоинтов, параметров, схем и вызов внешних MCP-серверов (Context7 и др.).\n"
    "---\n\n"
    "# Контекстные агенты (`hub_agents`)\n\n"
    "Когда в промпте хода присутствует блок `<ACTIVE_CONTEXT_AGENTS>`, перед написанием кода или "
    "вызовом стороннего API:\n"
    "1. Проверь точные сигнатуры методов, URL-пути, заголовки подписи и параметры через "
    "`hub_agents` → `agent_docs_search` и `agent_docs_read`.\n"
    "2. Не выдумывай поля ответов и не используй устаревшие версии API, запрещённые правилами агента.\n"
    "3. Если у активного агента указан `has_external_mcp=true` (например, Context7), используй "
    "`agent_mcp_call(agent_id, action=\"list_tools\")` и `action=\"call_tool\"` для получения свежей документации.\n"
)


# ---------------------------------------------------------------------------
# 2. Six Built-in Domain Presets (`BUILTIN_AGENT_PRESETS`)
# ---------------------------------------------------------------------------

_PRESET_TELEGRAM_BOT_API_MD = """# Telegram Bot API — Актуальный справочник

## Base URL и авторизация
- Формат вызова: `https://api.telegram.org/bot<token>/<METHOD_NAME>` (GET или POST с `application/json` или `multipart/form-data`).
- Файлы: `https://api.telegram.org/file/bot<token>/<file_path>`.
- Успешный ответ: `{"ok": true, "result": ...}`; ошибка: `{"ok": false, "error_code": 400, "description": "...", "parameters": {"retry_after": 5}}`.

## Ключевые актуальные типы (Bot API 7.x / 8.x)
| Тип / Поле | Назначение | Важные детали |
| --- | --- | --- |
| `LinkPreviewOptions` | Замена устаревшего `disable_web_page_preview` | `is_disabled`, `url`, `prefer_small_media`, `prefer_large_media`, `show_above_text` |
| `ReplyParameters` | Замена устаревшего `reply_to_message_id` | `message_id`, `chat_id`, `allow_sending_without_reply`, `quote`, `quote_parse_mode`, `quote_entities` |
| `ReactionType` | Реакции через `setMessageReaction` | `{"type": "emoji", "emoji": "👍"}` или `{"type": "custom_emoji", "custom_emoji_id": "..."}` или `{"type": "paid"}` |
| `PaidMedia` / `sendPaidMedia` | Платный медиаконтент за Telegram Stars | `star_count` (`1..10000`), `media` (`InputPaidMediaPhoto`/`InputPaidMediaVideo`), `payload` |
| `WebAppInfo` | Запуск Telegram Mini Apps | Передаётся в `InlineKeyboardButton.web_app` или `MenuButtonWebApp` |

## Telegram Stars (`XTR`) и платежи
- Для цифровых товаров и услуг используется валюта `currency="XTR"` и пустой `provider_token=""`.
- В `sendInvoice` / `createInvoiceLink`: `prices=[{"label": "...", "amount": <int stars>}]` (для `XTR` сумма указывается напрямую в звёздах, без умножения на 100).
- Подтверждение: обработай `pre_checkout_query` вызовом `answerPreCheckoutQuery(pre_checkout_query_id=..., ok=True)` в течение 10 секунд.
- Возврат звёзд: `refundStarPayment(user_id=..., telegram_payment_charge_id=...)`.
- Транзакции: `getStarTransactions(offset=..., limit=...)`.

## Webhooks и безопасность
- Метод `setWebhook`:

| Параметр | Тип | Описание |
| --- | --- | --- |
| `url` | String | HTTPS URL (поддерживаемые порты: `443`, `80`, `88`, `8443`) |
| `secret_token` | String | 1–256 символов `[A-Za-z0-9_-]`, приходит в заголовке `X-Telegram-Bot-Api-Secret-Token` |
| `max_connections` | Integer | 1–100 (по умолчанию 40) |
| `allowed_updates` | Array of String | Явный список нужных типов апдейтов (например `["message", "callback_query", "pre_checkout_query"]`) |
| `drop_pending_updates` | Boolean | Сбросить накопившуюся очередь апдейтов |

- Всегда проверяй заголовок `X-Telegram-Bot-Api-Secret-Token` через `hmac.compare_digest`.
- Для Mini Apps валидируй `initData`: `secret_key = HMAC-SHA256(key=b"WebAppData", msg=bot_token)`, затем сравни `HMAC-SHA256(secret_key, data_check_string).hexdigest()` с `hash`.

## Лимиты и форматирование
- Лимиты отправки: ~30 сообщений/сек глобально, 1 сообщение/сек в один чат, ~20 сообщений/мин в одну группу; обрабатывай `429 Too Many Requests` с `parameters.retry_after`.
- Предпочитай `parse_mode="HTML"` (экранируй `<`, `>`, `&` через `html.escape`) или строго экранируй все 18 спецсимволов в `MarkdownV2`.
"""

_PRESET_AIOGRAM_V3_MD = """# Aiogram 3.x — Эталонный справочник

## Запрет устаревших конструкций Aiogram 2.x
НИКОГДА не используй код из aiogram 2.x:
- ЗАПРЕЩЕНО: `from aiogram import executor`, `executor.start_polling(dp)`
- ЗАПРЕЩЕНО: `@dp.message_handler(...)`, `@dp.callback_query_handler(...)`
- ЗАПРЕЩЕНО: `Bot(token=..., parse_mode="HTML")` (в 3.7+ используется `DefaultBotProperties`)
- ЗАПРЕЩЕНО: `types.ParseMode.HTML`, `Dispatcher(bot)`, `storage=MemoryStorage()` в конструкторе `Bot`

## Инициализация Bot, Dispatcher и Router (3.7+)
```python
from aiogram import Bot, Dispatcher, Router, F
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.filters import CommandStart, Command, StateFilter
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.memory import MemoryStorage
from aiogram.types import Message, CallbackQuery

bot = Bot(token=TOKEN, default=DefaultBotProperties(parse_mode=ParseMode.HTML))
dp = Dispatcher(storage=MemoryStorage())
router = Router(name="main")
dp.include_router(router)
# Запуск polling:
# await dp.start_polling(bot, allowed_updates=dp.resolve_used_update_types())
```

## Фильтры, Magic Filter `F` и CallbackData
| Задача | Паттерн Aiogram 3.x |
| --- | --- |
| Команда `/start` с deep-link | `@router.message(CommandStart(deep_link=True))` + `command: CommandObject` |
| Команда `/help` | `@router.message(Command("help"))` |
| Текстовое совпадение | `@router.message(F.text == "Меню")` или `F.text.startswith("/")` |
| Фото / документ | `@router.message(F.photo)` / `@router.message(F.document)` |
| Типизированный callback | `class OrderCb(CallbackData, prefix="ord"): action: str; item_id: int` |
| Хэндлер callback | `@router.callback_query(OrderCb.filter(F.action == "buy"))` + `callback_data: OrderCb` |

- Всегда отвечай на `CallbackQuery` через `await callback.answer()`, чтобы убрать индикатор загрузки в клиенте Telegram.
- Для клавиатур используй `InlineKeyboardBuilder` и `ReplyKeyboardBuilder` из `aiogram.utils.keyboard`.

## FSM (Конечный автомат состояний)
```python
class OrderForm(StatesGroup):
    waiting_symbol = State()
    waiting_amount = State()

@router.message(OrderForm.waiting_symbol)
async def on_symbol(message: Message, state: FSMContext) -> None:
    await state.update_data(symbol=(message.text or "").strip().upper())
    await state.set_state(OrderForm.waiting_amount)
    await message.answer("Введите объём:")
```

## Middlewares (Outer vs Inner)
- Наследуйся от `aiogram.BaseMiddleware` и реализуй `async def __call__(self, handler, event, data)`.
- `router.message.outer_middleware(MyMiddleware())` — выполняется ДО фильтров (удобно для DI сессии БД, throttling, проверки бана).
- `router.message.middleware(MyMiddleware())` — выполняется ПОСЛЕ прохождения фильтров (удобно для контекста пользователя/прав).

## Webhook на aiohttp и FastAPI
- **aiohttp**: `SimpleRequestHandler(dispatcher=dp, bot=bot, secret_token=WEBHOOK_SECRET).register(app, path=WEBHOOK_PATH)` + `setup_application(app, dp, bot=bot)`.
- **FastAPI**: проверь заголовок `X-Telegram-Bot-Api-Secret-Token` через `hmac.compare_digest`, затем `update = Update.model_validate(payload, context={"bot": bot})` и `await dp.feed_update(bot=bot, update=update)`.
"""

_PRESET_BITGET_API_V2_MD = """# Bitget API v2 — Справочник (Spot & Mix Futures & WebSocket v2)

## Жёсткий запрет устаревшего v1
- ЗАПРЕЩЕНО использовать `/api/spot/v1/*`, `/api/mix/v1/*`, `umcbl`, `dmcbl`, `sumcbl`.
- ВСЕ запросы выполняются строго к **Bitget API v2** (`https://api.bitget.com`) с `productType` в верхнем регистре:
  - `USDT-FUTURES` (USDT-M бессрочные фьючерсы)
  - `COIN-FUTURES` (Coin-M фьючерсы)
  - `USDC-FUTURES` (USDC-M фьючерсы)

## Авторизация и подпись HMAC-SHA256 (REST v2)
- Base URL: `https://api.bitget.com`
- Успешный ответ: `{"code": "00000", "msg": "success", "requestTime": ..., "data": ...}`.
- Строка для подписи (`prehash`):
  `timestamp + method.upper() + requestPath + ("?" + queryString if queryString else "") + body`
  - `timestamp`: текущее время в миллисекундах (`str(int(time.time() * 1000))`)
  - `requestPath`: путь начиная с `/api/v2/...` (без домена)
  - `body`: точная JSON-строка для POST (для GET — пустая строка `""`)
- Подпись: `base64.b64encode(hmac.new(secret_key.encode(), prehash.encode(), hashlib.sha256).digest()).decode()`.

| Обязательный HTTP-заголовок | Значение |
| --- | --- |
| `ACCESS-KEY` | API Key |
| `ACCESS-SIGN` | Base64 HMAC-SHA256 подпись |
| `ACCESS-TIMESTAMP` | Timestamp в миллисекундах |
| `ACCESS-PASSPHRASE` | Passphrase (строка) |
| `Content-Type` | `application/json` |
| `locale` | `en-US` |

## Spot REST v2 эндпоинты
| Метод и путь | Тип | Назначение и ключевые параметры |
| --- | --- | --- |
| `GET /api/v2/spot/public/symbols` | Public | Список торговых пар, точность цены/объёма (`pricePrecision`, `quantityPrecision`, `minTradeAmount`) |
| `GET /api/v2/spot/market/tickers` | Public | Тикеры (`symbol` опционально, например `BTCUSDT`) |
| `GET /api/v2/spot/market/candles` | Public | Свечи (`symbol`, `granularity`: `1min`,`5min`,`15min`,`1h`,`4h`,`1day`, `limit`) |
| `GET /api/v2/spot/market/orderbook` | Public | Стакан (`symbol`, `type`, `limit`) |
| `GET /api/v2/spot/account/assets` | Private | Балансы спота (`coin` опционально) |
| `POST /api/v2/spot/trade/place-order` | Private | Выставление ордера (`symbol`, `side`: `buy`/`sell`, `orderType`: `limit`/`market`, `force`: `gtc`/`ioc`/`fok`/`post_only`, `price`, `size`, `clientOid`) |
| `POST /api/v2/spot/trade/cancel-order` | Private | Отмена ордера (`symbol`, `orderId` или `clientOid`) |
| `GET /api/v2/spot/trade/orderInfo` | Private | Детали ордера (`orderId` или `clientOid`) |
| `GET /api/v2/spot/trade/unfilled-orders` | Private | Активные открытые ордера (`symbol` опционально) |
| `GET /api/v2/spot/trade/fills` | Private | История исполнений (`symbol`, `orderId`, `startTime`, `endTime`) |

## Mix / Futures REST v2 эндпоинты
| Метод и путь | Тип | Назначение и ключевые параметры |
| --- | --- | --- |
| `GET /api/v2/mix/market/contracts` | Public | Спецификация контрактов (`productType="USDT-FUTURES"`, `symbol` опционально) |
| `GET /api/v2/mix/market/ticker` | Public | Тикер фьючерса (`productType`, `symbol`) |
| `GET /api/v2/mix/market/candles` | Public | Свечи (`productType`, `symbol`, `granularity`: `1m`,`5m`,`15m`,`1H`,`4H`,`1D`, `limit`) |
| `GET /api/v2/mix/account/account` | Private | Баланс и маржа по контракту (`symbol`, `productType`, `marginCoin="USDT"`) |
| `GET /api/v2/mix/account/accounts` | Private | Все фьючерсные аккаунты (`productType`) |
| `POST /api/v2/mix/account/set-leverage` | Private | Установка плеча (`symbol`, `productType`, `marginCoin`, `leverage`, `holdSide` для hedge) |
| `POST /api/v2/mix/account/set-margin-mode` | Private | Режим маржи (`symbol`, `productType`, `marginCoin`, `marginMode`: `isolated`/`crossed`) |
| `GET /api/v2/mix/position/all-position` | Private | Все открытые позиции (`productType`, `marginCoin`) |
| `GET /api/v2/mix/position/single-position` | Private | Позиция по символу (`productType`, `symbol`, `marginCoin`) |
| `POST /api/v2/mix/order/place-order` | Private | Фьючерсный ордер (`symbol`, `productType`, `marginMode`, `marginCoin`, `size`, `price`, `side`: `buy`/`sell`, `tradeSide`: `open`/`close` в hedge-режиме, `orderType`: `limit`/`market`, `force`, `clientOid`, `presetStopSurplusPrice`, `presetStopLossPrice`) |
| `POST /api/v2/mix/order/cancel-order` | Private | Отмена фьючерсного ордера (`symbol`, `productType`, `orderId`/`clientOid`) |
| `GET /api/v2/mix/order/orders-pending` | Private | Открытые фьючерсные ордера (`productType`, `symbol`) |
| `POST /api/v2/mix/order/place-plan-order` | Private | Триггерный/условный ордер (`planType`: `normal_plan`, `triggerPrice`, `triggerType`: `mark_price`/`fill_price`) |
| `POST /api/v2/mix/order/place-tpsl-order` | Private | TP/SL ордер (`planType`: `profit_plan`/`loss_plan`/`pos_profit`/`pos_loss`, `triggerPrice`, `holdSide`) |
| `GET /api/v2/mix/order/fills` | Private | История сделок (`productType`, `symbol`, `startTime`, `endTime`) |

## WebSocket v2 (`public` и `private`)
- Public WS: `wss://ws.bitget.com/v2/ws/public`
- Private WS: `wss://ws.bitget.com/v2/ws/private`
- Авторизация Private WS:
  - `timestamp = str(int(time.time()))` (в секундах!)
  - `sign = base64(HMAC-SHA256(secret, timestamp + "GET" + "/user/verify"))`
  - Сообщение: `{"op": "login", "args": [{"apiKey": ..., "passphrase": ..., "timestamp": timestamp, "sign": sign}]}`
- Подписка: `{"op": "subscribe", "args": [{"instType": "USDT-FUTURES", "channel": "ticker", "instId": "BTCUSDT"}]}` (для спота `instType="SPOT"`).
- Heartbeat: отправляй текстовую строку `"ping"` каждые 25–30 секунд; сервер отвечает `"pong"`.

## Лимиты и типовые ошибки
- Частотные лимиты обычно 10–20 req/sec на IP/UID для торговых методов (`429` / `40014` при превышении).
- Все числовые поля (`size`, `price`, `leverage`) в JSON передавай строками (`"0.01"`), избегая float-артефактов.
"""

_PRESET_BYBIT_API_V5_MD = """# Bybit API v5 (Unified Trading) — Справочник

## Жёсткий запрет устаревших v2 / v3
- ЗАПРЕЩЕНО использовать `/v2/public/*`, `/v2/private/*`, `/contract/v3/*`, `/spot/v3/*`, `/unified/v3/*`.
- ВСЕ запросы выполняются строго к **Bybit API v5** (`https://api.bybit.com`, testnet: `https://api-testnet.bybit.com`).
- Обязательный параметр типа рынка: `category` ∈ `{"spot", "linear", "inverse", "option"}`.

## Авторизация и подпись HMAC-SHA256 (V5)
- Формула строки подписи (`param_str`):
  `f"{timestamp}{api_key}{recv_window}{payload}"`
  - Для `GET`: `payload` = сырая строка query-параметров (`category=linear&symbol=BTCUSDT`, без `?`).
  - Для `POST`: `payload` = точная JSON-строка тела запроса (`json.dumps(body, separators=(",", ":"))`).
- `X-BAPI-SIGN` = `hmac.new(api_secret.encode(), param_str.encode(), hashlib.sha256).hexdigest()` (нижний регистр hex).

| Обязательный HTTP-заголовок | Значение |
| --- | --- |
| `X-BAPI-API-KEY` | API Key |
| `X-BAPI-TIMESTAMP` | Timestamp в миллисекундах (`str(int(time.time() * 1000))`) |
| `X-BAPI-RECV-WINDOW` | Окно валидности в мс (по умолчанию `"5000"`, рекомендуемо `"5000"`..`"10000"`) |
| `X-BAPI-SIGN` | Lowercase hex HMAC-SHA256 подпись |
| `X-BAPI-SIGN-TYPE` | `"2"` |
| `Content-Type` | `"application/json"` (для POST) |

- Успешный ответ: `retCode == 0` (`{"retCode": 0, "retMsg": "OK", "result": {...}, "time": ...}`).

## Ключевые REST v5 эндпоинты
| Раздел | Метод и путь | Ключевые параметры |
| --- | --- | --- |
| Market | `GET /v5/market/time` | Серверное время (`timeSecond`, `timeNano`) |
| Market | `GET /v5/market/instruments-info` | `category`, `symbol` — фильтры `lotSizeFilter` (`qtyStep`, `minOrderQty`), `priceFilter` (`tickSize`) |
| Market | `GET /v5/market/tickers` | `category`, `symbol` |
| Market | `GET /v5/market/kline` | `category`, `symbol`, `interval` (`1`,`5`,`15`,`60`,`240`,`D`), `limit` (до 1000) |
| Market | `GET /v5/market/orderbook` | `category`, `symbol`, `limit` |
| Order | `POST /v5/order/create` | `category`, `symbol`, `side` (`Buy`/`Sell`), `orderType` (`Market`/`Limit`), `qty` (string!), `price`, `timeInForce` (`GTC`/`IOC`/`FOK`/`PostOnly`), `reduceOnly`, `positionIdx` (`0` one-way, `1` buy-hedge, `2` sell-hedge), `orderLinkId`, `takeProfit`, `stopLoss` |
| Order | `POST /v5/order/amend` | `category`, `symbol`, `orderId`/`orderLinkId`, `qty`, `price`, `takeProfit`, `stopLoss` |
| Order | `POST /v5/order/cancel` | `category`, `symbol`, `orderId`/`orderLinkId` |
| Order | `POST /v5/order/cancel-all` | `category`, `symbol` (или `settleCoin`) |
| Order | `GET /v5/order/realtime` | `category`, `symbol`/`settleCoin`, `openOnly=0` |
| Order | `GET /v5/order/history` | `category`, `symbol`, `limit`, `cursor` |
| Position | `GET /v5/position/list` | `category` (`linear`/`inverse`), `symbol` или `settleCoin="USDT"` |
| Position | `POST /v5/position/set-leverage` | `category`, `symbol`, `buyLeverage`, `sellLeverage` (строки; в one-way должны совпадать) |
| Position | `POST /v5/position/trading-stop` | `category`, `symbol`, `positionIdx`, `takeProfit`, `stopLoss`, `tpslMode` (`Full`/`Partial`) |
| Position | `POST /v5/position/switch-mode` | `category`, `symbol`/`coin`, `mode` (`0` Merged Single / `3` Both Sides) |
| Account | `GET /v5/account/wallet-balance` | `accountType="UNIFIED"`, `coin` опционально |
| Account | `GET /v5/account/fee-rate` | `category`, `symbol` |
| Account | `POST /v5/account/set-margin-mode` | `setMarginMode`: `"ISOLATED_MARGIN"`, `"REGULAR_MARGIN"`, `"PORTFOLIO_MARGIN"` |

## WebSocket v5
- Public: `wss://stream.bybit.com/v5/public/spot`, `wss://stream.bybit.com/v5/public/linear`, `wss://stream.bybit.com/v5/public/inverse`.
- Private: `wss://stream.bybit.com/v5/private` (топики: `position`, `execution`, `order`, `wallet`).
- Trade WS (низкая задержка создания/отмены ордеров): `wss://stream.bybit.com/v5/trade`.
- Авторизация Private/Trade WS:
  - `expires = int((time.time() + 10) * 1000)`
  - `sig = hmac.new(secret.encode(), f"GET/realtime{expires}".encode(), hashlib.sha256).hexdigest()`
  - Отправить: `{"op": "auth", "args": [api_key, expires, sig]}`
- Heartbeat: отправляй `{"op": "ping"}` каждые 20 секунд.

## Лимиты и заголовки
- Отслеживай `X-Bapi-Limit`, `X-Bapi-Limit-Status`, `X-Bapi-Limit-Reset-Timestamp`.
- Типовая ошибка времени: `10002` (invalid request / timestamp out of `recv_window`) — синхронизируй часы с `GET /v5/market/time`.
"""

_PRESET_BINANCE_API_MD = """# Binance API (Spot `/api/v3` & USDⓈ-M Futures `/fapi/v1`, `/fapi/v2`) — Справочник

## Базовые URL и авторизация HMAC-SHA256
- Spot REST: `https://api.binance.com` (резервные: `https://api1.binance.com`..`api4.binance.com`, публичные маркет-данные: `https://data-api.binance.vision`)
- USDⓈ-M Futures REST: `https://fapi.binance.com` (testnet: `https://testnet.binancefuture.com`)
- Заголовок ключа: `X-MBX-APIKEY: <api_key>`
- Подпись для `TRADE` и `USER_DATA`:
  - Добавь `timestamp=<epoch_ms>` и опционально `recvWindow=5000` (макс. `60000`).
  - Сформируй `total_params = query_string + request_body` (URL-encoded).
  - `signature = hmac.new(api_secret.encode(), total_params.encode(), hashlib.sha256).hexdigest()` (lowercase hex).
  - Передай `signature=...` последним параметром.

## Биржевые фильтры (`exchangeInfo`) — обязательное округление
Перед отправкой любого ордера проверяй фильтры из `exchangeInfo`:
| Фильтр | Поля | Правило |
| --- | --- | --- |
| `PRICE_FILTER` | `minPrice`, `maxPrice`, `tickSize` | `(price - minPrice) % tickSize == 0` (используй `Decimal`, не `float`) |
| `LOT_SIZE` | `minQty`, `maxQty`, `stepSize` | `(quantity - minQty) % stepSize == 0` |
| `NOTIONAL` / `MIN_NOTIONAL` | `minNotional` | `price * quantity >= minNotional` |

## Spot REST v3 эндпоинты (`/api/v3/*`)
| Метод и путь | Security | Ключевые параметры |
| --- | --- | --- |
| `GET /api/v3/time` | NONE | Серверное время `serverTime` |
| `GET /api/v3/exchangeInfo` | NONE | `symbol` или `symbols` — фильтры, лимиты, статус `TRADING` |
| `GET /api/v3/ticker/24hr` | NONE | `symbol` / `symbols` |
| `GET /api/v3/klines` | NONE | `symbol`, `interval` (`1m`,`5m`,`15m`,`1h`,`4h`,`1d`), `limit` (до 1000) |
| `GET /api/v3/depth` | NONE | `symbol`, `limit` (до 5000) |
| `GET /api/v3/account` | USER_DATA | Балансы, комиссии, права аккаунта |
| `POST /api/v3/order` | TRADE | `symbol`, `side` (`BUY`/`SELL`), `type` (`LIMIT`/`MARKET`/`STOP_LOSS_LIMIT`), `timeInForce` (`GTC`/`IOC`/`FOK`), `quantity` / `quoteOrderQty`, `price`, `newClientOrderId` |
| `DELETE /api/v3/order` | TRADE | `symbol`, `orderId` или `origClientOrderId` |
| `GET /api/v3/openOrders` | USER_DATA | `symbol` (без `symbol` вес = 80!) |
| `GET /api/v3/myTrades` | USER_DATA | `symbol`, `orderId`, `fromId`, `limit` |
| `POST/PUT/DELETE /api/v3/userDataStream` | USER_STREAM | Создание/продление (каждые 30 мин)/закрытие `listenKey` |

## USDⓈ-M Futures REST эндпоинты (`/fapi/v1/*`, `/fapi/v2/*`)
| Метод и путь | Security | Ключевые параметры |
| --- | --- | --- |
| `GET /fapi/v1/exchangeInfo` | NONE | Спецификации бессрочных контрактов и фильтры |
| `GET /fapi/v1/premiumIndex` | NONE | `markPrice`, `indexPrice`, `lastFundingRate`, `nextFundingTime` |
| `GET /fapi/v1/klines` | NONE | `symbol`, `interval`, `limit` (до 1500) |
| `GET /fapi/v2/balance` | USER_DATA | Балансы фьючерсного кошелька (`availableBalance`, `crossWalletBalance`) |
| `GET /fapi/v2/account` | USER_DATA | Полное состояние аккаунта, маржи и позиций |
| `GET /fapi/v2/positionRisk` | USER_DATA | Текущие позиции (`positionAmt`, `entryPrice`, `unRealizedProfit`, `liquidationPrice`, `leverage`) |
| `POST /fapi/v1/leverage` | TRADE | `symbol`, `leverage` (`1..125`) |
| `POST /fapi/v1/marginType` | TRADE | `symbol`, `marginType`: `"ISOLATED"` или `"CROSSED"` |
| `POST /fapi/v1/order` | TRADE | `symbol`, `side`, `positionSide` (`BOTH`/`LONG`/`SHORT`), `type` (`LIMIT`/`MARKET`/`STOP_MARKET`/`TAKE_PROFIT_MARKET`), `quantity`, `price`, `stopPrice`, `reduceOnly`, `timeInForce` |
| `DELETE /fapi/v1/order` | TRADE | `symbol`, `orderId` / `origClientOrderId` |
| `GET /fapi/v1/openOrders` | USER_DATA | Открытые фьючерсные ордера |
| `POST/PUT/DELETE /fapi/v1/listenKey` | USER_STREAM | Управление `listenKey` для Futures User Data Stream |

## WebSocket Streams и WebSocket API
- Spot Streams: `wss://stream.binance.com:9443/ws/<streamName>` или комбинированный `/stream?streams=btcusdt@aggTrade/btcusdt@depth@100ms`.
- Futures Streams: `wss://fstream.binance.com/ws/<streamName>`.
- Spot WebSocket API: `wss://ws-api.binance.com:443/ws-api/v3` (поддержка `order.place`, `order.cancel`, `account.status`).
- Отслеживай заголовки веса `X-MBX-USED-WEIGHT-1M` и `X-MBX-ORDER-COUNT-10S`; при `429` немедленно снижай частоту (иначе возможен бан IP `418`).
"""

_PRESET_CONTEXT7_MCP_MD = """# Context7 Live Docs (MCP) — Инструкция агента

Этот агент подключён к удалённому Streamable HTTP MCP-серверу **Context7** (`https://mcp.context7.com/mcp`) для получения свежей, актуальной документации любых библиотек и фреймворков (`ccxt`, `fastapi`, `pydantic`, `sqlalchemy`, `grammy`, `react`, `nextjs` и др.) на лету.

## Порядок работы через `agent_mcp_call`
1. При необходимости проверь список инструментов сервера:
   `agent_mcp_call(agent_id="<id>", action="list_tools")`
2. Найди точный идентификатор библиотеки (`resolve-library-id`):
   `agent_mcp_call(agent_id="<id>", action="call_tool", tool_name="resolve-library-id", arguments={"libraryName": "ccxt", "query": "..."})`
3. Запроси свежую документацию по конкретной теме (`query-docs` или `get-library-docs` — проверь точное имя в `list_tools`):
   `agent_mcp_call(agent_id="<id>", action="call_tool", tool_name="query-docs", arguments={"libraryId": "/ccxt/ccxt", "query": "createOrder bitget futures leverage"})`

## Правила
- Все запросы к Context7 маршрутизируются через глобальный прокси / Xray Hub.
- Если библиотека известна, всегда сверяй актуальные сигнатуры функций и breaking changes перед генерацией кода.
"""


BUILTIN_AGENT_PRESETS: list[dict[str, Any]] = [
    {
        "preset_id": "telegram_bot_api",
        "slug": "telegram-bot-api",
        "name": "Telegram Bot API",
        "icon": "✈️",
        "description": "Официальный Telegram Bot API: Stars (XTR), PaidMedia, Mini Apps, LinkPreviewOptions, ReplyParameters, реакции и webhooks.",
        "system_prompt": (
            "Ты эксперт по актуальному Telegram Bot API (7.x/8.x). "
            "Перед использованием любого метода или типа API обязательно проверяй его точные параметры, "
            "сигнатуры и ограничения через `agent_docs_search` и `agent_docs_read`. "
            "Не используй устаревшие поля (`disable_web_page_preview`, `reply_to_message_id`) — "
            "применяй `LinkPreviewOptions`, `ReplyParameters`, `ReactionType`, валюту `XTR` для Stars "
            "и проверяй `X-Telegram-Bot-Api-Secret-Token` на вебхуках."
        ),
        "doc_urls": [
            "https://core.telegram.org/bots/api",
        ],
        "manual_docs_md": _PRESET_TELEGRAM_BOT_API_MD.strip(),
        "mcp_mode": "none",
        "mcp_config": {},
        "auto_sync_hours": 24,
    },
    {
        "preset_id": "aiogram_v3",
        "slug": "aiogram-v3",
        "name": "Aiogram 3.x",
        "icon": "🤖",
        "description": "Эталонный стек Aiogram 3.x: Router, Dispatcher, магические фильтры F, CallbackData, FSMContext, middlewares и webhooks.",
        "system_prompt": (
            "Ты эксперт по Aiogram 3.x (3.7+). Пиши код строго на архитектуре Aiogram 3: "
            "`Router`, `Dispatcher`, `DefaultBotProperties`, магические фильтры `F`, `CommandStart`, "
            "`CallbackData`, `FSMContext`, `BaseMiddleware`, `InlineKeyboardBuilder`. "
            "СТРОГО ЗАПРЕЩЕНЫ устаревшие конструкции Aiogram 2.x (`executor.start_polling`, "
            "`@dp.message_handler`, `types.ParseMode`, `Dispatcher(bot)`). "
            "Сверяй детали и сигнатуры через `agent_docs_search` / `agent_docs_read`."
        ),
        "doc_urls": [
            "https://docs.aiogram.dev/en/latest/dispatcher/router.html",
            "https://docs.aiogram.dev/en/latest/dispatcher/filters/magic_filters.html",
            "https://docs.aiogram.dev/en/latest/dispatcher/finite_state_machine/index.html",
            "https://docs.aiogram.dev/en/latest/dispatcher/middlewares.html",
            "https://docs.aiogram.dev/en/latest/dispatcher/webhook.html",
        ],
        "manual_docs_md": _PRESET_AIOGRAM_V3_MD.strip(),
        "mcp_mode": "none",
        "mcp_config": {},
        "auto_sync_hours": 72,
    },
    {
        "preset_id": "bitget_api_v2",
        "slug": "bitget-api-v2",
        "name": "Bitget API v2",
        "icon": "📈",
        "description": "Bitget API v2 (Spot, USDT/COIN/USDC-FUTURES, WebSocket v2): подпись ACCESS-SIGN HMAC-SHA256 Base64, эндпоинты и запрет v1.",
        "system_prompt": (
            "Ты эксперт по Bitget API v2 (Spot, Mix Futures и WebSocket v2). "
            "СТРОГО ЗАПРЕЩЕНО использовать депрекейтнутые маршруты Bitget v1 (`/api/spot/v1/*`, `/api/mix/v1/*`, `umcbl`, `dmcbl`). "
            "Используй только `/api/v2/spot/*`, `/api/v2/mix/*`, `productType` (`USDT-FUTURES`/`COIN-FUTURES`/`USDC-FUTURES`), "
            "заголовки `ACCESS-KEY`, `ACCESS-SIGN` (Base64 HMAC-SHA256), `ACCESS-TIMESTAMP`, `ACCESS-PASSPHRASE` "
            "и WebSocket v2 (`wss://ws.bitget.com/v2/ws/public` и `private`). "
            "Всегда сверяй точные имена параметров и эндпоинтов через `agent_docs_search` / `agent_docs_read`."
        ),
        "doc_urls": [
            "https://www.bitget.com/api-doc/common/intro",
        ],
        "manual_docs_md": _PRESET_BITGET_API_V2_MD.strip(),
        "mcp_mode": "none",
        "mcp_config": {},
        "auto_sync_hours": 0,
    },
    {
        "preset_id": "bybit_api_v5",
        "slug": "bybit-api-v5",
        "name": "Bybit API v5",
        "icon": "🟡",
        "description": "Bybit V5 Unified Trading (Spot, Linear, Inverse, Option, WS v5): подпись X-BAPI-SIGN, /v5/* эндпоинты и запрет v2/v3.",
        "system_prompt": (
            "Ты эксперт по Bybit V5 Unified Trading API. "
            "СТРОГО ЗАПРЕЩЕНО использовать устаревшие маршруты v2/v3 (`/v2/private/*`, `/contract/v3/*`, `/spot/v3/*`). "
            "Всегда используй `/v5/*`, обязательный `category` (`spot`/`linear`/`inverse`/`option`), "
            "заголовки `X-BAPI-API-KEY`, `X-BAPI-TIMESTAMP`, `X-BAPI-RECV-WINDOW`, `X-BAPI-SIGN` "
            "(HMAC-SHA256 hex от `timestamp + api_key + recv_window + payload`) и строковые значения для `qty`/`price`. "
            "Проверяй точные поля запросов и ответов через `agent_docs_search` / `agent_docs_read`."
        ),
        "doc_urls": [
            "https://raw.githubusercontent.com/bybit-exchange/docs/main/docs/v5/intro.mdx",
            "https://bybit-exchange.github.io/docs/v5/intro",
        ],
        "manual_docs_md": _PRESET_BYBIT_API_V5_MD.strip(),
        "mcp_mode": "none",
        "mcp_config": {},
        "auto_sync_hours": 0,
    },
    {
        "preset_id": "binance_api",
        "slug": "binance-api",
        "name": "Binance API (Spot & Futures)",
        "icon": "🔶",
        "description": "Binance Spot (/api/v3/*) и USDⓈ-M Futures (/fapi/v1/*, /fapi/v2/*), официальные Markdown-доки, фильтры LOT_SIZE/PRICE_FILTER и WS.",
        "system_prompt": (
            "Ты эксперт по Binance API (Spot `/api/v3/*` и USDⓈ-M Futures `/fapi/v1/*`, `/fapi/v2/*`, WebSocket Streams и WS API). "
            "Всегда применяй `X-MBX-APIKEY`, подпись `HMAC-SHA256` hex с `timestamp` и `recvWindow`, "
            "округление цен и объёмов через `Decimal` по фильтрам `PRICE_FILTER` (`tickSize`) и `LOT_SIZE` (`stepSize`), "
            "и контроль лимитов `X-MBX-USED-WEIGHT-1M`. "
            "Сверяй точные параметры и веса эндпоинтов через `agent_docs_search` / `agent_docs_read`."
        ),
        "doc_urls": [
            "https://raw.githubusercontent.com/binance/binance-spot-api-docs/master/rest-api.md",
            "https://raw.githubusercontent.com/binance/binance-spot-api-docs/master/web-socket-streams.md",
        ],
        "manual_docs_md": _PRESET_BINANCE_API_MD.strip(),
        "mcp_mode": "none",
        "mcp_config": {},
        "auto_sync_hours": 72,
    },
    {
        "preset_id": "context7_mcp",
        "slug": "context7-mcp",
        "name": "Context7 Live Docs (MCP)",
        "icon": "📚",
        "description": "Подключённый HTTP MCP-клиент Context7 (`mcp.context7.com/mcp`) для получения свежей документации ccxt, FastAPI, Pydantic и любых библиотек.",
        "system_prompt": (
            "У тебя подключён живой MCP-сервер документации Context7. "
            "Для проверки свежих API любых библиотек (`ccxt`, `fastapi`, `pydantic`, `grammy`, `sqlalchemy` и др.) "
            "вызывай `agent_mcp_call` с этим `agent_id` (сначала `action=\"list_tools\"` при необходимости, "
            "затем `resolve-library-id` и запрос документации)."
        ),
        "doc_urls": [],
        "manual_docs_md": _PRESET_CONTEXT7_MCP_MD.strip(),
        "mcp_mode": "http",
        "mcp_config": {
            "url": "https://mcp.context7.com/mcp",
            "headers": {},
        },
        "auto_sync_hours": 0,
    },
]

BUILTIN_AGENT_PRESETS_BY_ID: dict[str, dict[str, Any]] = {
    p["preset_id"]: p for p in BUILTIN_AGENT_PRESETS
}


def list_public_presets() -> list[dict[str, Any]]:
    """Return UI-friendly metadata for the 6 built-in presets."""
    out: list[dict[str, Any]] = []
    for p in BUILTIN_AGENT_PRESETS:
        out.append(
            {
                "preset_id": p["preset_id"],
                "slug": p["slug"],
                "name": p["name"],
                "icon": p["icon"],
                "description": p["description"],
                "mcp_mode": p["mcp_mode"],
                "doc_urls_count": len(p.get("doc_urls") or []),
                "has_manual": bool(p.get("manual_docs_md")),
            }
        )
    return out


# ---------------------------------------------------------------------------
# 3. URL SSRF Guard & Safe Proxy-Routed HTTP Fetcher
# ---------------------------------------------------------------------------


def validate_agent_url_security(
    url: str,
    *,
    is_admin: bool,
    resolve_dns: bool = True,
) -> tuple[str, int]:
    """Validate HTTP/HTTPS URL and enforce SSRF rules via `proxy_router.validate_proxy_target_security`."""
    clean = str(url or "").strip()
    if not clean or len(clean) > 2048:
        raise ValueError("Укажите корректный HTTP/HTTPS URL (до 2048 символов).")
    parts = urlsplit(clean)
    scheme = (parts.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError(f"Запрещённая схема URL '{parts.scheme}': разрешены только http:// и https://.")
    host = (parts.hostname or "").strip()
    if not host:
        raise ValueError("В URL не указано имя хоста.")
    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise ValueError("Некорректный порт в URL.") from exc
    try:
        proxy_router.validate_proxy_target_security(
            host,
            port,
            is_admin=is_admin,
            resolve_dns=resolve_dns,
        )
    except proxy_router.ProxyConfigError as exc:
        raise ValueError(str(exc)) from exc
    return (host, port)


class _SafeAgentRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbids non-HTTP(S) redirects, re-validates SSRF on every hop, and caps redirect depth."""

    def __init__(self, *, is_admin: bool, max_redirects: int = MAX_HTTP_REDIRECTS) -> None:
        super().__init__()
        self._is_admin = bool(is_admin)
        self._max_redirects = max(1, int(max_redirects))
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        self._hops += 1
        if self._hops > self._max_redirects:
            raise urllib.error.HTTPError(
                newurl, code, "Превышен лимит перенаправлений HTTP", headers, fp
            )
        resolved = urljoin(req.full_url, str(newurl or "").strip())
        validate_agent_url_security(resolved, is_admin=self._is_admin, resolve_dns=True)
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def _fetch_url_bytes_sync(
    url: str,
    *,
    proxy_url: Optional[str],
    is_admin: bool,
    timeout_sec: int = HTTP_FETCH_TIMEOUT_SEC,
    max_bytes: int = MAX_DOC_URL_BYTES,
) -> tuple[bytes, str, str]:
    """Download URL synchronously through `proxy_url` with SSRF, redirect and 8 MB guards."""
    validate_agent_url_security(url, is_admin=is_admin, resolve_dns=True)
    opener = proxy_router.build_urllib_proxy_opener(proxy_url)
    # Replace default redirect handler with SSRF-checked redirect handler
    opener.handlers = [
        h for h in opener.handlers if not isinstance(h, urllib.request.HTTPRedirectHandler)
    ]
    opener.add_handler(_SafeAgentRedirectHandler(is_admin=is_admin))

    req = urllib.request.Request(
        url,
        method="GET",
        headers={
            "User-Agent": "ZeroHub-ContextAgents/1.0 (+https://localhost)",
            "Accept": "text/markdown, text/plain, application/json, text/html;q=0.9, */*;q=0.5",
            "Accept-Encoding": "identity",
        },
    )
    with opener.open(req, timeout=timeout_sec) as resp:
        final_url = str(getattr(resp, "geturl", lambda: url)() or url)
        ctype = str(resp.headers.get("Content-Type") or "").strip().lower()
        buf = bytearray()
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError(
                    f"Размер документа по URL превышает лимит {max_bytes // (1024 * 1024)} МБ"
                )
        return (bytes(buf), ctype, final_url)


# ---------------------------------------------------------------------------
# 4. Smart Documentation Chunkers (HTML + Tables, Markdown, OpenAPI / JSON)
# ---------------------------------------------------------------------------

_MD_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s*(`{3,}|~{3,})")
_ENDPOINT_TOKEN_RE = re.compile(r"(?:(?:GET|POST|PUT|PATCH|DELETE)\s+)?/[A-Za-z0-9_./{}:-]+")
_WHITESPACE_RUN_RE = re.compile(r"[ \t\f\v]+")


def _clean_section_key(heading: str, anchor: str = "") -> str:
    if anchor and str(anchor).strip():
        return str(anchor).strip().lstrip("#")[:200]
    h = str(heading or "").strip()
    if not h:
        return "section"
    m_ep = _ENDPOINT_TOKEN_RE.search(h)
    if m_ep:
        return m_ep.group(0).strip()[:200]
    cleaned = re.sub(r"`+", "", h)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned[:200]


def _split_long_section_text(
    text: str,
    *,
    title: str,
    section_key: str,
    source_label: str,
    max_chars: int = CHUNK_TARGET_MAX_CHARS,
) -> list[dict[str, Any]]:
    body = str(text or "").strip()
    if not body:
        return []
    if len(body) <= max_chars:
        return [
            {
                "source_label": source_label,
                "section_key": section_key,
                "title": title,
                "content": body,
            }
        ]

    # Split cleanly on paragraph/line boundaries without breaking inside fenced code blocks
    lines = body.splitlines()
    chunks: list[dict[str, Any]] = []
    cur_lines: list[str] = []
    cur_len = 0
    in_fence = False
    fence_marker = ""
    part_idx = 1

    def _flush() -> None:
        nonlocal cur_lines, cur_len, part_idx
        joined = "\n".join(cur_lines).strip()
        if joined:
            part_title = title if part_idx == 1 else f"{title} (часть {part_idx})"
            prefix = f"## {part_title}\n\n" if part_idx > 1 and not joined.startswith("#") else ""
            chunks.append(
                {
                    "source_label": source_label,
                    "section_key": section_key if part_idx == 1 else f"{section_key}#p{part_idx}",
                    "title": part_title,
                    "content": (prefix + joined).strip(),
                }
            )
            part_idx += 1
        cur_lines = []
        cur_len = 0

    for ln in lines:
        fm = _FENCE_RE.match(ln)
        if fm:
            marker_ch = fm.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_marker = marker_ch
            elif marker_ch == fence_marker:
                in_fence = False
                fence_marker = ""

        # Allow splitting when not in code fence and approaching max_chars
        if (
            not in_fence
            and cur_lines
            and cur_len + len(ln) + 1 > max_chars
            and (not ln.strip() or cur_len >= CHUNK_TARGET_MIN_CHARS)
        ):
            _flush()
        elif in_fence and cur_len + len(ln) + 1 > max_chars * 2:
            # Extreme safeguard for huge single code block
            cur_lines.append("```")
            _flush()
            cur_lines.append("```")
            cur_len = 4

        cur_lines.append(ln)
        cur_len += len(ln) + 1

    _flush()
    return chunks


def parse_markdown_to_doc_chunks(
    text: str,
    *,
    source_label: str = "manual",
    default_title: str = "Документация",
    max_chunks: int = MAX_CHUNKS_PER_AGENT,
) -> list[dict[str, Any]]:
    """Split Markdown / llms.txt / plain text by headings `#..####` without breaking fenced code blocks."""
    raw = str(text or "").replace("\r\n", "\n").replace("\r", "\n").strip()
    if not raw:
        return []

    sections: list[tuple[str, str, list[str]]] = []
    cur_title = default_title
    cur_key = _clean_section_key(default_title)
    cur_buf: list[str] = []
    in_fence = False
    fence_ch = ""

    for ln in raw.splitlines():
        fm = _FENCE_RE.match(ln)
        if fm:
            ch = fm.group(1)[0]
            if not in_fence:
                in_fence = True
                fence_ch = ch
            elif ch == fence_ch:
                in_fence = False
                fence_ch = ""
            cur_buf.append(ln)
            continue

        if not in_fence:
            hm = _MD_HEADING_RE.match(ln)
            if hm:
                if "\n".join(cur_buf).strip():
                    sections.append((cur_title, cur_key, cur_buf))
                heading_text = hm.group(2).strip()
                cur_title = heading_text[:240] or default_title
                cur_key = _clean_section_key(cur_title)
                cur_buf = [ln]
                continue
        cur_buf.append(ln)

    if "\n".join(cur_buf).strip():
        sections.append((cur_title, cur_key, cur_buf))

    out: list[dict[str, Any]] = []
    for sec_title, sec_key, sec_lines in sections:
        body = "\n".join(sec_lines).strip()
        if not body:
            continue
        for ch in _split_long_section_text(
            body,
            title=sec_title,
            section_key=sec_key,
            source_label=source_label,
        ):
            out.append(ch)
            if len(out) >= max_chunks:
                return out
    return out


class _DocHTMLToSectionsParser(HTMLParser):
    """Stdlib HTMLParser converting headings `h1..h4`, lists, `<pre><code>` and `<table>` to Markdown sections."""

    _SKIP_TAGS = frozenset({"script", "style", "noscript", "svg", "template", "iframe", "head"})
    _HEADING_TAGS = frozenset({"h1", "h2", "h3", "h4"})

    def __init__(self, default_title: str = "Документация") -> None:
        super().__init__(convert_charrefs=True)
        self.sections: list[dict[str, str]] = []
        self._skip_depth = 0
        self._cur_title = default_title
        self._cur_anchor = ""
        self._cur_blocks: list[str] = []

        self._in_heading: Optional[str] = None
        self._heading_buf: list[str] = []
        self._heading_anchor = ""

        self._in_pre = False
        self._pre_buf: list[str] = []
        self._in_inline_code = False

        self._in_p = False
        self._p_buf: list[str] = []

        self._in_li = False
        self._li_buf: list[str] = []

        self._in_table = False
        self._table_rows: list[list[str]] = []
        self._cur_row: Optional[list[str]] = None
        self._in_cell = False
        self._cell_buf: list[str] = []

    def _flush_section(self) -> None:
        body = "\n\n".join(b for b in self._cur_blocks if b.strip()).strip()
        if body:
            self.sections.append(
                {
                    "title": self._cur_title,
                    "anchor": self._cur_anchor,
                    "content": body,
                }
            )
        self._cur_blocks = []

    def _flush_p(self) -> None:
        if self._p_buf:
            txt = _WHITESPACE_RUN_RE.sub(" ", "".join(self._p_buf)).strip()
            if txt:
                self._cur_blocks.append(txt)
            self._p_buf = []

    def _flush_li(self) -> None:
        if self._li_buf:
            txt = _WHITESPACE_RUN_RE.sub(" ", "".join(self._li_buf)).strip()
            if txt:
                self._cur_blocks.append(f"- {txt}")
            self._li_buf = []

    def _render_table_markdown(self) -> str:
        rows = [r for r in self._table_rows if any(c.strip() for c in r)]
        if not rows:
            return ""
        col_cnt = max(len(r) for r in rows)
        if col_cnt <= 0:
            return ""
        norm_rows: list[list[str]] = []
        for r in rows:
            padded = list(r) + [""] * (col_cnt - len(r))
            norm_rows.append([c.replace("|", "\\|").replace("\n", " ").strip() for c in padded[:col_cnt]])
        header = norm_rows[0]
        sep = ["---"] * col_cnt
        lines = [
            "| " + " | ".join(header) + " |",
            "| " + " | ".join(sep) + " |",
        ]
        for body_row in norm_rows[1:]:
            lines.append("| " + " | ".join(body_row) + " |")
        return "\n".join(lines)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, Optional[str]]]) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth += 1
            return
        if self._skip_depth > 0:
            return
        attr_map = {str(k).lower(): str(v or "") for k, v in attrs}

        if t in self._HEADING_TAGS:
            self._flush_p()
            self._flush_li()
            self._flush_section()
            self._in_heading = t
            self._heading_buf = []
            self._heading_anchor = attr_map.get("id", "").strip()
            return

        if t == "a" and self._in_heading:
            cand = (
                attr_map.get("name")
                or attr_map.get("id")
                or attr_map.get("href", "").lstrip("#")
            ).strip()
            if cand and not self._heading_anchor and "://" not in cand and "/" not in cand:
                self._heading_anchor = cand
            return

        if t == "table":
            self._flush_p()
            self._flush_li()
            self._in_table = True
            self._table_rows = []
            self._cur_row = None
            return

        if self._in_table:
            if t == "tr":
                self._cur_row = []
                return
            if t in ("th", "td"):
                self._in_cell = True
                self._cell_buf = []
                return
            if t == "br" and self._in_cell:
                self._cell_buf.append(" ")
                return
            if t == "code" and self._in_cell:
                self._cell_buf.append("`")
                self._in_inline_code = True
                return
            return

        if t == "pre":
            self._flush_p()
            self._flush_li()
            self._in_pre = True
            self._pre_buf = []
            return

        if t == "code" and not self._in_pre:
            self._in_inline_code = True
            if self._in_heading:
                self._heading_buf.append("`")
            elif self._in_li:
                self._li_buf.append("`")
            else:
                self._p_buf.append("`")
            return

        if t == "li":
            self._flush_p()
            self._flush_li()
            self._in_li = True
            self._li_buf = []
            return

        if t in ("p", "div", "blockquote"):
            self._flush_p()
            self._in_p = True
            return

        if t == "br":
            if self._in_pre:
                self._pre_buf.append("\n")
            elif self._in_li:
                self._li_buf.append(" ")
            elif not self._in_heading:
                self._p_buf.append("\n")

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in self._SKIP_TAGS:
            self._skip_depth = max(0, self._skip_depth - 1)
            return
        if self._skip_depth > 0:
            return

        if t == self._in_heading:
            title_txt = _WHITESPACE_RUN_RE.sub(" ", "".join(self._heading_buf)).strip()
            level = int(t[1]) if len(t) == 2 and t[1].isdigit() else 2
            self._cur_title = title_txt[:240] or "Раздел"
            self._cur_anchor = self._heading_anchor
            self._cur_blocks = [f"{'#' * level} {self._cur_title}"]
            self._in_heading = None
            self._heading_buf = []
            self._heading_anchor = ""
            return

        if t == "table" and self._in_table:
            md_tbl = self._render_table_markdown()
            if md_tbl:
                self._cur_blocks.append(md_tbl)
            self._in_table = False
            self._table_rows = []
            self._cur_row = None
            self._in_cell = False
            self._cell_buf = []
            return

        if self._in_table:
            if t == "code" and self._in_cell and self._in_inline_code:
                self._cell_buf.append("`")
                self._in_inline_code = False
                return
            if t in ("th", "td") and self._in_cell:
                cell_txt = _WHITESPACE_RUN_RE.sub(" ", "".join(self._cell_buf)).strip()
                if self._cur_row is not None:
                    self._cur_row.append(cell_txt)
                self._in_cell = False
                self._cell_buf = []
                return
            if t == "tr" and self._cur_row is not None:
                if self._cur_row:
                    self._table_rows.append(self._cur_row)
                self._cur_row = None
                return
            return

        if t == "pre" and self._in_pre:
            code_txt = "".join(self._pre_buf).strip("\n")
            if code_txt.strip():
                self._cur_blocks.append(f"```\n{code_txt}\n```")
            self._in_pre = False
            self._pre_buf = []
            return

        if t == "code" and not self._in_pre and self._in_inline_code:
            self._in_inline_code = False
            if self._in_heading:
                self._heading_buf.append("`")
            elif self._in_li:
                self._li_buf.append("`")
            else:
                self._p_buf.append("`")
            return

        if t == "li" and self._in_li:
            self._flush_li()
            self._in_li = False
            return

        if t in ("p", "div", "blockquote"):
            self._flush_p()
            self._in_p = False

    def handle_data(self, data: str) -> None:
        if self._skip_depth > 0 or not data:
            return
        if self._in_pre:
            self._pre_buf.append(data)
            return
        if self._in_heading:
            self._heading_buf.append(data)
            return
        if self._in_table:
            if self._in_cell:
                self._cell_buf.append(data)
            return
        if self._in_li:
            self._li_buf.append(data)
            return
        self._p_buf.append(data)

    def finalize(self) -> list[dict[str, str]]:
        self._flush_p()
        self._flush_li()
        self._flush_section()
        return self.sections


def parse_html_to_doc_chunks(
    html_text: str,
    *,
    source_label: str = "html",
    default_title: str = "Документация",
    max_chunks: int = MAX_CHUNKS_PER_AGENT,
) -> list[dict[str, Any]]:
    """Parse HTML page (including Telegram Bot API style tables) into Markdown-formatted doc chunks."""
    parser = _DocHTMLToSectionsParser(default_title=default_title)
    parser.feed(str(html_text or ""))
    parser.close()
    raw_sections = parser.finalize()

    out: list[dict[str, Any]] = []
    for sec in raw_sections:
        title = str(sec.get("title") or default_title).strip()[:240]
        anchor = str(sec.get("anchor") or "").strip()
        content = str(sec.get("content") or "").strip()
        if not content:
            continue
        sec_key = _clean_section_key(title, anchor=anchor)
        for ch in _split_long_section_text(
            content,
            title=title,
            section_key=sec_key,
            source_label=source_label,
        ):
            out.append(ch)
            if len(out) >= max_chunks:
                return out
    return out


def _schema_type_hint(schema: Any) -> str:
    if not isinstance(schema, dict):
        return ""
    if "$ref" in schema:
        return str(schema["$ref"]).rsplit("/", 1)[-1]
    t = str(schema.get("type") or "")
    if t == "array":
        inner = _schema_type_hint(schema.get("items"))
        return f"array<{inner}>" if inner else "array"
    if "enum" in schema and isinstance(schema["enum"], list):
        vals = ", ".join(str(x) for x in schema["enum"][:6])
        return f"{t or 'enum'} ({vals})"
    return t or "object"


def parse_openapi_or_json_to_doc_chunks(
    json_text: str,
    *,
    source_label: str = "openapi",
    max_chunks: int = MAX_CHUNKS_PER_AGENT,
) -> list[dict[str, Any]]:
    """Parse OpenAPI 3 / Swagger 2 or method/type JSON schemas into structured Markdown sections."""
    try:
        doc = json.loads(str(json_text or ""))
    except Exception:
        return []
    if not isinstance(doc, dict):
        return []

    out: list[dict[str, Any]] = []

    # 1. OpenAPI / Swagger (`paths`)
    paths = doc.get("paths")
    if isinstance(paths, dict) and paths:
        info = doc.get("info") if isinstance(doc.get("info"), dict) else {}
        api_title = str(info.get("title") or "OpenAPI")
        api_ver = str(info.get("version") or "")
        if api_title or info.get("description"):
            intro_lines = [f"# {api_title}" + (f" ({api_ver})" if api_ver else "")]
            if info.get("description"):
                intro_lines.append(str(info["description"])[:2000])
            servers = doc.get("servers") if isinstance(doc.get("servers"), list) else []
            if servers:
                srv_urls = [str(s.get("url") or "") for s in servers if isinstance(s, dict) and s.get("url")]
                if srv_urls:
                    intro_lines.append("Servers: " + ", ".join(f"`{u}`" for u in srv_urls[:5]))
            out.append(
                {
                    "source_label": source_label,
                    "section_key": "openapi_overview",
                    "title": f"{api_title} Overview",
                    "content": "\n\n".join(intro_lines),
                }
            )

        http_methods = ("get", "post", "put", "patch", "delete", "head", "options")
        for path_str, path_item in paths.items():
            if not isinstance(path_item, dict):
                continue
            shared_params = path_item.get("parameters") if isinstance(path_item.get("parameters"), list) else []
            for method_name in http_methods:
                op = path_item.get(method_name)
                if not isinstance(op, dict):
                    continue
                sec_key = f"{method_name.upper()} {path_str}"
                summary = str(op.get("summary") or op.get("operationId") or "").strip()
                title = f"{sec_key} — {summary}" if summary else sec_key
                lines = [f"## {title}"]
                if op.get("description"):
                    lines.append(str(op["description"]).strip()[:1200])

                all_params = list(shared_params) + (
                    op.get("parameters") if isinstance(op.get("parameters"), list) else []
                )
                if all_params:
                    lines.append("| Parameter | In | Required | Type | Description |")
                    lines.append("| --- | --- | --- | --- | --- |")
                    for p in all_params[:50]:
                        if not isinstance(p, dict):
                            continue
                        pname = str(p.get("name") or "")
                        pin = str(p.get("in") or "")
                        preq = "yes" if p.get("required") else "no"
                        ptype = _schema_type_hint(p.get("schema") or p)
                        pdesc = str(p.get("description") or "").replace("|", "\\|").replace("\n", " ")[:200]
                        lines.append(f"| `{pname}` | {pin} | {preq} | `{ptype}` | {pdesc} |")

                req_body = op.get("requestBody")
                if isinstance(req_body, dict):
                    content_map = req_body.get("content") if isinstance(req_body.get("content"), dict) else {}
                    json_media = content_map.get("application/json") or next(iter(content_map.values()), None)
                    if isinstance(json_media, dict) and isinstance(json_media.get("schema"), dict):
                        rb_schema = json_media["schema"]
                        props = rb_schema.get("properties") if isinstance(rb_schema.get("properties"), dict) else {}
                        req_set = set(rb_schema.get("required") or []) if isinstance(rb_schema.get("required"), list) else set()
                        if props:
                            lines.append("\n### Request Body Fields")
                            lines.append("| Field | Required | Type | Description |")
                            lines.append("| --- | --- | --- | --- |")
                            for fk, fv in list(props.items())[:50]:
                                ftype = _schema_type_hint(fv)
                                fdesc = str((fv or {}).get("description") or "").replace("|", "\\|").replace("\n", " ")[:200] if isinstance(fv, dict) else ""
                                lines.append(f"| `{fk}` | {'yes' if fk in req_set else 'no'} | `{ftype}` | {fdesc} |")
                        elif "$ref" in rb_schema:
                            lines.append(f"\nRequest Body Schema: `{_schema_type_hint(rb_schema)}`")

                responses = op.get("responses")
                if isinstance(responses, dict) and responses:
                    resp_parts = []
                    for code, rinfo in list(responses.items())[:8]:
                        rdesc = str((rinfo or {}).get("description") or "") if isinstance(rinfo, dict) else ""
                        resp_parts.append(f"`{code}` {rdesc[:100]}".strip())
                    lines.append("\nResponses: " + "; ".join(resp_parts))

                for ch in _split_long_section_text(
                    "\n".join(lines),
                    title=title[:240],
                    section_key=sec_key[:200],
                    source_label=source_label,
                ):
                    out.append(ch)
                    if len(out) >= max_chunks:
                        return out

        # Components schemas
        schemas = (
            (doc.get("components") or {}).get("schemas")
            if isinstance(doc.get("components"), dict)
            else doc.get("definitions")
        )
        if isinstance(schemas, dict):
            for sname, sdef in schemas.items():
                if len(out) >= max_chunks:
                    break
                if not isinstance(sdef, dict):
                    continue
                props = sdef.get("properties") if isinstance(sdef.get("properties"), dict) else {}
                req_set = set(sdef.get("required") or []) if isinstance(sdef.get("required"), list) else set()
                lines = [f"## Schema `{sname}`"]
                if sdef.get("description"):
                    lines.append(str(sdef["description"]).strip()[:800])
                if props:
                    lines.append("| Field | Required | Type | Description |")
                    lines.append("| --- | --- | --- | --- |")
                    for fk, fv in list(props.items())[:60]:
                        ftype = _schema_type_hint(fv)
                        fdesc = str((fv or {}).get("description") or "").replace("|", "\\|").replace("\n", " ")[:180] if isinstance(fv, dict) else ""
                        lines.append(f"| `{fk}` | {'yes' if fk in req_set else 'no'} | `{ftype}` | {fdesc} |")
                out.append(
                    {
                        "source_label": source_label,
                        "section_key": str(sname)[:200],
                        "title": f"Schema {sname}"[:240],
                        "content": "\n".join(lines)[:CHUNK_TARGET_MAX_CHARS],
                    }
                )
        return out

    # 2. Method / Type JSON schemas (`methods` / `types`)
    if isinstance(doc.get("methods"), dict) or isinstance(doc.get("types"), dict):
        for group_key in ("methods", "types"):
            group = doc.get(group_key)
            if not isinstance(group, dict):
                continue
            for item_name, item_def in group.items():
                if len(out) >= max_chunks:
                    return out
                if not isinstance(item_def, dict):
                    continue
                lines = [f"## {item_name}"]
                desc = item_def.get("description")
                if isinstance(desc, list):
                    lines.append(" ".join(str(x) for x in desc))
                elif isinstance(desc, str) and desc.strip():
                    lines.append(desc.strip())
                fields = item_def.get("fields") or item_def.get("parameters")
                if isinstance(fields, list) and fields:
                    lines.append("| Field | Type | Required | Description |")
                    lines.append("| --- | --- | --- | --- |")
                    for f in fields[:60]:
                        if not isinstance(f, dict):
                            continue
                        fname = str(f.get("name") or "")
                        ftypes = f.get("types") or f.get("type") or ""
                        if isinstance(ftypes, list):
                            ftypes = " / ".join(str(x) for x in ftypes)
                        freq = "yes" if f.get("required") else "no"
                        fdesc = str(f.get("description") or "").replace("|", "\\|").replace("\n", " ")[:220]
                        lines.append(f"| `{fname}` | `{ftypes}` | {freq} | {fdesc} |")
                out.append(
                    {
                        "source_label": source_label,
                        "section_key": str(item_name)[:200],
                        "title": str(item_name)[:240],
                        "content": "\n".join(lines)[:CHUNK_TARGET_MAX_CHARS],
                    }
                )
        return out

    # 3. Generic JSON object fallback
    for key, val in list(doc.items())[:200]:
        if len(out) >= max_chunks:
            break
        rendered = json.dumps(val, ensure_ascii=False, indent=2)
        for ch in _split_long_section_text(
            f"## {key}\n\n```json\n{rendered}\n```",
            title=str(key)[:240],
            section_key=str(key)[:200],
            source_label=source_label,
        ):
            out.append(ch)
            if len(out) >= max_chunks:
                return out
    return out


def parse_document_payload_to_chunks(
    payload_bytes: bytes,
    *,
    content_type: str = "",
    source_url: str = "",
    max_chunks: int = MAX_CHUNKS_PER_AGENT,
) -> list[dict[str, Any]]:
    """Auto-detect JSON/OpenAPI, HTML, or Markdown/text and convert to chunks."""
    try:
        text = payload_bytes.decode("utf-8")
    except UnicodeDecodeError:
        text = payload_bytes.decode("utf-8", errors="replace")
    stripped = text.lstrip()
    ctype = (content_type or "").lower()
    parts = urlsplit(source_url)
    host_path = f"{parts.hostname or ''}{parts.path or ''}".strip("/") or "url"
    source_label = host_path[:140]
    lower_path = (parts.path or "").lower()

    if (
        "application/json" in ctype
        or lower_path.endswith(".json")
        or (stripped.startswith("{") and ('"paths"' in stripped[:4000] or '"methods"' in stripped[:4000] or '"openapi"' in stripped[:1000] or '"swagger"' in stripped[:1000]))
    ):
        json_chunks = parse_openapi_or_json_to_doc_chunks(
            text, source_label=source_label, max_chunks=max_chunks
        )
        if json_chunks:
            return json_chunks

    if (
        "text/html" in ctype
        or "application/xhtml" in ctype
        or lower_path.endswith((".html", ".htm"))
        or stripped.lower().startswith(("<!doctype html", "<html"))
    ):
        return parse_html_to_doc_chunks(
            text,
            source_label=source_label,
            default_title=source_label,
            max_chunks=max_chunks,
        )

    return parse_markdown_to_doc_chunks(
        text,
        source_label=source_label,
        default_title=source_label,
        max_chunks=max_chunks,
    )


async def sync_agent_docs(
    agent_id: str,
    *,
    owner_id: str,
    is_admin: bool = False,
    fetch_remote: bool = True,
) -> dict[str, Any]:
    """Index agent's `manual_docs_md` and (optionally) fetch & index all `doc_urls` via global proxy/Xray.

    Preserves previously downloaded remote URL chunks if ALL remote URL fetches fail.
    """
    agent = await database.get_hub_agent(agent_id, owner_id=owner_id)
    if not agent:
        raise ValueError("Контекстный агент не найден.")

    manual_chunks = parse_markdown_to_doc_chunks(
        agent.get("manual_docs_md") or "",
        source_label="manual",
        default_title=agent.get("name") or "Справочник",
        max_chunks=MAX_CHUNKS_PER_AGENT,
    )
    doc_urls = list(agent.get("doc_urls") or [])

    if not fetch_remote or not doc_urls:
        now = database.utc_now_iso()
        cnt = await database.replace_hub_agent_doc_chunks(
            agent_id,
            manual_chunks[:MAX_CHUNKS_PER_AGENT],
            preserve_remote_chunks=not fetch_remote,
            last_synced_at=now if not doc_urls else None,
            last_sync_error="" if not doc_urls else None,
        )
        updated = await database.get_hub_agent(agent_id, owner_id=owner_id)
        return {
            "agent": updated,
            "chunks_count": cnt,
            "fetched_urls": 0,
            "failed_urls": [],
            "preserved_existing_remote": False,
        }

    try:
        proxy_url = await proxy_router.ensure_proxy_for_context("global")
    except Exception as exc:
        logger.warning("agents_service: global proxy unavailable for sync (%s), trying direct", exc)
        proxy_url = None

    remote_chunks: list[dict[str, Any]] = []
    fetched_ok = 0
    errors: list[str] = []
    budget = max(0, MAX_CHUNKS_PER_AGENT - len(manual_chunks))

    for u in doc_urls:
        if budget <= 0:
            break
        try:
            raw_bytes, ctype, final_url = await asyncio.to_thread(
                _fetch_url_bytes_sync,
                u,
                proxy_url=proxy_url,
                is_admin=is_admin,
            )
            parsed = parse_document_payload_to_chunks(
                raw_bytes,
                content_type=ctype,
                source_url=final_url,
                max_chunks=budget,
            )
            if parsed:
                remote_chunks.extend(parsed[:budget])
                budget -= len(parsed[:budget])
                fetched_ok += 1
            else:
                errors.append(f"{u}: пустой документ")
        except Exception as exc:
            errors.append(f"{u}: {exc}")

    now = database.utc_now_iso()
    err_summary = "; ".join(errors)[:800] if errors else ""

    if fetched_ok == 0 and errors:
        # Protect previously indexed URL chunks from being wiped on network/502 outage!
        cnt = await database.replace_hub_agent_doc_chunks(
            agent_id,
            manual_chunks[:MAX_CHUNKS_PER_AGENT],
            preserve_remote_chunks=True,
            last_sync_error=err_summary,
        )
        updated = await database.get_hub_agent(agent_id, owner_id=owner_id)
        return {
            "agent": updated,
            "chunks_count": cnt,
            "fetched_urls": 0,
            "failed_urls": errors,
            "preserved_existing_remote": True,
        }

    combined = (manual_chunks + remote_chunks)[:MAX_CHUNKS_PER_AGENT]
    cnt = await database.replace_hub_agent_doc_chunks(
        agent_id,
        combined,
        preserve_remote_chunks=False,
        last_synced_at=now,
        last_sync_error=err_summary,
    )
    updated = await database.get_hub_agent(agent_id, owner_id=owner_id)
    return {
        "agent": updated,
        "chunks_count": cnt,
        "fetched_urls": fetched_ok,
        "failed_urls": errors,
        "preserved_existing_remote": False,
    }


# ---------------------------------------------------------------------------
# 5. Compact Active Agents Prompt Passport (Zero Overhead When Empty)
# ---------------------------------------------------------------------------


def build_active_agents_prompt_block(active_agents: Optional[list[dict[str, Any]]]) -> str:
    """Build compact `<ACTIVE_CONTEXT_AGENTS>` prompt block. Returns `""` when empty (0 tokens)."""
    if not active_agents:
        return ""
    lines: list[str] = ["<ACTIVE_CONTEXT_AGENTS>"]
    has_any_mcp = False
    for ag in active_agents:
        if not isinstance(ag, dict):
            continue
        aid = str(ag.get("id") or "").strip()
        name = str(ag.get("name") or aid).strip()
        icon = str(ag.get("icon") or "🧩").strip()
        chunks_cnt = int(ag.get("docs_chunks_count") or 0)
        has_mcp = bool(ag.get("has_external_mcp") or (str(ag.get("mcp_mode") or "none") != "none"))
        if has_mcp:
            has_any_mcp = True
        sys_p = str(ag.get("system_prompt") or "").strip()
        meta_parts = [f"id={aid}", f"docs_chunks={chunks_cnt}"]
        if has_mcp:
            meta_parts.append("has_external_mcp=true")
        lines.append(f"- {icon} **{name}** ({', '.join(meta_parts)})")
        if sys_p:
            lines.append(f"  Правила эксперта: {sys_p}")
    lines.append("")
    instr = (
        "Инструкция: перед написанием кода или вызовом API проверяй актуальные методы, параметры и ограничения "
        "через инструменты `hub_agents`: `agent_docs_search`, `agent_docs_read` и `agent_docs_list_sections`"
    )
    if has_any_mcp:
        instr += " (а для агентов с `has_external_mcp=true` — также `agent_mcp_call`)"
    instr += "."
    lines.append(instr)
    lines.append("</ACTIVE_CONTEXT_AGENTS>")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# 6. External MCP Client (`http` Streamable HTTP via Proxy + Admin-Only `stdio`)
# ---------------------------------------------------------------------------


def _parse_http_mcp_body(raw_bytes: bytes, content_type: str) -> Optional[dict[str, Any]]:
    text = raw_bytes.decode("utf-8", errors="replace").strip()
    if not text:
        return None
    if "text/event-stream" in (content_type or "").lower() or text.startswith("event:") or text.startswith("data:"):
        last_json: Optional[dict[str, Any]] = None
        for ln in text.splitlines():
            if ln.startswith("data:"):
                payload = ln[5:].strip()
                if not payload or payload == "[DONE]":
                    continue
                try:
                    obj = json.loads(payload)
                    if isinstance(obj, dict):
                        last_json = obj
                except Exception:
                    continue
        return last_json
    try:
        parsed = json.loads(text)
        return parsed if isinstance(parsed, dict) else {"result": parsed}
    except Exception:
        return {"raw_text": text[:4000]}


def _http_mcp_post_sync(
    url: str,
    payload: dict[str, Any],
    *,
    headers: dict[str, str],
    proxy_url: Optional[str],
    is_admin: bool,
    session_id: str = "",
) -> tuple[Optional[dict[str, Any]], str]:
    validate_agent_url_security(url, is_admin=is_admin, resolve_dns=True)
    opener = proxy_router.build_urllib_proxy_opener(proxy_url)
    opener.handlers = [
        h for h in opener.handlers if not isinstance(h, urllib.request.HTTPRedirectHandler)
    ]
    opener.add_handler(_SafeAgentRedirectHandler(is_admin=is_admin))

    req_headers = {
        "Content-Type": "application/json",
        "Accept": "application/json, text/event-stream",
        "User-Agent": "ZeroHub-AgentsMCP/1.0",
    }
    for k, v in (headers or {}).items():
        ck = str(k or "").strip()
        if ck and "\r" not in ck and "\n" not in ck:
            req_headers[ck] = str(v or "").replace("\r", "").replace("\n", "")
    if session_id:
        req_headers["Mcp-Session-Id"] = session_id

    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body, method="POST", headers=req_headers)
    with opener.open(req, timeout=EXTERNAL_MCP_TIMEOUT_SEC) as resp:
        new_sid = str(resp.headers.get("Mcp-Session-Id") or resp.headers.get("mcp-session-id") or session_id or "").strip()
        ctype = str(resp.headers.get("Content-Type") or "")
        raw = resp.read(MAX_EXTERNAL_MCP_RESPONSE_BYTES + 1)
        if len(raw) > MAX_EXTERNAL_MCP_RESPONSE_BYTES:
            raise ValueError("Ответ внешнего MCP-сервера превышает лимит 2 МБ.")
        return (_parse_http_mcp_body(raw, ctype), new_sid)


async def _call_external_http_mcp(
    cfg: dict[str, Any],
    *,
    action: str,
    tool_name: str = "",
    arguments: Optional[dict[str, Any]] = None,
    is_admin: bool = False,
) -> dict[str, Any]:
    url = str(cfg.get("url") or "").strip()
    if not url:
        raise ValueError("URL внешнего HTTP MCP-сервера не настроен.")
    headers = cfg.get("headers") if isinstance(cfg.get("headers"), dict) else {}
    validate_agent_url_security(url, is_admin=is_admin, resolve_dns=True)
    try:
        proxy_url = await proxy_router.ensure_proxy_for_context("global")
    except Exception:
        proxy_url = None

    # 1. Initialize handshake (captures Mcp-Session-Id if server uses sessions)
    init_req = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": MCP_PROTOCOL_VERSION,
            "capabilities": {},
            "clientInfo": {"name": "ZeroHub", "version": "186.0.0"},
        },
    }
    session_id = ""
    try:
        _, session_id = await asyncio.to_thread(
            _http_mcp_post_sync,
            url,
            init_req,
            headers=headers,
            proxy_url=proxy_url,
            is_admin=is_admin,
        )
        try:
            await asyncio.to_thread(
                _http_mcp_post_sync,
                url,
                {"jsonrpc": "2.0", "method": "notifications/initialized"},
                headers=headers,
                proxy_url=proxy_url,
                is_admin=is_admin,
                session_id=session_id,
            )
        except Exception:
            pass
    except Exception:
        # Some stateless JSON-RPC MCP endpoints accept direct tools/list or tools/call without initialize
        session_id = ""

    if action == "list_tools":
        rpc_req = {"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}}
    elif action == "call_tool":
        if not str(tool_name or "").strip():
            raise ValueError("Укажите `tool_name` для action='call_tool'.")
        rpc_req = {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {
                "name": str(tool_name).strip(),
                "arguments": arguments if isinstance(arguments, dict) else {},
            },
        }
    else:
        raise ValueError(f"Неизвестное действие '{action}' (допустимо: list_tools, call_tool).")

    resp_obj, _ = await asyncio.to_thread(
        _http_mcp_post_sync,
        url,
        rpc_req,
        headers=headers,
        proxy_url=proxy_url,
        is_admin=is_admin,
        session_id=session_id,
    )
    if not isinstance(resp_obj, dict):
        raise ValueError("Внешний HTTP MCP-сервер вернул пустой ответ.")
    if "error" in resp_obj and resp_obj["error"]:
        err = resp_obj["error"]
        msg = err.get("message") if isinstance(err, dict) else str(err)
        raise ValueError(f"Ошибка внешнего MCP: {msg}")
    return resp_obj.get("result") if isinstance(resp_obj.get("result"), dict) else resp_obj


async def _call_external_stdio_mcp(
    cfg: dict[str, Any],
    *,
    action: str,
    tool_name: str = "",
    arguments: Optional[dict[str, Any]] = None,
    is_admin: bool = False,
) -> dict[str, Any]:
    if not is_admin:
        raise PermissionError("Запуск stdio MCP-серверов разрешён строго администратору.")
    cmd = str(cfg.get("command") or "").strip()
    if not cmd:
        raise ValueError("Не указана команда `command` для stdio MCP-сервера.")
    args = [str(a) for a in (cfg.get("args") or [])]
    extra_env = cfg.get("env") if isinstance(cfg.get("env"), dict) else {}

    env = dict(os.environ)
    try:
        proxy_url = await proxy_router.ensure_proxy_for_context("global")
    except Exception:
        proxy_url = None
    proxy_router.apply_proxy_to_subprocess_env(env, proxy_url, include_npm=True)
    for k, v in extra_env.items():
        ck = str(k or "").strip()
        if ck:
            env[ck] = str(v or "")

    proc = await asyncio.create_subprocess_exec(
        cmd,
        *args,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        env=env,
        **config.subprocess_hidden_kwargs(),
    )

    async def _send(msg: dict[str, Any]) -> None:
        assert proc.stdin is not None
        line = (json.dumps(msg, ensure_ascii=False) + "\n").encode("utf-8")
        proc.stdin.write(line)
        await proc.stdin.drain()

    async def _read_for_id(target_id: int) -> dict[str, Any]:
        assert proc.stdout is not None
        while True:
            raw_line = await asyncio.wait_for(proc.stdout.readline(), timeout=EXTERNAL_MCP_TIMEOUT_SEC)
            if not raw_line:
                stderr_txt = ""
                if proc.stderr:
                    stderr_txt = (await proc.stderr.read(2048)).decode("utf-8", errors="replace").strip()
                raise ValueError(f"stdio MCP-процесс завершился без ответа. {stderr_txt}".strip())
            line_str = raw_line.decode("utf-8", errors="replace").strip()
            if not line_str or not line_str.startswith("{"):
                continue
            try:
                obj = json.loads(line_str)
            except Exception:
                continue
            if isinstance(obj, dict) and obj.get("id") == target_id:
                return obj

    try:
        await _send(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "capabilities": {},
                    "clientInfo": {"name": "ZeroHub", "version": "186.0.0"},
                },
            }
        )
        await _read_for_id(1)
        await _send({"jsonrpc": "2.0", "method": "notifications/initialized"})

        if action == "list_tools":
            await _send({"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}})
        elif action == "call_tool":
            if not str(tool_name or "").strip():
                raise ValueError("Укажите `tool_name` для action='call_tool'.")
            await _send(
                {
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {
                        "name": str(tool_name).strip(),
                        "arguments": arguments if isinstance(arguments, dict) else {},
                    },
                }
            )
        else:
            raise ValueError(f"Неизвестное действие '{action}' (допустимо: list_tools, call_tool).")

        resp = await _read_for_id(2)
        if "error" in resp and resp["error"]:
            err = resp["error"]
            msg = err.get("message") if isinstance(err, dict) else str(err)
            raise ValueError(f"Ошибка stdio MCP: {msg}")
        return resp.get("result") if isinstance(resp.get("result"), dict) else resp
    finally:
        try:
            if proc.returncode is None:
                proc.terminate()
                try:
                    await asyncio.wait_for(proc.wait(), timeout=2.0)
                except asyncio.TimeoutError:
                    proc.kill()
        except Exception:
            pass


# ---------------------------------------------------------------------------
# 7. Tool Execution Engine (Shared by Loopback MCP Server & OpenRouter Engine)
# ---------------------------------------------------------------------------


def _resolve_target_agent_ids(
    active_agent_ids: list[str],
    requested_agent_id: str = "",
) -> list[str]:
    clean_active = [str(x).strip() for x in (active_agent_ids or []) if str(x).strip()]
    if not clean_active:
        raise PermissionError("В этом диалоге не подключён ни один контекстный агент.")
    req = str(requested_agent_id or "").strip()
    if not req:
        return clean_active
    if req not in clean_active:
        raise PermissionError(
            f"Агент '{req}' не подключён в этом диалоге (доступны: {', '.join(clean_active)})."
        )
    return [req]


async def execute_agent_tool(
    tool_name: str,
    args: dict[str, Any],
    *,
    user: dict[str, Any],
    active_agent_ids: list[str],
) -> str:
    """Execute one of the 4 `hub_agents` tools strictly scoped to `active_agent_ids` of `user`."""
    uid = str((user or {}).get("id") or "").strip()
    is_admin = str((user or {}).get("role") or "").strip().lower() == "admin"
    if not uid:
        raise PermissionError("Некорректный пользователь для вызова hub_agents.")

    # Verify ownership of all active_agent_ids against DB
    owned_agents = await database.get_hub_agents_by_ids(active_agent_ids, owner_id=uid)
    owned_ids = [a["id"] for a in owned_agents]
    if not owned_ids:
        raise PermissionError("В этом диалоге не подключён ни один доступный контекстный агент.")

    t = str(tool_name or "").strip()

    if t == "agent_docs_search":
        query = str(args.get("query") or "").strip()
        if not query:
            raise ValueError("Передайте непустой поисковый запрос `query`.")
        target_ids = _resolve_target_agent_ids(owned_ids, str(args.get("agent_id") or ""))
        limit = max(1, min(15, int(args.get("limit") or 6)))
        hits = await database.search_hub_agent_doc_chunks(target_ids, query, limit=limit)
        if not hits:
            return f"По запросу `{query}` ничего не найдено в базе активных агентов."
        lines = [f"Найдено разделов: {len(hits)} (используй `agent_docs_read(chunk_id=...)` для полного текста):"]
        for h in hits:
            lines.append(
                f"\n### [{h['chunk_id']}] {h['title']} "
                f"(agent: `{h['agent_name']}` / `{h['agent_id']}`, section: `{h['section_key']}`, source: `{h['source_label']}`)\n"
                f"{h['snippet']}"
            )
        return "\n".join(lines)

    if t == "agent_docs_read":
        chunk_id = int(args.get("chunk_id") or 0)
        section_key = str(args.get("section_key") or "").strip()
        if chunk_id <= 0 and not section_key:
            raise ValueError("Укажите `chunk_id` или `section_key` для чтения раздела.")
        target_ids = _resolve_target_agent_ids(owned_ids, str(args.get("agent_id") or ""))
        chunk = await database.get_hub_agent_doc_chunk(
            target_ids, chunk_id=chunk_id, section_key=section_key
        )
        if not chunk:
            raise ValueError("Указанный раздел не найден среди активных агентов этого диалога.")
        nav_parts = []
        if chunk.get("prev_chunk_id"):
            nav_parts.append(f"prev_chunk_id={chunk['prev_chunk_id']}")
        if chunk.get("next_chunk_id"):
            nav_parts.append(f"next_chunk_id={chunk['next_chunk_id']}")
        nav_line = f"\nНавигация: {', '.join(nav_parts)}" if nav_parts else ""
        return (
            f"# {chunk['title']}\n"
            f"chunk_id={chunk['chunk_id']} | agent={chunk['agent_name']} ({chunk['agent_id']}) | "
            f"section_key={chunk['section_key']} | source={chunk['source_label']}{nav_line}\n\n"
            f"{chunk['content']}"
        )

    if t == "agent_docs_list_sections":
        target_ids = _resolve_target_agent_ids(owned_ids, str(args.get("agent_id") or ""))
        filter_q = str(args.get("filter_query") or "").strip()
        limit = max(1, min(200, int(args.get("limit") or 80)))
        items = await database.list_hub_agent_doc_sections(
            target_ids, filter_query=filter_q, limit=limit
        )
        if not items:
            return "Индексированные разделы у активных агентов не найдены."
        lines = [f"Доступно разделов ({len(items)}):"]
        for it in items:
            lines.append(
                f"- `chunk_id={it['chunk_id']}` | `{it['section_key']}` — {it['title']} "
                f"({it['agent_name']}, {it['source_label']}, {it['char_len']} симв.)"
            )
        return "\n".join(lines)

    if t == "agent_mcp_call":
        req_aid = str(args.get("agent_id") or "").strip()
        if not req_aid:
            # If exactly one active agent has external MCP, pick it automatically
            mcp_candidates = [a for a in owned_agents if a.get("has_external_mcp")]
            if len(mcp_candidates) == 1:
                req_aid = mcp_candidates[0]["id"]
            else:
                raise ValueError("Укажите `agent_id` активного агента с внешним MCP.")
        _resolve_target_agent_ids(owned_ids, req_aid)
        full_agent = await database.get_hub_agent(
            req_aid, owner_id=uid, include_secret_config=True
        )
        if not full_agent:
            raise PermissionError("Агент недоступен.")
        mode = str(full_agent.get("mcp_mode") or "none").strip().lower()
        cfg = full_agent.get("mcp_config") if isinstance(full_agent.get("mcp_config"), dict) else {}
        if mode == "none" or not cfg:
            raise ValueError(f"У агента «{full_agent['name']}» не настроен внешний MCP-сервер.")
        action = str(args.get("action") or "list_tools").strip().lower()
        ext_tool = str(args.get("tool_name") or "").strip()
        ext_args = args.get("arguments") if isinstance(args.get("arguments"), dict) else {}
        if mode == "http":
            res = await _call_external_http_mcp(
                cfg, action=action, tool_name=ext_tool, arguments=ext_args, is_admin=is_admin
            )
        elif mode == "stdio":
            res = await _call_external_stdio_mcp(
                cfg, action=action, tool_name=ext_tool, arguments=ext_args, is_admin=is_admin
            )
        else:
            raise ValueError(f"Неподдерживаемый режим MCP: {mode}")
        rendered = json.dumps(res, ensure_ascii=False, indent=2)
        if len(rendered) > 32_000:
            rendered = rendered[:32_000] + "\n...[обрезано]"
        return rendered

    raise ValueError(f"Неизвестный инструмент hub_agents: {t}")


# ---------------------------------------------------------------------------
# 8. HMAC-SHA256 Token, Active Run Resolution, CLI Sync & Loopback MCP HTTP
# ---------------------------------------------------------------------------


def _compute_agents_mcp_signature(user_id: str, session_version: int, chat_id: str) -> str:
    msg = f"agents-mcp:v1:{user_id}:{int(session_version)}:{chat_id}".encode("utf-8")
    return hmac.new(config.HUB_SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def build_agents_mcp_token(user_id: str, session_version: int, chat_id: str) -> str:
    clean_uid = (user_id or "").strip()
    clean_cid = (chat_id or "").strip()
    sv_int = int(session_version or 0)
    if not clean_uid or not clean_cid or sv_int < 1:
        raise ValueError("user_id, chat_id и положительный session_version обязательны для токена hub_agents")
    payload_json = json.dumps(
        [clean_uid, sv_int, clean_cid], separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    claim_b64 = base64.urlsafe_b64encode(payload_json).decode("ascii").rstrip("=")
    sig = _compute_agents_mcp_signature(clean_uid, sv_int, clean_cid)
    return f"{claim_b64}.{sig}"


def verify_agents_mcp_token(token: str) -> Optional[tuple[str, int, str]]:
    """Verify HMAC-SHA256 signature and return `(user_id, session_version, chat_id)`."""
    raw = (token or "").strip()
    if "." not in raw or len(raw) > 512:
        return None
    claim_b64, candidate_sig = raw.split(".", 1)
    if not claim_b64 or len(candidate_sig) != 64:
        return None
    pad = "=" * ((4 - len(claim_b64) % 4) % 4)
    try:
        decoded_bytes = base64.urlsafe_b64decode((claim_b64 + pad).encode("ascii"))
        arr = json.loads(decoded_bytes.decode("utf-8"))
    except Exception:
        return None
    if not isinstance(arr, list) or len(arr) != 3:
        return None
    user_id = str(arr[0] or "").strip()
    chat_id = str(arr[2] or "").strip()
    try:
        sv_int = int(arr[1])
    except (TypeError, ValueError):
        return None
    if not user_id or not chat_id or sv_int < 1:
        return None
    expected_sig = _compute_agents_mcp_signature(user_id, sv_int, chat_id)
    if not hmac.compare_digest(expected_sig, candidate_sig):
        return None
    return (user_id, sv_int, chat_id)


def build_local_agents_mcp_url(
    user_id: str,
    session_version: int,
    chat_id: str = USER_SCOPED_AGENTS_CHAT_ID,
) -> str:
    token = build_agents_mcp_token(user_id, session_version, chat_id)
    return f"http://127.0.0.1:{config.HUB_PORT}/mcp/agents/{token}"


async def _authenticate_agents_user_from_token(
    mcp_token: str,
) -> Optional[tuple[dict[str, Any], str]]:
    parsed = verify_agents_mcp_token(mcp_token)
    if not parsed:
        return None
    user_id, token_sv, chat_id = parsed
    user = await database.get_user_by_id(user_id)
    if not user:
        return None
    if not bool(user.get("is_active", True)):
        return None
    if int(user.get("session_version") or 1) != token_sv:
        return None
    return (user, chat_id)


@dataclass
class ResolvedAgentsRun:
    user: dict[str, Any]
    chat_id: str
    run_state: ActiveRun
    active_agent_ids: list[str]


async def resolve_active_agents_run(
    user: dict[str, Any],
    token_chat_id: str,
) -> ResolvedAgentsRun:
    """Resolve active run in `ACTIVE_RUNS` and return strictly its bound `active_agent_ids`."""
    clean_cid = str(token_chat_id or "").strip()
    uid = str((user or {}).get("id") or "").strip()
    if not clean_cid or not uid:
        raise PermissionError("Некорректный контекст сессии hub_agents.")

    if clean_cid != USER_SCOPED_AGENTS_CHAT_ID:
        run = ACTIVE_RUNS.get(clean_cid)
        if run is None or run.cancelled:
            raise PermissionError("Нет активного хода для этого диалога в ACTIVE_RUNS.")
        if str(run.user_id or "").strip() != uid:
            raise PermissionError("Активный ход принадлежит другому пользователю.")
        effective_cid = clean_cid
    else:
        candidates = [
            r
            for r in list(ACTIVE_RUNS.values())
            if not r.cancelled
            and str(r.user_id or "").strip() == uid
            and str(getattr(r, "engine", "") or "").strip().lower() not in ("claude_code", "codex", "openrouter")
        ]
        if not candidates:
            raise PermissionError("Нет активного хода Antigravity CLI для этого пользователя в ACTIVE_RUNS.")
        # Prefer runs that explicitly have active agents attached
        with_agents = [r for r in candidates if list(getattr(r, "active_agent_ids", []) or [])]
        pool = with_agents or candidates
        if len(pool) == 1:
            run = pool[0]
        else:
            run = max(
                pool,
                key=lambda r: float(getattr(r, "started_ts", getattr(r, "started_at", 0.0)) or 0.0),
            )
        effective_cid = str(run.chat_id or "").strip()
        if not effective_cid:
            raise PermissionError("Не удалось определить chat_id активного хода.")

    active_ids = [
        str(x).strip()
        for x in (getattr(run, "active_agent_ids", None) or [])
        if str(x).strip()
    ]
    if not active_ids:
        raise PermissionError("В текущем ходе не подключён ни один контекстный агент.")

    return ResolvedAgentsRun(
        user=user,
        chat_id=effective_cid,
        run_state=run,
        active_agent_ids=active_ids,
    )


def build_agents_mcp_tools_schema(*, include_external_mcp: bool = True) -> list[dict[str, Any]]:
    tools: list[dict[str, Any]] = [
        {
            "name": "agent_docs_search",
            "description": (
                "Полнотекстовый поиск FTS5 по базе знаний и документации активных контекстных агентов "
                "текущего чата. Возвращает `chunk_id`, `agent_id`, `section_key`, `title` и сниппет."
            ),
            "annotations": {
                "title": "Поиск по документации агентов",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {
                        "type": "string",
                        "description": "Поисковый запрос (имя метода, эндпоинт, заголовок подписи, параметр).",
                    },
                    "agent_id": {
                        "type": "string",
                        "description": "Необязательный фильтр по конкретному `agent_id` из `<ACTIVE_CONTEXT_AGENTS>`.",
                        "default": "",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Количество результатов (1..15, по умолчанию 6).",
                        "default": 6,
                    },
                },
                "required": ["query"],
            },
        },
        {
            "name": "agent_docs_read",
            "description": (
                "Прочитать полный текст выбранного раздела документации (включая Markdown-таблицы параметров) "
                "по `chunk_id` или `section_key`, с подсказками `prev_chunk_id` / `next_chunk_id`."
            ),
            "annotations": {
                "title": "Чтение раздела документации агента",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "chunk_id": {
                        "type": "integer",
                        "description": "Идентификатор чанка из `agent_docs_search` или `agent_docs_list_sections`.",
                        "default": 0,
                    },
                    "section_key": {
                        "type": "string",
                        "description": "Ключ раздела/метода (например `sendMessage`, `POST /v5/order/create`).",
                        "default": "",
                    },
                    "agent_id": {
                        "type": "string",
                        "description": "Необязательный фильтр по конкретному `agent_id`.",
                        "default": "",
                    },
                },
            },
        },
        {
            "name": "agent_docs_list_sections",
            "description": (
                "Получить оглавление доступных разделов/эндпоинтов индексированной документации "
                "активных контекстных агентов текущего чата."
            ),
            "annotations": {
                "title": "Оглавление документации агентов",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "agent_id": {
                        "type": "string",
                        "description": "Необязательный фильтр по `agent_id`.",
                        "default": "",
                    },
                    "filter_query": {
                        "type": "string",
                        "description": "Необязательная подстрока для фильтрации заголовков/эндпоинтов.",
                        "default": "",
                    },
                    "limit": {
                        "type": "integer",
                        "description": "Максимум строк оглавления (1..200, по умолчанию 80).",
                        "default": 80,
                    },
                },
            },
        },
    ]
    if include_external_mcp:
        tools.append(
            {
                "name": "agent_mcp_call",
                "description": (
                    "Вызвать внешний HTTP или (для админа) stdio MCP-сервер, привязанный к активному "
                    "контекстному агенту (например, Context7 Live Docs)."
                ),
                "annotations": {
                    "title": "Вызов внешнего MCP агента",
                    "readOnlyHint": False,
                    "destructiveHint": False,
                    "idempotentHint": False,
                    "openWorldHint": True,
                },
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "agent_id": {
                            "type": "string",
                            "description": "ID активного агента с `has_external_mcp=true`.",
                        },
                        "action": {
                            "type": "string",
                            "enum": ["list_tools", "call_tool"],
                            "description": "Действие: `list_tools` (список инструментов) или `call_tool` (вызов).",
                            "default": "list_tools",
                        },
                        "tool_name": {
                            "type": "string",
                            "description": "Имя инструмента внешнего MCP-сервера (для `action='call_tool'`).",
                            "default": "",
                        },
                        "arguments": {
                            "type": "object",
                            "description": "JSON-аргументы для вызываемого инструмента.",
                            "default": {},
                        },
                    },
                    "required": ["agent_id"],
                },
            }
        )
    return tools


def _atomic_write_text(path: Path, text: str) -> None:
    config._atomic_sync_text_file(path, text)


def _sync_agents_mcp_config_file(cfg_file: Path, *, server_url: str) -> None:
    existing_root: dict[str, Any] = {}
    if cfg_file.exists():
        try:
            loaded = json.loads(cfg_file.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                existing_root = loaded
        except Exception:
            existing_root = {}

    servers = existing_root.get("mcpServers")
    servers = dict(servers) if isinstance(servers, dict) else {}
    servers[MCP_AGENTS_SERVER_NAME] = {"url": server_url}
    existing_root["mcpServers"] = servers
    rendered = json.dumps(existing_root, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_text(cfg_file, rendered)


def sync_user_agents_cli_files(user: dict[str, Any]) -> None:
    """Idempotently register `hub_agents` in `mcp_config.json`, lazy schemas (`mcp/hub_agents/`) and `context-agents/SKILL.md`."""
    uid = str((user or {}).get("id") or "").strip()
    if not uid:
        return
    sv = max(1, int((user or {}).get("session_version") or 1))
    local_url = build_local_agents_mcp_url(uid, sv, USER_SCOPED_AGENTS_CHAT_ID)

    home_dir = config.ensure_user_cli_home(uid)
    mcp_cfg = home_dir / ".gemini" / "config" / "mcp_config.json"
    _sync_agents_mcp_config_file(mcp_cfg, server_url=local_url)

    tools = build_agents_mcp_tools_schema(include_external_mcp=True)
    schema_dirs: list[Path] = []
    seen_resolved: set[Path] = set()
    for base_cli_data in (
        config.AGY_CLI_DATA_DIR,
        home_dir / ".gemini" / "antigravity-cli",
    ):
        if base_cli_data is None:
            continue
        cand_parent = Path(base_cli_data) / "mcp"
        try:
            res_parent = cand_parent.resolve()
        except OSError:
            continue
        if res_parent in seen_resolved:
            continue
        seen_resolved.add(res_parent)
        schema_dirs.append(res_parent / MCP_AGENTS_SERVER_NAME)

    for sdir in schema_dirs:
        try:
            sdir.mkdir(parents=True, exist_ok=True)
            for tool in tools:
                tname = str(tool["name"])
                lazy_doc = {
                    "name": tname,
                    "description": tool["description"],
                    "parameters": tool["inputSchema"],
                }
                _atomic_write_text(
                    sdir / f"{tname}.json",
                    json.dumps(lazy_doc, ensure_ascii=False),
                )
            _atomic_write_text(sdir / "instructions.md", _HUB_AGENTS_INSTRUCTIONS_MD)
        except OSError:
            continue

    skill_targets = (
        home_dir / ".gemini" / "config" / "skills" / "context-agents" / "SKILL.md",
        home_dir / ".agents" / "skills" / "context-agents" / "SKILL.md",
    )
    for sk_file in skill_targets:
        try:
            _atomic_write_text(sk_file, _CONTEXT_AGENTS_SKILL_MD)
        except OSError:
            continue


async def sync_all_users_agents_cli_files() -> int:
    """Sync `hub_agents` MCP config & lazy schemas for all active users at Hub startup."""
    users = await database.list_users()
    synced = 0
    for u in users:
        if not bool(u.get("is_active", True)):
            continue
        try:
            await asyncio.to_thread(sync_user_agents_cli_files, u)
            synced += 1
        except Exception as exc:
            logger.warning("agents_service: failed CLI sync for user %s: %s", u.get("id"), exc)
    return synced


def _agents_tool_error(req_id: Any, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": f"Ошибка hub_agents: {message}"}],
            "isError": True,
        },
    }


async def _dispatch_agents_jsonrpc_message(
    msg: dict[str, Any],
    user: dict[str, Any],
    token_chat_id: str,
) -> Optional[dict[str, Any]]:
    method = str(msg.get("method") or "").strip()
    has_id = "id" in msg
    req_id = msg.get("id")

    if not has_id or method.startswith("notifications/"):
        return None

    if method == "ping":
        return {"jsonrpc": "2.0", "id": req_id, "result": {}}

    if method == "initialize":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        client_proto = str(params.get("protocolVersion") or "").strip()
        negotiated = client_proto if client_proto in _SUPPORTED_MCP_PROTOCOLS else MCP_PROTOCOL_VERSION
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": negotiated,
                "capabilities": {"tools": {"listChanged": False}},
                "serverInfo": {
                    "name": MCP_AGENTS_SERVER_NAME,
                    "version": "186.0.0",
                },
            },
        }

    if method == "resources/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"resources": []}}

    if method == "prompts/list":
        return {"jsonrpc": "2.0", "id": req_id, "result": {"prompts": []}}

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": build_agents_mcp_tools_schema(include_external_mcp=True)},
        }

    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        tool_name = str(params.get("name") or "").strip()
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}

        if tool_name not in {
            "agent_docs_search",
            "agent_docs_read",
            "agent_docs_list_sections",
            "agent_mcp_call",
        }:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Неизвестный инструмент hub_agents: {tool_name}"},
            }

        try:
            run_ctx = await resolve_active_agents_run(user, token_chat_id)
        except PermissionError as perm_err:
            return _agents_tool_error(req_id, str(perm_err))

        try:
            report = await execute_agent_tool(
                tool_name,
                args,
                user=run_ctx.user,
                active_agent_ids=run_ctx.active_agent_ids,
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": report}],
                    "isError": False,
                },
            }
        except (PermissionError, ValueError) as user_err:
            return _agents_tool_error(req_id, str(user_err))
        except Exception as exc:
            return _agents_tool_error(req_id, f"Внутренняя ошибка hub_agents: {exc}")

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Метод JSON-RPC не поддерживается: {method}"},
    }


async def handle_mcp_agents_http(request: Request, mcp_token: str) -> Response:
    """FastAPI Streamable HTTP MCP handler for `/mcp/agents/{mcp_token}`."""
    if not is_loopback_mcp_request(request):
        return JSONResponse(
            status_code=403,
            content={"error": "Доступ к MCP контекстных агентов разрешён строго с loopback хоста (127.0.0.1 / ::1)."},
        )

    auth_pair = await _authenticate_agents_user_from_token(mcp_token)
    if not auth_pair:
        return JSONResponse(
            status_code=403,
            content={"error": "MCP-токен hub_agents недействителен, отозван или сессия завершена."},
        )
    user, token_chat_id = auth_pair

    qs_chat_id = str(request.query_params.get("chat_id") or "").strip()
    if qs_chat_id and qs_chat_id != token_chat_id:
        return JSONResponse(
            status_code=403,
            content={"error": "Несовпадение chat_id с подписью MCP-токена hub_agents."},
        )

    method = request.method.upper()
    if method == "GET":
        return Response(status_code=405, headers={"Allow": "POST, DELETE"})
    if method == "DELETE":
        return Response(status_code=200)
    if method != "POST":
        return Response(status_code=405, headers={"Allow": "POST, DELETE"})

    try:
        raw_body = await request.body()
        payload = json.loads(raw_body.decode("utf-8")) if raw_body else None
    except Exception:
        return JSONResponse(
            status_code=400,
            content={
                "jsonrpc": "2.0",
                "id": None,
                "error": {"code": -32700, "message": "Некорректный JSON в запросе MCP hub_agents"},
            },
        )

    if isinstance(payload, list):
        if not payload:
            return JSONResponse(
                status_code=400,
                content={
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32600, "message": "Пустой пакет JSON-RPC"},
                },
            )
        responses: list[dict[str, Any]] = []
        for item in payload:
            if isinstance(item, dict):
                resp_item = await _dispatch_agents_jsonrpc_message(item, user, token_chat_id)
                if resp_item is not None:
                    responses.append(resp_item)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(status_code=200, content=responses)

    if isinstance(payload, dict):
        single = await _dispatch_agents_jsonrpc_message(payload, user, token_chat_id)
        if single is None:
            return Response(status_code=202)
        return JSONResponse(status_code=200, content=single)

    return JSONResponse(
        status_code=400,
        content={
            "jsonrpc": "2.0",
            "id": None,
            "error": {"code": -32600, "message": "Ожидался JSON-объект или массив JSON-RPC"},
        },
    )


# ---------------------------------------------------------------------------
# 9. Background Auto-Sync Worker (Scheduled by `main.py` lifespan)
# ---------------------------------------------------------------------------


def _is_agent_due_for_autosync(agent: dict[str, Any], now_dt: datetime) -> bool:
    hours = int(agent.get("auto_sync_hours") or 0)
    if hours <= 0 or not agent.get("doc_urls"):
        return False
    last_s = str(agent.get("last_synced_at") or "").strip()
    if not last_s:
        return True
    try:
        parsed = datetime.fromisoformat(last_s.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        elapsed_sec = (now_dt - parsed).total_seconds()
        return elapsed_sec >= hours * 3600
    except Exception:
        return True


async def run_due_agents_autosync_once() -> int:
    """Check all agents with `auto_sync_hours > 0` and sync those that are due."""
    candidates = await database.list_all_hub_agents_for_autosync()
    if not candidates:
        return 0
    now_dt = datetime.now(timezone.utc)
    synced = 0
    for ag in candidates:
        if not _is_agent_due_for_autosync(ag, now_dt):
            continue
        owner_id = str(ag.get("owner_id") or "").strip()
        if not owner_id:
            continue
        try:
            owner_user = await database.get_user_by_id(owner_id)
            if not owner_user or not bool(owner_user.get("is_active", True)):
                continue
            is_admin = str(owner_user.get("role") or "").strip().lower() == "admin"
            await sync_agent_docs(
                ag["id"],
                owner_id=owner_id,
                is_admin=is_admin,
                fetch_remote=True,
            )
            synced += 1
        except Exception as exc:
            logger.warning("agents_service: autosync failed for %s: %s", ag.get("id"), exc)
    return synced


async def agents_autosync_loop(stop_event: asyncio.Event, *, check_interval_sec: int = 900) -> None:
    """Background loop for periodic documentation updates (`auto_sync_hours > 0`)."""
    # Initial delay so cold startup stays instantaneous
    try:
        await asyncio.wait_for(stop_event.wait(), timeout=60.0)
        return
    except asyncio.TimeoutError:
        pass

    while not stop_event.is_set():
        try:
            await run_due_agents_autosync_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("agents_service: autosync loop tick error: %s", exc)
        try:
            await asyncio.wait_for(stop_event.wait(), timeout=float(max(60, check_interval_sec)))
        except asyncio.TimeoutError:
            continue
