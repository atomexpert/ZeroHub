"""
Native Direct OpenRouter Agent Engine (`openrouter:<vendor/model>[@effort]`) for ZeroHub (v179).

100% Python stdlib (`0` third-party packages, `0% GPU`), outbound HTTP/SSE streaming via
`openrouter_service._build_url_opener` + `proxy_router`, strict per-tab RBAC tool loop
(`export_document`, `read_file`/`list_dir`/`find_by_name`/`grep_search`, `write_file`/`edit_file`,
Docker `sandbox_*` or Host `run_command`/`host_service_ctl`), streaming reasoning (`delta.reasoning`
+ `<think>...</think>`), and strict isolation of direct-agent rules (`agent_rules`) from MCP
`hub_openrouter` rules (`custom_rules`).
"""

from __future__ import annotations

import asyncio
import base64
import json
import mimetypes
import os
import platform
import re
import secrets
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, AsyncIterator, Optional

from . import (
    config,
    database,
    doc_generator,
    host_service_manager,
    openrouter_service,
    proxy_router,
    sandbox_service,
    workspace_mcp,
)
from .agy_engine import (
    ACTIVE_RUNS,
    HUB_FILE_DELIVERY_INSTRUCTION,
    build_project_pulse_block,
    register_chat_turn,
    resolve_project_dir,
)

# ---------------------------------------------------------------------------
# 1. Namespace, Model Spec Parser & Pinned Catalog Projection
# ---------------------------------------------------------------------------

OPENROUTER_MODEL_PREFIX = "openrouter:"
VALID_OPENROUTER_EFFORTS: tuple[str, ...] = ("auto", "low", "medium", "high")
MAX_AGENT_TOOL_ROUNDS = 35
AGENT_TOOL_ROUND_WARN_REMAINING = 3
MAX_READONLY_AGENT_TOOL_ROUNDS = 60
READONLY_TOOL_ROUND_WARN_REMAINING = 5
MAX_AGENT_AUTO_NUDGES = 4

_IDEMPOTENT_READONLY_TOOLS: frozenset[str] = frozenset(
    {
        "read_file",
        "list_dir",
        "find_by_name",
        "grep_search",
        "agent_docs_search",
        "agent_docs_read",
        "agent_docs_list_sections",
    }
)
_STATE_MUTATING_TOOLS: frozenset[str] = frozenset(
    {
        "write_file",
        "edit_file",
        "run_command",
        "host_service_ctl",
        "sandbox_exec",
        "sandbox_service_ctl",
        "sandbox_reset",
    }
)
_KNOWN_TEXTUAL_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "read_file",
        "list_dir",
        "find_by_name",
        "grep_search",
        "write_file",
        "edit_file",
        "export_document",
        "run_command",
        "host_service_ctl",
        "sandbox_exec",
        "sandbox_service_ctl",
        "sandbox_reset",
        "agent_docs_search",
        "agent_docs_read",
        "agent_docs_list_sections",
        "agent_mcp_call",
        "bash",
        "shell",
        "sh",
        "powershell",
        "cmd",
        "execute_command",
        "terminal",
    }
)


def resolve_openrouter_tool_round_budget(access_mode: str) -> tuple[int, int]:
    """
    Return `(max_tool_rounds, warn_remaining)` for the active tab access mode.
    Analytical `read_only` (`• План`) gets an expanded budget (`60 / 5`),
    while `write_files` / `full_access` retain the tighter guardrail (`35 / 3`).
    """
    if str(access_mode or "").strip().lower() == "read_only":
        return (MAX_READONLY_AGENT_TOOL_ROUNDS, READONLY_TOOL_ROUND_WARN_REMAINING)
    return (MAX_AGENT_TOOL_ROUNDS, AGENT_TOOL_ROUND_WARN_REMAINING)


def _resolve_openrouter_round_reasoning_effort(
    base_effort: str,
    *,
    use_reasoning: bool,
    synthesis_mode: bool,
    auto_nudges_used: int,
) -> Optional[str]:
    """
    Step down `reasoning.effort` in final synthesis and Auto-Nudge retries so large contexts
    do not burn the entire output token budget inside `<think>` without producing visible text.
    """
    if not use_reasoning:
        return None
    eff = str(base_effort or "").strip().lower()
    if not eff or eff == "auto":
        return None
    nudges = max(0, int(auto_nudges_used or 0))
    if nudges >= 3:
        return None
    if nudges == 2:
        return "low"
    if nudges == 1:
        if synthesis_mode:
            return "low"
        if eff in ("xhigh", "high"):
            return "medium"
        return eff
    if synthesis_mode:
        if eff in ("xhigh", "high"):
            return "medium"
        return eff
    return eff

OPENROUTER_SSE_TIMEOUT_SEC = 180.0
OPENROUTER_HOST_CMD_DEFAULT_TIMEOUT_SEC = 60
OPENROUTER_HOST_CMD_MAX_TIMEOUT_SEC = 120
OPENROUTER_HOST_CMD_MAX_OUTPUT_CHARS = 32_000
OPENROUTER_MAX_IMAGE_BYTES = 8 * 1024 * 1024
OPENROUTER_MAX_IMAGES_PER_TURN = 6
OPENROUTER_MAX_TEXT_ATTACHMENT_CHARS = 24_000
OPENROUTER_MAX_TEXT_ATTACHMENTS = 6
OPENROUTER_MAX_TOOL_RESULT_CHARS = 36_000

_IMAGE_EXTENSIONS: frozenset[str] = frozenset(
    {".png", ".jpg", ".jpeg", ".webp", ".gif"}
)
_REASONING_SLUG_HINTS: tuple[str, ...] = (
    "r1",
    "reason",
    "think",
    "grok-4",
    "grok-3",
    "qwen3",
    "qwq",
    "/o1",
    "/o3",
    "/o4",
    "claude-3.7",
    "claude-sonnet-4",
    "claude-opus-4",
    "claude-4",
    "gemini-2.5",
    "gemini-3",
)


def is_openrouter_model(model_id: Optional[str]) -> bool:
    """Return True iff `model_id` targets the native direct OpenRouter agent (`openrouter:*`)."""
    return str(model_id or "").strip().lower().startswith(OPENROUTER_MODEL_PREFIX)


def parse_openrouter_model_spec(model_id: str) -> tuple[str, str]:
    """
    Parse `openrouter:<vendor/slug[:variant]>[@effort]` into `(slug, effort)`.

    Examples:
      - `openrouter:deepseek/deepseek-r1@high` -> `("deepseek/deepseek-r1", "high")`
      - `openrouter:deepseek/deepseek-r1` -> `("deepseek/deepseek-r1", "auto")`
      - `openrouter:deepseek/deepseek-r1:free@medium` -> `("deepseek/deepseek-r1:free", "medium")`

    Blocks `:batch` queue models with a clear Russian ValueError before any network call.
    """
    raw = str(model_id or "").strip()
    if not raw:
        raise ValueError("Не указан идентификатор модели OpenRouter.")
    if raw.lower().startswith(OPENROUTER_MODEL_PREFIX):
        body = raw[len(OPENROUTER_MODEL_PREFIX) :].strip()
    else:
        body = raw

    effort = "auto"
    if "@" in body:
        slug_part, raw_effort = body.rsplit("@", 1)
        slug = slug_part.strip()
        clean_eff = raw_effort.strip().lower()
        if not clean_eff:
            effort = "auto"
        elif clean_eff in VALID_OPENROUTER_EFFORTS:
            effort = clean_eff
        else:
            raise ValueError(
                f"Недопустимый уровень рассуждений OpenRouter `@{raw_effort}`. "
                f"Допустимые значения: {', '.join(VALID_OPENROUTER_EFFORTS)}."
            )
    else:
        slug = body

    if not slug:
        raise ValueError("Пустой идентификатор модели OpenRouter после префикса `openrouter:`.")

    if slug.lower().endswith(":batch"):
        sync_slug = slug[:-6]
        raise ValueError(
            f"Модель `{slug}` относится к асинхронной очереди OpenRouter (`:batch`) "
            f"и не поддерживается в интерактивном чате. Используйте синхронную модель `{sync_slug}`."
        )

    if not database._OPENROUTER_MODEL_SLUG_RE.match(slug):
        raise ValueError(
            f"Некорректный формат модели OpenRouter `{slug}` (ожидается `vendor/model[:variant]`)."
        )

    return slug, effort


def is_valid_openrouter_model_id(model_id: Optional[str]) -> bool:
    """Return True iff `model_id` starts with `openrouter:` and parses cleanly (not `:batch`)."""
    if not is_openrouter_model(model_id):
        return False
    try:
        parse_openrouter_model_spec(str(model_id or ""))
        return True
    except ValueError:
        return False


def format_openrouter_model_id(slug: str, effort: str = "auto") -> str:
    clean_slug, parsed_eff = parse_openrouter_model_spec(slug)
    eff = str(effort or parsed_eff or "auto").strip().lower()
    if eff not in VALID_OPENROUTER_EFFORTS:
        eff = "auto"
    if eff == "auto":
        return f"{OPENROUTER_MODEL_PREFIX}{clean_slug}"
    return f"{OPENROUTER_MODEL_PREFIX}{clean_slug}@{eff}"


def humanize_openrouter_slug(slug: str, catalog_name: str = "") -> str:
    clean_name = str(catalog_name or "").strip()
    if clean_name:
        # OpenRouter catalog names often start with "Vendor: Model Name"
        if ": " in clean_name:
            prefix, rest = clean_name.split(": ", 1)
            if rest.strip() and len(prefix) <= 24:
                return rest.strip()
        return clean_name
    clean_slug = str(slug or "").strip()
    if "/" in clean_slug:
        _, tail = clean_slug.split("/", 1)
    else:
        tail = clean_slug
    variant = ""
    if ":" in tail:
        tail, variant = tail.split(":", 1)
    words = [w for w in re.split(r"[-_]+", tail) if w]
    formatted: list[str] = []
    for w in words:
        lw = w.lower()
        if lw == "gpt":
            formatted.append("GPT")
        elif lw == "r1":
            formatted.append("R1")
        elif lw == "v3":
            formatted.append("V3")
        elif lw == "deepseek":
            formatted.append("DeepSeek")
        elif lw.startswith("qwen"):
            formatted.append("Qwen" + w[4:])
        elif lw == "grok":
            formatted.append("Grok")
        elif re.fullmatch(r"\d+(?:\.\d+)?", w):
            formatted.append(w)
        else:
            formatted.append(w.capitalize())
    base = " ".join(formatted) or clean_slug
    if variant:
        return f"{base} ({variant})"
    return base


def _pick_freshest_vendor_model(
    catalog_items: list[dict[str, Any]],
    vendor: str,
    exclude_low: set[str],
) -> Optional[str]:
    v_low = (vendor or "").strip().lower()
    if not v_low:
        return None
    candidates: list[tuple[int, int, str]] = []
    for m in catalog_items:
        if not isinstance(m, dict):
            continue
        mid = str(m.get("id") or "").strip()
        mid_l = mid.lower()
        if not mid or mid_l in exclude_low:
            continue
        if bool(m.get("is_batch_only")) or bool(m.get("is_deprecated")) or mid_l.endswith(":batch"):
            continue
        m_vendor = str(m.get("vendor") or (mid_l.split("/", 1)[0] if "/" in mid_l else "")).lower()
        if m_vendor != v_low:
            continue
        score = 0
        if not mid_l.endswith(":free"):
            score += 20
        if bool(m.get("supports_tools")):
            score += 15
        if int(m.get("context_length") or 0) >= 64_000:
            score += 10
        candidates.append((score, int(m.get("created") or 0), mid))
    if not candidates:
        return None
    candidates.sort(key=lambda row: (-row[0], -row[1], row[2]))
    return candidates[0][2]


async def get_openrouter_models_for_user(user_id: str) -> list[dict[str, Any]]:
    """
    Return the user's pinned OpenRouter models formatted for `/api/models` & model picker.
    Uses only the in-memory catalog cache (never blocks cold startup with HTTP requests).
    """
    clean_uid = str(user_id or "").strip()
    if not clean_uid:
        return []
    if not await openrouter_service.is_user_openrouter_bridge_active(clean_uid):
        return []

    cfg = await database.get_user_openrouter_config(clean_uid)
    pinned_raw = list(cfg.get("pinned_models") or [])
    pinned_customized = bool(cfg.get("pinned_customized"))
    catalog_items, by_id = openrouter_service.get_cached_openrouter_models_snapshot()

    resolved_slugs: list[str] = []
    seen_low: set[str] = set()
    for slug in pinned_raw:
        s_clean = str(slug or "").strip()
        if not s_clean:
            continue
        s_low = s_clean.lower()
        if not pinned_customized and catalog_items:
            cat = by_id.get(s_low)
            if cat is None or bool(cat.get("is_deprecated")) or bool(cat.get("is_batch_only")):
                vendor = s_low.split("/", 1)[0] if "/" in s_low else ""
                replacement = _pick_freshest_vendor_model(catalog_items, vendor, seen_low)
                if replacement:
                    s_clean = replacement
                    s_low = replacement.lower()
        if s_low in seen_low:
            continue
        seen_low.add(s_low)
        resolved_slugs.append(s_clean)

    out: list[dict[str, Any]] = []
    for slug in resolved_slugs:
        cat = (
            by_id.get(slug.lower())
            or openrouter_service.lookup_cached_catalog_model_sync(slug)
            or {}
        )
        ctx_len = int(cat.get("context_length") or 128_000)
        p_in = float(cat.get("prompt_price_per_m") or 0.0)
        p_out = float(cat.get("completion_price_per_m") or 0.0)
        is_free = bool(cat.get("is_free")) if cat else slug.lower().endswith(":free")
        is_dyn = bool(cat.get("is_dynamic_pricing")) if cat else False
        if cat:
            supp_r = bool(cat.get("supports_reasoning"))
            supp_t = bool(cat.get("supports_tools"))
            is_mod = bool(cat.get("is_moderated"))
        else:
            sl_low = slug.lower()
            supp_r = any(h in sl_low for h in _REASONING_SLUG_HINTS)
            supp_t = True
            is_mod = False

        out.append(
            {
                "id": f"{OPENROUTER_MODEL_PREFIX}{slug}",
                "slug": slug,
                "label": humanize_openrouter_slug(slug, str(cat.get("name") or "")),
                "family": "openrouter",
                "vendor": slug.split("/", 1)[0].lower() if "/" in slug else "other",
                "context_window": ctx_len,
                "prompt_price_per_m": p_in,
                "completion_price_per_m": p_out,
                "is_free": is_free,
                "is_dynamic_pricing": is_dyn,
                "supports_reasoning": supp_r,
                "supports_tools": supp_t,
                "is_moderated": is_mod,
                "pinned": True,
            }
        )
    return out


# ---------------------------------------------------------------------------
# 2. Pure System Prompt Assembly (Strict Isolation from MCP `custom_rules`)
# ---------------------------------------------------------------------------


def build_openrouter_agent_system_prompt(
    *,
    kind: str,
    access_mode: str,
    execution_contour: str,
    project_name: str = "",
    project_dir: Optional[Path] = None,
    extra_dirs: Optional[list[Path]] = None,
    user_global_rules: str = "",
    project_hub_rules: str = "",
    project_pulse_block: str = "",
    referenced_chat_blocks: Optional[list[str]] = None,
    agent_rules: str = "",
    compacted_summary: str = "",
    allowed_tool_names: Optional[list[str]] = None,
    tools_enabled: bool = True,
    active_agents: Optional[list[dict[str, Any]]] = None,
) -> str:
    """
    Assemble clean `role: "system"` prompt for direct OpenRouter agent turns.
    NEVER injects MCP `hub_openrouter` `custom_rules` (no English-In/Russian-Out translation or cross-vendor blocks).
    """
    mode_labels = {
        "read_only": "read_only (План — только чтение и анализ)",
        "write_files": "write_files (Код — чтение и правка файлов проекта)",
        "full_access": "full_access (Терминал — файлы и выполнение команд)",
    }
    mode_desc = mode_labels.get(access_mode, access_mode)
    os_name = f"{platform.system()} {platform.release()}".strip()

    env_lines = [
        "Ты — нативный агент ZeroHub (движок OpenRouter).",
        f"- Тип вкладки: {'проект «' + project_name + '»' if kind == 'project' else 'обычный чат'}",
        f"- Операционная система хоста: {os_name}",
        f"- Активный режим доступа: {mode_desc}",
    ]
    allowed_set = set(allowed_tool_names or [])
    if kind == "project" and project_dir is not None:
        env_lines.append(f"- Рабочая директория проекта: `{project_dir}`")
        if extra_dirs:
            ed_list = ", ".join(f"`{d}`" for d in extra_dirs)
            env_lines.append(f"- Дополнительные рабочие директории: {ed_list}")
        if tools_enabled and access_mode == "full_access":
            if execution_contour == "docker" and (
                "sandbox_exec" in allowed_set or "sandbox_service_ctl" in allowed_set
            ):
                env_lines.append(
                    "- Контур выполнения команд: изолированный Linux Docker-контейнер (`/workspace`, `sandbox_exec`, `sandbox_service_ctl`, `sandbox_reset`)."
                )
            elif execution_contour == "host" and (
                "run_command" in allowed_set or "host_service_ctl" in allowed_set
            ):
                if os.name == "nt":
                    env_lines.append(
                        "- Контур выполнения команд: прямой терминал ПК (`run_command`, `host_service_ctl`), "
                        "оболочка `Windows PowerShell 5.1` (`powershell.exe`; `.venv\\Scripts` проекта уже подключён в `PATH`, "
                        "используй `python`/`pytest`, параметр `workdir` для подпапок, `curl.exe` вместо алиаса `curl`; "
                        "отдавай приоритет встроенным инструментам `read_file`/`grep_search`/`find_by_name`/`list_dir`/`edit_file`/`write_file` "
                        "над консольными `cat`/`grep`/`sed`). "
                        "Для фоновых серверов, ботов и долгих скриптов используй `host_service_ctl` вместо блокирующего `run_command`."
                    )
                else:
                    env_lines.append(
                        "- Контур выполнения команд: прямой терминал ПК (`run_command`, `host_service_ctl`, оболочка `bash -lc`). "
                        "Для фоновых серверов, ботов и долгих скриптов используй `host_service_ctl` вместо блокирующего `run_command`."
                    )
            elif allowed_set:
                env_lines.append(
                    "- Контур выполнения команд: терминал временно недоступен, доступны файловые инструменты."
                )

    if tools_enabled and allowed_tool_names:
        max_rounds, _warn_remaining = resolve_openrouter_tool_round_budget(access_mode)
        env_lines.append(
            "- Доступные инструменты в этом ходе: " + ", ".join(f"`{t}`" for t in allowed_tool_names)
        )
        env_lines.append(
            f"- Бюджет шагов за ход (макс. {max_rounds} инструментальных раундов): "
            "группируй поисковые запросы (`grep_search` с регулярными выражениями), читай точечные диапазоны строк "
            "(`read_file` с `start_line`/`end_line`), не трать лимит на мелкие повторные чтения уже просмотренных файлов "
            "и всегда оставляй запас раундов на итоговый отчёт."
        )
        env_lines.append(
            "- Запрет фоновых обещаний и дисциплина завершения хода: после окончания ответа у тебя нет фоновых процессов. "
            "ЗАПРЕЩЕНО завершать ход промежуточным обещанием («сейчас изучу файлы и вернусь с отчётом», "
            "«подождите, собираю данные») или пустым выводом после инструментов — ход обязан завершиться полным "
            "содержательным итоговым отчётом по существу запроса пользователя."
        )
    elif not tools_enabled:
        env_lines.append(
            "- Режим инструментов: чистый потоковый диалог — выбранная модель или её провайдер в OpenRouter "
            "не поддерживает вызов инструментов (function calling); выполнение команд в терминале и прямая запись "
            "файлов в этом ходе недоступны. Не выдумывай вывод команд и честно предупреди пользователя, "
            "если задача требует запуска терминала или правки файлов."
        )
    else:
        env_lines.append("- Режим инструментов: чистый потоковый диалог (без вызова инструментов).")

    parts: list[str] = ["\n".join(env_lines)]

    # File delivery & document export instructions
    delivery_lines = [HUB_FILE_DELIVERY_INSTRUCTION.strip()]
    if tools_enabled and allowed_tool_names and "export_document" in allowed_tool_names:
        delivery_lines.append(
            "Для создания и отправки пользователю готовых файлов документов "
            "(`.docx`, `.pdf`, `.xlsx`, `.csv`, `.tsv`, `.rtf`, `.html`, `.md`, `.txt`, `.json`) "
            "вызывай инструмент `export_document` "
            "(для договоров, заявлений, актов и официальных бумаг указывай `style_preset=\"legal\"`; "
            "поддерживаются `<right>...</right>`, `<center>...</center>`, `<!-- borderless -->` и `<!-- pagebreak -->`), "
            "затем вставь в ответ готовую карточку `![Краткая подпись](file:///...)` из результата инструмента."
        )
    parts.append("\n".join(delivery_lines))

    clean_global_rules = str(user_global_rules or "").strip()
    if clean_global_rules:
        parts.append(f"## Глобальные правила пользователя (RULES.md)\n{clean_global_rules}")

    clean_proj_rules = str(project_hub_rules or "").strip()
    if clean_proj_rules:
        parts.append(f"## Паспорт и правила проекта\n{clean_proj_rules}")

    clean_pulse = str(project_pulse_block or "").strip()
    if clean_pulse:
        parts.append(clean_pulse)

    clean_agent_rules = str(agent_rules or "").strip()
    if clean_agent_rules:
        parts.append(f"## Персональные правила прямого агента OpenRouter\n{clean_agent_rules}")

    if active_agents:
        from . import agents_service

        agents_block = agents_service.build_active_agents_prompt_block(active_agents)
        if agents_block:
            parts.append(agents_block)

    clean_summary = str(compacted_summary or "").strip()
    if clean_summary:
        parts.append(
            "## Сжатая сводка предыдущей части диалога\n"
            f"{clean_summary}"
        )

    ref_list = [str(b or "").strip() for b in (referenced_chat_blocks or []) if str(b or "").strip()]
    if ref_list:
        parts.append("## Упомянутые контексты других диалогов\n" + "\n\n".join(ref_list))

    combined = "\n\n".join(parts)
    sanitized, _ = openrouter_service.sanitize_outbound_openrouter_text(combined)
    return sanitized[:48_000]


# ---------------------------------------------------------------------------
# 3. History & Attachment Builder (Images + Text Snippets + Secret Redaction)
# ---------------------------------------------------------------------------


def _resolve_attachment_disk_path(att: dict[str, Any]) -> Optional[Path]:
    raw_disk = str(att.get("disk_path") or att.get("path") or "").strip()
    if not raw_disk:
        return None
    try:
        p = Path(raw_disk)
        if p.is_file():
            return p.resolve()
    except OSError:
        return None
    return None


def _build_user_content_with_attachments(
    prompt_text: str,
    attachments: Optional[list[dict[str, Any]]],
) -> tuple[Any, bool]:
    """
    Build user message content (`str` or multimodal `list[dict]`).
    Returns `(content, has_images)`.
    """
    sanitized_prompt, _ = openrouter_service.sanitize_outbound_openrouter_text(
        str(prompt_text or "")
    )
    atts = [a for a in (attachments or []) if isinstance(a, dict)]
    if not atts:
        return sanitized_prompt, False

    text_blocks: list[str] = [sanitized_prompt] if sanitized_prompt else []
    image_blocks: list[dict[str, Any]] = []
    text_att_count = 0

    for att in atts:
        disk_p = _resolve_attachment_disk_path(att)
        att_name = str(att.get("name") or (disk_p.name if disk_p else "attachment")).strip()
        ext = (disk_p.suffix.lower() if disk_p else Path(att_name).suffix.lower())
        mime = str(att.get("mime") or att.get("content_type") or "").strip().lower()

        is_image = ext in _IMAGE_EXTENSIONS or mime.startswith("image/")
        if is_image and disk_p is not None and len(image_blocks) < OPENROUTER_MAX_IMAGES_PER_TURN:
            try:
                raw_bytes = disk_p.read_bytes()
                if 0 < len(raw_bytes) <= OPENROUTER_MAX_IMAGE_BYTES:
                    eff_mime = mime if mime.startswith("image/") else (mimetypes.guess_type(disk_p.name)[0] or "image/png")
                    b64 = base64.b64encode(raw_bytes).decode("ascii")
                    image_blocks.append(
                        {
                            "type": "image_url",
                            "image_url": {"url": f"data:{eff_mime};base64,{b64}"},
                            "_hub_filename": att_name,
                            "_hub_path": str(disk_p),
                        }
                    )
                    continue
            except OSError:
                pass

        if disk_p is not None and text_att_count < OPENROUTER_MAX_TEXT_ATTACHMENTS:
            try:
                st_size = disk_p.stat().st_size
                with disk_p.open("rb") as fb:
                    head = fb.read(4096)
                if b"\x00" not in head and st_size > 0:
                    raw_txt = disk_p.read_bytes()[: OPENROUTER_MAX_TEXT_ATTACHMENT_CHARS * 2].decode(
                        "utf-8", errors="replace"
                    )
                    truncated = len(raw_txt) > OPENROUTER_MAX_TEXT_ATTACHMENT_CHARS
                    snippet = raw_txt[:OPENROUTER_MAX_TEXT_ATTACHMENT_CHARS]
                    snippet, _ = openrouter_service.sanitize_outbound_openrouter_text(snippet)
                    note = " (обрезано по лимиту)" if truncated else ""
                    text_blocks.append(
                        f"[Прикреплённый файл `{att_name}` · путь `{disk_p}`{note}]:\n```\n{snippet}\n```"
                    )
                    text_att_count += 1
                    continue
            except OSError:
                pass

        path_hint = f" (`{disk_p}`)" if disk_p is not None else ""
        text_blocks.append(f"[Прикреплённый файл `{att_name}`{path_hint}]")

    merged_text = "\n\n".join(b for b in text_blocks if b).strip()
    if not image_blocks:
        return merged_text, False

    parts: list[dict[str, Any]] = []
    if merged_text:
        parts.append({"type": "text", "text": merged_text})
    else:
        parts.append({"type": "text", "text": "Изучи прикреплённые изображения."})
    for ib in image_blocks:
        parts.append({"type": "image_url", "image_url": ib["image_url"]})
    return parts, True


def _strip_internal_or_downgrade_images(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Convert any multimodal `image_url` user messages to plain text for text-only model fallback."""
    out: list[dict[str, Any]] = []
    for m in messages:
        content = m.get("content")
        if isinstance(content, list):
            texts: list[str] = []
            img_cnt = 0
            for item in content:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "text":
                    t = str(item.get("text") or "").strip()
                    if t:
                        texts.append(t)
                elif item.get("type") == "image_url":
                    img_cnt += 1
            if img_cnt > 0:
                texts.append(
                    f"[Прикреплено изображений: {img_cnt}. Выбранная модель OpenRouter не поддерживает прямой ввод image_url — учти это в ответе.]"
                )
            cloned = dict(m)
            cloned["content"] = "\n\n".join(texts) or "(вложение)"
            out.append(cloned)
        else:
            out.append(m)
    return out


_OR_INTERRUPT_DIVIDER_MARKERS: tuple[str, ...] = (
    "\n\n---\n⚠️ **Ошибка:**",
    "\n\n---\n⚠️ **Внутренняя ошибка сервера:**",
)
_OR_INTERRUPT_TRAILING_NOTES: tuple[str, ...] = (
    "\n\n*(Генерация прервана при перезапуске сервера)*",
    "\n\n*(Генерация остановлена пользователем)*",
    "\n\n*(Генерация остановлена)*",
    "\n\n⚠️ *Генерация ответа была прервана при перезапуске сервера.*",
)
_OR_INTERRUPT_STANDALONE_EXACT: frozenset[str] = frozenset(
    {
        "*(Генерация остановлена)*",
        "*(Генерация остановлена пользователем)*",
        "*(Генерация прервана при перезапуске сервера)*",
        "⚠️ *Генерация ответа была прервана при перезапуске сервера.*",
    }
)
_OR_INTERRUPT_STANDALONE_PREFIXES: tuple[str, ...] = (
    "⚠️ **Ошибка:**",
    "⚠️ **Внутренняя ошибка сервера:**",
)


def _strip_hub_interrupt_banner_for_history(text: str) -> str:
    """
    Remove ZeroHub error/cancel/restart banners from historical `error`/`cancelled` assistant
    messages while preserving any real partial model output emitted before the banner.
    """
    if not text:
        return ""
    cur = str(text)
    stripped_any = False

    best_idx = -1
    for marker in _OR_INTERRUPT_DIVIDER_MARKERS:
        idx = cur.rfind(marker)
        if idx > best_idx:
            best_idx = idx
    if best_idx >= 0:
        cur = cur[:best_idx]
        stripped_any = True

    while True:
        trimmed_right = cur.rstrip()
        matched_suffix = False
        for note in _OR_INTERRUPT_TRAILING_NOTES:
            if trimmed_right.endswith(note):
                cur = trimmed_right[: -len(note)]
                stripped_any = True
                matched_suffix = True
                break
        if not matched_suffix:
            break

    probe = cur.strip()
    if not probe:
        return ""
    if probe in _OR_INTERRUPT_STANDALONE_EXACT:
        return ""
    if best_idx < 0 and any(probe.startswith(pref) for pref in _OR_INTERRUPT_STANDALONE_PREFIXES):
        return ""

    return cur.rstrip() if stripped_any else cur


def _format_openrouter_tool_calls_digest(
    tool_calls: Optional[list[dict[str, Any]]],
    *,
    max_items: int = 25,
    max_chars: int = 5000,
) -> str:
    """
    Format a compact, secret-sanitized Russian digest of executed `tool_calls` so subsequent turns
    and `continue_turn` resumes retain full awareness of prior tool steps even when `content == ""`.
    """
    valid: list[dict[str, Any]] = [
        tc
        for tc in (tool_calls or [])
        if isinstance(tc, dict)
        and str(tc.get("name") or tc.get("tool") or "").strip() != "tools_unavailable"
    ]
    if not valid:
        return ""

    total = len(valid)
    indexed = list(enumerate(valid, start=1))
    if total > max_items:
        if max_items >= 8:
            head = indexed[:5]
            tail = indexed[-(max_items - 5) :]
            omitted = total - len(head) - len(tail)
        else:
            head = []
            tail = indexed[-max(1, max_items) :]
            omitted = total - len(tail)
    else:
        head = indexed
        tail = []
        omitted = 0

    def _fmt_one(orig_idx: int, tc: dict[str, Any]) -> str:
        raw_step = tc.get("step")
        if raw_step is None or str(raw_step).strip() == "":
            raw_step = tc.get("step_index")
        step_num = raw_step if (raw_step is not None and str(raw_step).strip() != "") else orig_idx

        tname = str(tc.get("tool") or tc.get("name") or "tool").strip() or "tool"
        params = tc.get("parameters") if isinstance(tc.get("parameters"), dict) else {}
        summary = str(tc.get("summary") or "").strip()
        param_target = ""
        for pkey in (
            "path",
            "directory_path",
            "pattern",
            "query",
            "command",
            "filename",
            "Path",
            "TargetFile",
            "CommandLine",
        ):
            val = params.get(pkey)
            if isinstance(val, str) and val.strip():
                param_target = val.strip()
                break

        if summary and param_target and param_target.lower() not in summary.lower():
            raw_target = f"{summary} ({param_target})"
        else:
            raw_target = summary or param_target

        target_clean = ""
        if raw_target:
            san_t, _ = openrouter_service.sanitize_outbound_openrouter_text(raw_target)
            target_clean = re.sub(r"\s+", " ", san_t).strip()
            if len(target_clean) > 120:
                target_clean = target_clean[:117] + "…"

        raw_status = str(tc.get("status") or tc.get("state") or "done").strip().lower()
        if raw_status in ("error", "failed", "denied"):
            status_tag = "ERROR"
        elif raw_status in ("interrupted", "cancelled", "canceled", "running", "active", "pending"):
            status_tag = "INTERRUPTED"
        else:
            status_tag = "DONE"

        raw_prev = ""
        if status_tag == "ERROR":
            raw_prev = str(tc.get("error") or tc.get("result_preview") or "").strip()
        else:
            raw_prev = str(tc.get("result_preview") or tc.get("error") or "").strip()

        prev_clean = ""
        if raw_prev:
            san_p, _ = openrouter_service.sanitize_outbound_openrouter_text(raw_prev)
            prev_clean = re.sub(r"\s+", " ", san_p).strip()
            if len(prev_clean) > 140:
                prev_clean = prev_clean[:137] + "…"

        line = f"- #{step_num} {tname}"
        if target_clean:
            line += f" ({target_clean})"
        line += f" [{status_tag}]"
        if prev_clean:
            line += f": {prev_clean}"
        return line

    lines: list[str] = [_fmt_one(idx_i, tc) for idx_i, tc in head]
    if omitted > 0:
        lines.append(
            f"- … (ещё {omitted} выполненных шагов опущено для экономии контекста) …"
        )
    lines.extend(_fmt_one(idx_i, tc) for idx_i, tc in tail)

    block = (
        f"[Сводка выполненных инструментов в этом ходе (всего {total} шаг.):\n"
        + "\n".join(lines)
        + "\n]"
    )
    if max_chars > 0 and len(block) > max_chars:
        suffix = "\n… (сокращено по лимиту контекста)\n]"
        keep = max(0, max_chars - len(suffix))
        block = block[:keep].rstrip() + suffix
    return block


def build_openrouter_messages(
    *,
    system_prompt: str,
    history_messages: Optional[list[dict[str, Any]]],
    compacted_up_to_msg_id: int,
    current_prompt: str,
    attachments: Optional[list[dict[str, Any]]] = None,
    is_continue_turn: bool = False,
    initial_content: str = "",
    initial_tool_calls: Optional[list[dict[str, Any]]] = None,
    referenced_chat_blocks: Optional[list[str]] = None,
    kind: str = "chat",
) -> tuple[list[dict[str, Any]], bool]:
    """Build OpenAI-compatible `messages` list from `hub.db` history + current turn."""
    messages: list[dict[str, Any]] = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})

    def _append_or_merge_msg(msg_role: str, msg_content: Any) -> None:
        if not msg_content:
            return
        if messages and messages[-1].get("role") == msg_role and msg_role in ("user", "assistant"):
            prev_c = messages[-1].get("content")
            if isinstance(prev_c, str) and isinstance(msg_content, str):
                messages[-1]["content"] = f"{prev_c}\n\n{msg_content}"
                return
            if isinstance(prev_c, list) and isinstance(msg_content, str):
                messages[-1]["content"] = [*prev_c, {"type": "text", "text": msg_content}]
                return
            if isinstance(prev_c, str) and isinstance(msg_content, list):
                messages[-1]["content"] = [{"type": "text", "text": prev_c}, *msg_content]
                return
            if isinstance(prev_c, list) and isinstance(msg_content, list):
                messages[-1]["content"] = [*prev_c, *msg_content]
                return
        messages.append({"role": msg_role, "content": msg_content})

    visible_hist: list[dict[str, Any]] = []
    for m in history_messages or []:
        if not isinstance(m, dict):
            continue
        role = str(m.get("role") or "").strip().lower()
        if role not in ("user", "assistant"):
            continue
        if str(m.get("status") or "").strip().lower() == "compacted":
            continue
        mid = int(m.get("id") or 0)
        if compacted_up_to_msg_id > 0 and mid > 0 and mid <= compacted_up_to_msg_id:
            continue
        visible_hist.append(m)

    # Drop trailing empty streaming assistant placeholder if present
    while (
        visible_hist
        and visible_hist[-1].get("role") == "assistant"
        and str(visible_hist[-1].get("status") or "") == "streaming"
        and not str(visible_hist[-1].get("content") or "").strip()
    ):
        visible_hist.pop()

    # On continue_turn, `all_history` ends with the interrupted assistant placeholder
    # (`streaming`/`cancelled`/`error`, possibly with an interrupt banner). Pop it so
    # `visible_hist[-1]` points cleanly to `orig_user_msg` and clean `initial_content` /
    # `initial_tool_calls` digest is appended below.
    if (
        is_continue_turn
        and visible_hist
        and visible_hist[-1].get("role") == "assistant"
        and str(visible_hist[-1].get("status") or "").strip().lower()
        in ("streaming", "cancelled", "error")
    ):
        visible_hist.pop()

    clean_init_tools = [
        tc
        for tc in (initial_tool_calls or [])
        if isinstance(tc, dict)
        and str(tc.get("name") or tc.get("tool") or "").strip() != "tools_unavailable"
    ]
    has_partial_continue = bool(
        is_continue_turn and ((initial_content or "").strip() or clean_init_tools)
    )

    # If the latest user message in history is already our current turn, pop it so we replace it
    # with the enriched (attachment-aware / expanded reply quote / @chat refs) user turn without duplication.
    norm_cur = str(current_prompt or "").strip()
    if (
        not is_continue_turn
        and visible_hist
        and visible_hist[-1].get("role") == "user"
    ):
        last_u_txt = str(visible_hist[-1].get("content") or "").strip()
        if last_u_txt == norm_cur or (last_u_txt and norm_cur.startswith(last_u_txt)):
            visible_hist.pop()
    elif (
        is_continue_turn
        and not has_partial_continue
        and visible_hist
        and visible_hist[-1].get("role") == "user"
    ):
        visible_hist.pop()

    clean_refs = [
        str(b or "").strip()
        for b in (referenced_chat_blocks or [])
        if str(b or "").strip()
    ]
    ref_prefix = ""
    if clean_refs:
        ref_intro = (
            "[Прикреплённый контекст соседних вкладок этого проекта (@чат) — опирайся на эти выводы и закладки:]\n"
            if kind == "project"
            else "[Прикреплённый контекст связанных диалогов (@чат) — опирайся на эти выводы и данные:]\n"
        )
        ref_prefix = ref_intro + "\n\n".join(clean_refs) + "\n\n"

    attach_to_last_hist_user_idx = -1
    if has_partial_continue and (attachments or ref_prefix):
        for idx_h in range(len(visible_hist) - 1, -1, -1):
            if str(visible_hist[idx_h].get("role") or "").strip().lower() == "user":
                attach_to_last_hist_user_idx = idx_h
                break

    has_images = False
    for idx_h, m in enumerate(visible_hist):
        role = str(m.get("role") or "").strip().lower()
        status = str(m.get("status") or "").strip().lower()
        raw_txt = str(m.get("content") or "").strip()
        hist_digest = ""
        if role == "assistant":
            if status in ("error", "cancelled"):
                raw_txt = _strip_hub_interrupt_banner_for_history(raw_txt).strip()
            hist_digest = _format_openrouter_tool_calls_digest(
                m.get("tool_calls"), max_items=25, max_chars=4500
            )
        is_att_target = idx_h == attach_to_last_hist_user_idx
        if not raw_txt and not hist_digest and not is_att_target:
            continue
        san_txt, _ = (
            openrouter_service.sanitize_outbound_openrouter_text(raw_txt)
            if raw_txt
            else ("", False)
        )
        if role == "assistant" and len(san_txt) > 32_000:
            san_txt = san_txt[:24_000] + "\n…[сокращено]…\n" + san_txt[-6_000:]
        elif role == "user" and len(san_txt) > 32_000:
            san_txt = san_txt[:26_000] + "\n…[сокращено]…\n" + san_txt[-4_000:]
        if is_att_target:
            target_user_txt = san_txt
            if ref_prefix:
                san_ref_prefix, _ = openrouter_service.sanitize_outbound_openrouter_text(
                    ref_prefix
                )
                target_user_txt = (
                    f"{san_ref_prefix}{san_txt}" if san_txt else san_ref_prefix.strip()
                )
            u_content, u_has_img = _build_user_content_with_attachments(
                target_user_txt, attachments
            )
            if u_has_img:
                has_images = True
            if u_content:
                _append_or_merge_msg(role, u_content)
        else:
            if role == "assistant" and hist_digest:
                asst_combined = f"{hist_digest}\n\n{san_txt}" if san_txt else hist_digest
                _append_or_merge_msg(role, asst_combined)
            else:
                _append_or_merge_msg(role, san_txt)

    if has_partial_continue:
        partial_san, _ = (
            openrouter_service.sanitize_outbound_openrouter_text(str(initial_content).strip())
            if str(initial_content or "").strip()
            else ("", False)
        )
        init_digest = (
            _format_openrouter_tool_calls_digest(
                clean_init_tools, max_items=30, max_chars=6000
            )
            if clean_init_tools
            else ""
        )
        if init_digest and partial_san:
            continue_asst_txt = f"{init_digest}\n\n{partial_san}"
        elif init_digest:
            continue_asst_txt = init_digest
        else:
            continue_asst_txt = partial_san
        if continue_asst_txt:
            _append_or_merge_msg("assistant", continue_asst_txt)

    cur_attachments = None if attach_to_last_hist_user_idx >= 0 else attachments
    if ref_prefix and attach_to_last_hist_user_idx < 0:
        cur_prompt_for_turn = (
            f"{ref_prefix}{current_prompt}"
            if str(current_prompt or "")
            else ref_prefix.strip()
        )
    else:
        cur_prompt_for_turn = current_prompt
    cur_content, cur_has_images = _build_user_content_with_attachments(
        cur_prompt_for_turn, cur_attachments
    )
    if cur_has_images:
        has_images = True
    if cur_content:
        _append_or_merge_msg("user", cur_content)
    elif len(messages) <= 1:
        messages.append({"role": "user", "content": "Продолжи."})

    return messages, has_images


# ---------------------------------------------------------------------------
# 4. RBAC Tool Schemas & Direct In-Process Tool Execution
# ---------------------------------------------------------------------------


def _mcp_tool_to_openai_fn(tool_def: dict[str, Any]) -> dict[str, Any]:
    schema = dict(tool_def.get("inputSchema") or {"type": "object", "properties": {}})
    # Remove MCP-only `project` disambiguation parameter for direct per-chat execution
    props = dict(schema.get("properties") or {})
    props.pop("project", None)
    props.pop("chat_title_hint", None)
    schema["properties"] = props
    return {
        "type": "function",
        "function": {
            "name": str(tool_def["name"]),
            "description": str(tool_def.get("description") or ""),
            "parameters": schema,
        },
    }


def _build_run_command_openai_schema() -> dict[str, Any]:
    if os.name == "nt":
        fn_desc = (
            "Выполнить короткую консольную команду внутри рабочей папки проекта на хосте "
            "через оболочку Windows PowerShell 5.1 (`powershell.exe`; сборка, тесты, git, python, node/npm). "
            "Рабочая директория и `.venv\\Scripts` проекта уже подключены в `PATH`: "
            "используй `python` / `pytest`, для HTTP-запросов — `curl.exe` вместо алиаса `curl`, "
            "для подпапок предпочтительно передавай параметр `workdir` вместо `cd`, "
            "для последовательных команд предпочтителен разделитель `;`. "
            "Таймаут 1..120 с. НЕ используй для вечных серверов и ботов — для фоновых сервисов используй `host_service_ctl`."
        )
        cmd_desc = (
            "Командная строка для Windows PowerShell 5.1 (`powershell.exe`). "
            "`.venv\\Scripts` уже в `PATH` (`python`/`pytest`); для подпапок предпочтительно указывать параметр `workdir`, "
            "для HTTP — `curl.exe`, для последовательных команд предпочтителен `;`."
        )
    else:
        fn_desc = (
            "Выполнить короткую консольную команду внутри рабочей папки проекта на хосте "
            "через оболочку `bash -lc` (сборка, тесты, git, python, node/npm). "
            "Рабочая директория и `.venv/bin` проекта уже подключены в `PATH`; "
            "для подпапок предпочтительно передавай параметр `workdir`. "
            "Таймаут 1..120 с. НЕ используй для вечных серверов и ботов — для фоновых сервисов используй `host_service_ctl`."
        )
        cmd_desc = (
            "Командная строка для оболочки `bash -lc` (для подпапок предпочтительно указывать параметр `workdir`)."
        )
    return {
        "type": "function",
        "function": {
            "name": "run_command",
            "description": fn_desc,
            "parameters": {
                "type": "object",
                "properties": {
                    "command": {
                        "type": "string",
                        "description": cmd_desc,
                    },
                    "workdir": {
                        "type": "string",
                        "description": "Относительная подпапка внутри проекта (по умолчанию '.').",
                        "default": ".",
                    },
                    "timeout_sec": {
                        "type": "integer",
                        "description": "Таймаут выполнения в секундах (от 1 до 120, по умолчанию 60).",
                        "default": OPENROUTER_HOST_CMD_DEFAULT_TIMEOUT_SEC,
                        "minimum": 1,
                        "maximum": OPENROUTER_HOST_CMD_MAX_TIMEOUT_SEC,
                    },
                },
                "required": ["command"],
            },
        },
    }


def _build_host_service_ctl_openai_schema() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": "host_service_ctl",
            "description": (
                "Управление фоновыми сервисами и долгоживущими процессами проекта на хосте "
                "(веб-серверы, боты, воркеры, парсеры): запуск, статус, логи, перезапуск, остановка."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["start", "stop", "restart", "status", "logs", "delete", "ack"],
                        "description": "Действие над фоновым сервисом.",
                    },
                    "name": {
                        "type": "string",
                        "description": "Короткое имя сервиса (например `api`, `bot`, `worker`).",
                        "default": "app",
                    },
                    "command": {
                        "type": "string",
                        "description": "Команда запуска (обязательна для `start`, опциональна для `restart`).",
                        "default": "",
                    },
                    "workdir": {
                        "type": "string",
                        "description": "Относительная рабочая подпапка внутри проекта.",
                        "default": ".",
                    },
                    "port": {
                        "type": "integer",
                        "description": "Необязательный TCP-порт, который слушает сервис.",
                    },
                    "replace": {
                        "type": "boolean",
                        "description": "Перезапустить существующий сервис с тем же именем.",
                        "default": False,
                    },
                    "tail_lines": {
                        "type": "integer",
                        "description": "Сколько последних строк лога вернуть (по умолчанию 40).",
                        "default": 40,
                    },
                },
                "required": ["action"],
            },
        },
    }


def build_agent_tools_for_turn(
    *,
    kind: str,
    access_mode: str,
    execution_contour: str,
    user: Optional[dict[str, Any]],
    has_project_dir: bool,
    active_agents: Optional[list[dict[str, Any]]] = None,
) -> tuple[list[dict[str, Any]], set[str]]:
    """
    Build the strictly RBAC-enforced OpenAI `tools` array and allowed tool name set for this turn.
      - Plain chat (`kind == "chat"`): `export_document` (+ active context agent tools if attached).
      - Project `read_only`: `read_file`, `list_dir`, `find_by_name`, `grep_search`, `export_document`.
      - Project `write_files`: above + `write_file`, `edit_file`.
      - Project `full_access`:
          * `docker` contour: above + `sandbox_exec`, `sandbox_service_ctl`, `sandbox_reset`.
          * `host` contour (only if `is_user_host_eligible(user)`): above + `run_command`, `host_service_ctl`.
    """
    tools: list[dict[str, Any]] = []
    docs_defs = doc_generator._build_docs_mcp_tools_schema()
    export_doc_tool = _mcp_tool_to_openai_fn(docs_defs[0])

    if kind != "project" or not has_project_dir:
        tools.append(export_doc_tool)
    else:
        include_write = access_mode in ("write_files", "full_access")
        files_defs = workspace_mcp._build_files_mcp_tools_schema(
            include_write_tools=include_write
        )
        for fdef in files_defs:
            tools.append(_mcp_tool_to_openai_fn(fdef))

        tools.append(export_doc_tool)

        if access_mode == "full_access":
            if execution_contour == "docker":
                for sdef in sandbox_service._mcp_tools_definitions():
                    tools.append(_mcp_tool_to_openai_fn(sdef))
            elif execution_contour == "host" and host_service_manager.is_user_host_eligible(user):
                tools.append(_build_run_command_openai_schema())
                tools.append(_build_host_service_ctl_openai_schema())

    if active_agents:
        from . import agents_service

        has_ext_mcp = any(
            str(a.get("mcp_mode") or "none").strip().lower() != "none"
            for a in active_agents
            if isinstance(a, dict)
        )
        for adef in agents_service.build_agents_mcp_tools_schema(
            include_external_mcp=has_ext_mcp
        ):
            tools.append(_mcp_tool_to_openai_fn(adef))

    allowed_names = {str(t["function"]["name"]) for t in tools}
    return tools, allowed_names


def _resolve_host_command_cwd(
    workdir: str,
    project_dir: Path,
    extra_dirs: Optional[list[Path]] = None,
) -> Path:
    proj_res = project_dir.resolve()
    raw = str(workdir or ".").strip()
    if not raw or raw == ".":
        return proj_res
    p = Path(raw)
    cand = (p if p.is_absolute() else (proj_res / p)).resolve(strict=False)
    allowed_roots = [proj_res] + [Path(d).resolve() for d in (extra_dirs or []) if d is not None]
    for root in allowed_roots:
        if cand == root or root in cand.parents:
            if not cand.exists() or not cand.is_dir():
                raise FileNotFoundError(f"Рабочая папка не найдена: {workdir}")
            return cand
    raise PermissionError(f"Рабочая директория `{workdir}` выходит за пределы проекта.")


async def _kill_process_tree(proc: asyncio.subprocess.Process) -> None:
    if proc.returncode is not None:
        return
    pid = proc.pid
    if os.name == "nt" and pid:
        try:
            await asyncio.to_thread(
                subprocess.run,
                ["taskkill", "/F", "/T", "/PID", str(pid)],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=3.0,
                **config.subprocess_hidden_kwargs(),
            )
        except Exception:
            pass
        if proc.returncode is None:
            try:
                proc.kill()
            except Exception:
                pass
    elif pid:
        try:
            os.killpg(os.getpgid(pid), signal.SIGTERM)
        except Exception:
            try:
                proc.kill()
            except Exception:
                pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except Exception:
        pass


_WINDOWS_PS_PROLOGUE = (
    "[Console]::InputEncoding = [System.Text.Encoding]::UTF8; "
    "[Console]::OutputEncoding = [System.Text.Encoding]::UTF8; "
    "$OutputEncoding = [System.Text.Encoding]::UTF8; "
    "Remove-Item Alias:curl, Alias:wget -Force -ErrorAction SilentlyContinue; "
    "$__first_py = Get-Command python -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1; "
    "$__real_py = Get-Command python -All -CommandType Application -ErrorAction SilentlyContinue "
    "| Where-Object { $_.Source -and $_.Source -notmatch '\\\\WindowsApps\\\\' -and $_.Source -match '\\.(exe|cmd|bat)$' } "
    "| Select-Object -First 1; "
    "if ($__real_py -and (-not $__first_py -or $__first_py.Source -match '\\\\WindowsApps\\\\')) "
    "{ $global:__hub_py_exe = $__real_py.Source; function global:python { & $global:__hub_py_exe @args } }; "
    "$__eff_py = if ($__real_py) { $__real_py } else { $__first_py }; "
    "$__first_py3 = Get-Command python3 -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1; "
    "if (-not $__first_py3 -or $__first_py3.Source -match '\\\\WindowsApps\\\\' -or "
    "($__eff_py -and $__eff_py.Source -notmatch '\\\\WindowsApps\\\\' -and "
    "(Split-Path $__eff_py.Source -Parent) -ne (Split-Path $__first_py3.Source -Parent))) "
    "{ function global:python3 { & python @args } }"
)


def _split_unquoted_shell_chain(cmd: str) -> list[tuple[Optional[str], str]]:
    """
    Quote- and nesting-aware splitter for top-level `&&` / `||` shell chains.
    Respects single quotes (`'...'` including `''`), double quotes (`"..."` including `` `" `` / `\"`),
    PowerShell backtick escapes (`` ` ``), `#` comments, and `(...)` / `{...}` nesting.
    Leaves explicit `cmd /c "..."` / `cmd.exe /c "..."` calls without external operators intact.
    """
    clean = str(cmd or "").strip()
    if not clean:
        return []

    parts: list[tuple[Optional[str], str]] = []
    buf: list[str] = []
    pending_op: Optional[str] = None
    in_single = False
    in_double = False
    paren_depth = 0
    brace_depth = 0
    i = 0
    n = len(clean)

    while i < n:
        ch = clean[i]
        if in_single:
            if ch == "'":
                if i + 1 < n and clean[i + 1] == "'":
                    buf.append("''")
                    i += 2
                    continue
                in_single = False
                buf.append(ch)
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue

        if in_double:
            if ch == "`" and i + 1 < n:
                buf.append(clean[i : i + 2])
                i += 2
                continue
            if ch == "\\" and i + 1 < n and clean[i + 1] in ('"', "\\"):
                buf.append(clean[i : i + 2])
                i += 2
                continue
            if ch == '"':
                in_double = False
                buf.append(ch)
                i += 1
                continue
            buf.append(ch)
            i += 1
            continue

        # Outside quotes
        if ch == "`" and i + 1 < n:
            buf.append(clean[i : i + 2])
            i += 2
            continue
        if ch == "#" and (i == 0 or clean[i - 1] in " \t\r\n;({"):
            nl_idx = clean.find("\n", i)
            if nl_idx == -1:
                buf.append(clean[i:])
                i = n
            else:
                buf.append(clean[i:nl_idx])
                i = nl_idx
            continue
        if ch == "'":
            in_single = True
            buf.append(ch)
            i += 1
            continue
        if ch == '"':
            in_double = True
            buf.append(ch)
            i += 1
            continue
        if ch == "(":
            paren_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == ")":
            if paren_depth > 0:
                paren_depth -= 1
            buf.append(ch)
            i += 1
            continue
        if ch == "{":
            brace_depth += 1
            buf.append(ch)
            i += 1
            continue
        if ch == "}":
            if brace_depth > 0:
                brace_depth -= 1
            buf.append(ch)
            i += 1
            continue

        if paren_depth == 0 and brace_depth == 0 and i + 1 < n:
            pair = clean[i : i + 2]
            if pair in ("&&", "||"):
                seg = "".join(buf).strip()
                parts.append((pending_op, seg))
                buf = []
                pending_op = pair
                i += 2
                continue

        buf.append(ch)
        i += 1

    tail_seg = "".join(buf).strip()
    parts.append((pending_op, tail_seg))

    if len(parts) <= 1 or any(not seg for _, seg in parts):
        return [(None, clean)]
    return parts


def _build_windows_powershell_script(clean_cmd: str) -> str:
    """
    Wrap a host command for Windows PowerShell 5.1 (`-NoProfile`):
    forces UTF-8 console encoding, removes conflicting `curl`/`wget` aliases,
    guards against the Microsoft Store `WindowsApps\\python3.exe` stub,
    translates top-level `&&`/`||` chains into PS 5.1 control flow checking both `$?` and `$LASTEXITCODE`,
    and propagates accurate exit codes.
    """
    chain = _split_unquoted_shell_chain(clean_cmd)
    if len(chain) > 1:
        lines: list[str] = [_WINDOWS_PS_PROLOGUE]
        for op, seg in chain:
            seg_block = (
                "$global:LASTEXITCODE = 0\n"
                f"{seg}\n"
                "$__ps_ok = $?\n"
                "$__ec = $LASTEXITCODE\n"
                "$__ok = ($__ps_ok -and ($null -eq $__ec -or $__ec -eq 0))"
            )
            if op is None:
                lines.append(seg_block)
            elif op == "&&":
                lines.append(f"if ($__ok) {{\n{seg_block}\n}}")
            elif op == "||":
                lines.append(f"if (-not $__ok) {{\n{seg_block}\n}}")
        lines.append(
            "if (-not $__ok) { exit $(if ($__ec) { $__ec } else { 1 }) } else { exit 0 }"
        )
        return "\n".join(lines)

    return (
        f"{_WINDOWS_PS_PROLOGUE}\n"
        "$global:LASTEXITCODE = 0\n"
        f"{clean_cmd}\n"
        "if (-not $?) { exit $(if ($LASTEXITCODE) { $LASTEXITCODE } else { 1 }) } "
        "elseif ($LASTEXITCODE) { exit $LASTEXITCODE }"
    )


def _score_russian_console_text(text: str) -> int:
    score = 0
    for ch in text:
        code = ord(ch)
        if 0x0410 <= code <= 0x044F:  # А-Я, а-я
            score += 2
        elif code in (0x0401, 0x0451):  # Ё, ё
            score += 1
        elif 0x2500 <= code <= 0x259F:  # Box-drawing & block elements
            score -= 6
        elif code >= 0x80:
            score -= 3
    return score


def _decode_console_bytes(raw: bytes) -> str:
    """
    Decode subprocess console bytes:
    1) Strict UTF-8 (stripping leading BOM `\\ufeff`).
    2) On Windows fallback: pick the cleanest Russian Cyrillic decoding between `cp866` and `cp1251`.
    3) Final fallback: UTF-8 with replacement characters.
    """
    if not raw:
        return ""
    try:
        text = raw.decode("utf-8")
        return text[1:] if text.startswith("\ufeff") else text
    except UnicodeDecodeError:
        pass

    if os.name == "nt":
        candidates: list[tuple[int, int, str]] = []
        for prio, enc in ((1, "cp866"), (0, "cp1251")):
            try:
                decoded = raw.decode(enc)
            except UnicodeDecodeError:
                continue
            candidates.append((_score_russian_console_text(decoded), prio, decoded))
        if candidates:
            candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
            best = candidates[0][2]
            return best[1:] if best.startswith("\ufeff") else best

    fallback = raw.decode("utf-8", errors="replace")
    return fallback[1:] if fallback.startswith("\ufeff") else fallback


async def _execute_host_run_command(
    *,
    command: str,
    workdir: str,
    timeout_sec: int,
    project_dir: Path,
    extra_dirs: Optional[list[Path]],
    run_state: Any,
) -> tuple[bool, str]:
    clean_cmd = str(command or "").strip()
    if not clean_cmd:
        raise ValueError("Параметр `command` не может быть пустым.")
    cwd = _resolve_host_command_cwd(workdir, project_dir, extra_dirs)
    clamped_timeout = max(
        1,
        min(
            OPENROUTER_HOST_CMD_MAX_TIMEOUT_SEC,
            int(timeout_sec or OPENROUTER_HOST_CMD_DEFAULT_TIMEOUT_SEC),
        ),
    )

    env = dict(os.environ)
    env["CUDA_VISIBLE_DEVICES"] = ""
    env["ORT_DISABLE_ALL_GPU"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"
    env["PYTHONUNBUFFERED"] = "1"

    # Prepend project `.venv`/`venv` Scripts/bin to PATH; keep sys.executable dir as last fallback
    bin_sub = "Scripts" if os.name == "nt" else "bin"
    venv_bins: list[str] = []
    seen_norm: set[str] = set()
    for base_d in (cwd, project_dir):
        for venv_name in (".venv", "venv"):
            cand = base_d / venv_name / bin_sub
            if cand.is_dir():
                s_bin = str(cand.resolve())
                norm_key = s_bin.lower() if os.name == "nt" else s_bin
                if norm_key not in seen_norm:
                    seen_norm.add(norm_key)
                    venv_bins.append(s_bin)
    cur_path = env.get("PATH") or env.get("Path") or ""
    if "Path" in env and "PATH" in env:
        env.pop("Path", None)
    sys_py_dir = str(Path(sys.executable).resolve().parent)
    path_parts: list[str] = list(venv_bins)
    if cur_path:
        path_parts.append(cur_path)
    existing_entries = {
        (p.strip().rstrip("\\/").lower() if os.name == "nt" else p.strip().rstrip("/"))
        for p in os.pathsep.join(path_parts).split(os.pathsep)
        if p.strip()
    }
    sys_py_norm = sys_py_dir.rstrip("\\/").lower() if os.name == "nt" else sys_py_dir.rstrip("/")
    if sys_py_dir and sys_py_norm not in existing_entries:
        path_parts.append(sys_py_dir)
    env["PATH"] = os.pathsep.join(path_parts)

    if os.name == "nt":
        ps_script = _build_windows_powershell_script(clean_cmd)
        argv = [
            "powershell",
            "-NoProfile",
            "-NonInteractive",
            "-ExecutionPolicy",
            "Bypass",
            "-Command",
            ps_script,
        ]
    else:
        argv = ["bash", "-lc", clean_cmd]

    proc = await asyncio.create_subprocess_exec(
        *argv,
        cwd=str(cwd),
        env=env,
        stdin=asyncio.subprocess.DEVNULL,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.PIPE,
        **config.subprocess_hidden_kwargs(),
    )
    run_state.process = proc

    t0 = time.monotonic()
    timed_out = False
    cancelled = False
    stdout_bytes = b""
    stderr_bytes = b""

    comm_task = asyncio.create_task(proc.communicate())
    try:
        while not comm_task.done():
            if run_state.cancelled:
                cancelled = True
                await _kill_process_tree(proc)
                break
            if (time.monotonic() - t0) >= clamped_timeout:
                timed_out = True
                await _kill_process_tree(proc)
                break
            done_set, _ = await asyncio.wait({comm_task}, timeout=0.15)
            if done_set:
                break
        if comm_task.done():
            try:
                stdout_bytes, stderr_bytes = comm_task.result()
            except Exception:
                stdout_bytes, stderr_bytes = b"", b""
        else:
            comm_task.cancel()
            try:
                await comm_task
            except (asyncio.CancelledError, Exception):
                pass
    finally:
        if run_state.process is proc:
            run_state.process = None

    elapsed_ms = int(round((time.monotonic() - t0) * 1000))
    out_str = _decode_console_bytes(stdout_bytes)
    err_str = _decode_console_bytes(stderr_bytes)

    if cancelled:
        return False, f"[Команда прервана пользователем после {elapsed_ms} мс]"

    rc = proc.returncode if proc.returncode is not None else -1
    ok = (not cancelled and not timed_out and rc == 0)

    parts: list[str] = [
        f"exit_code={rc} · {elapsed_ms} мс"
        + (f" · TIMEOUT ({clamped_timeout} с)" if timed_out else "")
    ]
    if out_str.strip():
        parts.append("STDOUT:\n" + out_str)
    if err_str.strip():
        parts.append("STDERR:\n" + err_str)
    joined = "\n\n".join(parts)
    if len(joined) > OPENROUTER_HOST_CMD_MAX_OUTPUT_CHARS:
        half = OPENROUTER_HOST_CMD_MAX_OUTPUT_CHARS // 2
        joined = (
            joined[:half]
            + f"\n\n…[вывод сокращён, всего {len(joined)} симв.]…\n\n"
            + joined[-half:]
        )
    return ok, joined


def _summarize_tool_call(tool_name: str, args: dict[str, Any]) -> tuple[str, str]:
    t = str(tool_name or "").strip()
    if t == "read_file":
        p = str(args.get("path") or "")
        return "Чтение файла", p
    if t == "list_dir":
        p = str(args.get("directory_path") or ".")
        return "Просмотр папки", p
    if t == "find_by_name":
        pat = str(args.get("pattern") or "*")
        return "Поиск файлов", pat
    if t == "grep_search":
        q = str(args.get("query") or "")
        return "Поиск по коду", q[:80]
    if t == "write_file":
        p = str(args.get("path") or "")
        return "Запись файла", p
    if t == "edit_file":
        p = str(args.get("path") or "")
        return "Правка файла", p
    if t == "export_document":
        fn = str(args.get("filename") or args.get("format") or "document")
        return "Экспорт документа", fn
    if t == "agent_docs_search":
        q = str(args.get("query") or "")
        return "Поиск по базе агента", q[:80]
    if t == "agent_docs_read":
        ref = str(args.get("section_key") or args.get("chunk_id") or "")
        return "Чтение доки агента", ref[:80]
    if t == "agent_docs_list_sections":
        fq = str(args.get("filter_query") or "")
        return "Оглавление агента", fq[:80]
    if t == "agent_mcp_call":
        act = str(args.get("action") or "list_tools")
        tn = str(args.get("tool_name") or args.get("agent_id") or "")
        return "Внешний MCP агента", f"{act} {tn}".strip()[:80]
    if t in ("run_command", "sandbox_exec"):
        cmd = str(args.get("command") or "").strip().splitlines()[0] if args.get("command") else ""
        return ("Команда в Docker" if t == "sandbox_exec" else "Команда в терминале"), cmd[:90]
    if t in ("host_service_ctl", "sandbox_service_ctl"):
        act = str(args.get("action") or "status")
        nm = str(args.get("name") or "app")
        return ("Сервис Docker" if t == "sandbox_service_ctl" else "Фоновый сервис"), f"{act} {nm}"
    if t == "sandbox_reset":
        return "Сброс песочницы", "Docker reset"
    return t, ""


_SAFE_ENV_TEMPLATE_NAMES: frozenset[str] = frozenset(
    {".env.example", ".env.sample", ".env.template"}
)


def _is_protected_env_path(raw_path: str) -> bool:
    """Block direct read/write of live `.env*` secret files by external OpenRouter models (allow `.env.example`/`.sample`/`.template`)."""
    clean = str(raw_path or "").strip().replace("\\", "/")
    if not clean:
        return False
    basename = clean.rstrip("/").rsplit("/", 1)[-1].lower()
    if basename in _SAFE_ENV_TEMPLATE_NAMES:
        return False
    return basename == ".env" or basename.startswith(".env.")


async def _execute_agent_tool(
    *,
    tool_name: str,
    arguments: dict[str, Any],
    allowed_tool_names: set[str],
    files_run_ctx: Optional[workspace_mcp.ResolvedFilesRun],
    sandbox_run_ctx: Optional[sandbox_service.ResolvedSandboxRun],
    owner_ref_for_exports: Any,
    chat_id: str,
    project_name: str,
    project_dir: Optional[Path],
    extra_dirs: Optional[list[Path]],
    user: dict[str, Any],
    run_state: Any,
    active_agent_ids: Optional[list[str]] = None,
) -> tuple[bool, str]:
    """Execute one RBAC-validated tool call and return `(ok, result_text)`."""
    if tool_name not in allowed_tool_names:
        return (
            False,
            f"Ошибка прав доступа: инструмент `{tool_name}` запрещён в текущем режиме вкладки.",
        )

    try:
        if tool_name in ("agent_docs_search", "agent_docs_read", "agent_docs_list_sections", "agent_mcp_call"):
            from . import agents_service

            res_txt = await agents_service.execute_agent_tool(
                tool_name,
                arguments,
                user=user,
                active_agent_ids=list(active_agent_ids or []),
            )
            return True, res_txt

        if tool_name == "export_document":
            exports_dir = await asyncio.to_thread(
                doc_generator.resolve_chat_exports_dir,
                owner_ref_for_exports,
                chat_id,
                create=True,
            )
            res = await asyncio.to_thread(
                doc_generator.export_document_to_dir,
                exports_dir,
                filename=str(arguments.get("filename") or ""),
                fmt=str(arguments.get("format") or ""),
                content=str(arguments.get("content") or ""),
                title=str(arguments.get("title") or ""),
                style_preset=str(arguments.get("style_preset") or "standard"),
                page_orientation=str(arguments.get("page_orientation") or "portrait"),
                page_numbers=bool(arguments.get("page_numbers", True)),
                table_borders=str(arguments.get("table_borders") or "auto"),
                sheets=arguments.get("sheets"),
                caption=str(arguments.get("caption") or ""),
            )
            txt = (
                f"Документ успешно создан: `{res['filename']}` ({res['size_bytes']} байт, формат `{res['format']}`).\n"
                f"URI: `{res['file_uri']}`\n"
                f"Готовая карточка для ответа пользователю:\n{res['card_markdown']}"
            )
            return True, txt

        if tool_name == "read_file":
            if files_run_ctx is None:
                raise PermissionError("Контекст файлов проекта недоступен.")
            raw_path = str(arguments.get("path") or "")
            if _is_protected_env_path(raw_path):
                raise PermissionError(
                    f"Прямое чтение `{raw_path}` внешним OpenRouter-агентом запрещено политикой защиты секретов. "
                    "Используйте `.env.example` или вкладку «🔐 .env и секреты» в ZeroHub."
                )
            res_txt = await asyncio.to_thread(
                workspace_mcp._sync_read_file,
                files_run_ctx,
                path=raw_path,
                start_line=int(arguments.get("start_line") or 1),
                end_line=int(arguments.get("end_line") or 400),
            )
            return True, res_txt

        if tool_name == "list_dir":
            if files_run_ctx is None:
                raise PermissionError("Контекст файлов проекта недоступен.")
            res_txt = await asyncio.to_thread(
                workspace_mcp._sync_list_dir,
                files_run_ctx,
                directory_path=str(arguments.get("directory_path") or "."),
                recursive=bool(arguments.get("recursive", False)),
            )
            return True, res_txt

        if tool_name == "find_by_name":
            if files_run_ctx is None:
                raise PermissionError("Контекст файлов проекта недоступен.")
            res_txt = await asyncio.to_thread(
                workspace_mcp._sync_find_by_name,
                files_run_ctx,
                pattern=str(arguments.get("pattern") or "*"),
                directory_path=str(arguments.get("directory_path") or "."),
                max_results=int(arguments.get("max_results") or 100),
            )
            return True, res_txt

        if tool_name == "grep_search":
            if files_run_ctx is None:
                raise PermissionError("Контекст файлов проекта недоступен.")
            res_txt = await asyncio.to_thread(
                workspace_mcp._sync_grep_search,
                files_run_ctx,
                query=str(arguments.get("query") or ""),
                path=str(arguments.get("path") or "."),
                is_regex=bool(arguments.get("is_regex", False)),
                case_insensitive=bool(arguments.get("case_insensitive", False)),
                include_glob=str(arguments.get("include_glob") or ""),
                max_results=int(arguments.get("max_results") or 80),
            )
            return True, res_txt

        if tool_name == "write_file":
            if files_run_ctx is None or not files_run_ctx.can_write or files_run_ctx.project_dir is None:
                raise PermissionError("Запись файлов запрещена в текущем режиме доступа.")
            raw_path = str(arguments.get("path") or "")
            if _is_protected_env_path(raw_path):
                raise PermissionError(
                    f"Прямая запись `{raw_path}` внешним OpenRouter-агентом запрещена политикой защиты секретов. "
                    "Редактируйте переменные во вкладке «🔐 .env и секреты» либо обновите `.env.example`."
                )
            if not workspace_mcp.is_safe_workspace_write_target(
                raw_path,
                files_run_ctx.project_dir,
                extra_dirs=extra_dirs,
            ):
                raise PermissionError(
                    f"Запись в `{raw_path}` заблокирована политикой безопасности проекта (вне рабочей папки, `.git`, симлинк или защищённый файл)."
                )
            res_txt = await asyncio.to_thread(
                workspace_mcp._sync_write_file,
                files_run_ctx,
                path=raw_path,
                content=str(arguments.get("content") or ""),
                overwrite=bool(arguments.get("overwrite", True)),
            )
            return True, res_txt

        if tool_name == "edit_file":
            if files_run_ctx is None or not files_run_ctx.can_write or files_run_ctx.project_dir is None:
                raise PermissionError("Редактирование файлов запрещено в текущем режиме доступа.")
            raw_path = str(arguments.get("path") or "")
            if _is_protected_env_path(raw_path):
                raise PermissionError(
                    f"Прямое редактирование `{raw_path}` внешним OpenRouter-агентом запрещено политикой защиты секретов. "
                    "Редактируйте переменные во вкладке «🔐 .env и секреты» либо обновите `.env.example`."
                )
            if not workspace_mcp.is_safe_workspace_write_target(
                raw_path,
                files_run_ctx.project_dir,
                extra_dirs=extra_dirs,
            ):
                raise PermissionError(
                    f"Редактирование `{raw_path}` заблокировано политикой безопасности проекта (вне рабочей папки, `.git`, симлинк или защищённый файл)."
                )
            res_txt = await asyncio.to_thread(
                workspace_mcp._sync_edit_file,
                files_run_ctx,
                path=raw_path,
                target=str(arguments.get("target") or ""),
                replacement=str(arguments.get("replacement") or ""),
                replace_all=bool(arguments.get("replace_all", False)),
            )
            return True, res_txt

        if tool_name == "sandbox_exec":
            if sandbox_run_ctx is None:
                raise PermissionError("Docker-песочница недоступна в текущем режиме.")
            sbx_res = await sandbox_service.execute_sandbox_exec(
                sandbox_run_ctx,
                command=str(arguments.get("command") or ""),
                workdir=str(arguments.get("workdir") or "."),
                timeout_sec=int(arguments.get("timeout_sec") or 60),
            )
            return bool(sbx_res.get("ok", True)), str(
                sbx_res.get("text") or json.dumps(sbx_res, ensure_ascii=False)
            )

        if tool_name == "sandbox_service_ctl":
            if sandbox_run_ctx is None:
                raise PermissionError("Docker-песочница недоступна в текущем режиме.")
            sbx_res = await sandbox_service.execute_sandbox_service_ctl(
                sandbox_run_ctx,
                action=str(arguments.get("action") or "status"),
                name=str(arguments.get("name") or "app"),
                command=str(arguments.get("command") or ""),
                workdir=str(arguments.get("workdir") or "."),
                port=int(arguments["port"]) if arguments.get("port") is not None else None,
                tail_lines=int(arguments.get("tail_lines") or 80),
            )
            return bool(sbx_res.get("ok", True)), str(
                sbx_res.get("text") or json.dumps(sbx_res, ensure_ascii=False)
            )

        if tool_name == "sandbox_reset":
            if sandbox_run_ctx is None:
                raise PermissionError("Docker-песочница недоступна в текущем режиме.")
            sbx_res = await sandbox_service.execute_sandbox_reset(sandbox_run_ctx)
            return bool(sbx_res.get("ok", True)), str(
                sbx_res.get("text") or json.dumps(sbx_res, ensure_ascii=False)
            )

        if tool_name == "run_command":
            if project_dir is None or not host_service_manager.is_user_host_eligible(user):
                raise PermissionError("Хостовый терминал недоступен в текущем режиме.")
            cmd_ok, cmd_out = await _execute_host_run_command(
                command=str(arguments.get("command") or ""),
                workdir=str(arguments.get("workdir") or "."),
                timeout_sec=int(arguments.get("timeout_sec") or OPENROUTER_HOST_CMD_DEFAULT_TIMEOUT_SEC),
                project_dir=project_dir,
                extra_dirs=extra_dirs,
                run_state=run_state,
            )
            return cmd_ok, cmd_out

        if tool_name == "host_service_ctl":
            if project_dir is None or not host_service_manager.is_user_host_eligible(user):
                raise PermissionError("Управление хостовыми сервисами недоступно в текущем режиме.")
            svc_res = await asyncio.to_thread(
                host_service_manager.HOST_SERVICE_MANAGER.control_service,
                project_name=project_name,
                project_dir=project_dir,
                action=str(arguments.get("action") or "status"),
                name=str(arguments.get("name") or "app"),
                command=str(arguments.get("command") or ""),
                workdir=str(arguments.get("workdir") or "."),
                port=int(arguments["port"]) if arguments.get("port") is not None else None,
                replace=bool(arguments.get("replace", False)),
                tail_lines=int(arguments.get("tail_lines") or 40),
                user=user,
                extra_dirs=extra_dirs,
            )
            return bool(svc_res.get("ok", True)), json.dumps(
                svc_res, ensure_ascii=False, indent=2
            )

        return False, f"Неизвестный инструмент: `{tool_name}`"
    except Exception as exc:
        return False, f"Ошибка выполнения `{tool_name}`: {exc}"


# ---------------------------------------------------------------------------
# 5. Streaming `<think>...</think>` Parser & OpenRouter SSE Transport
# ---------------------------------------------------------------------------


class _InlineThinkParser:
    """
    Streaming parser for inline `<think>...</think>` blocks at the start of `delta.content`.
    Handles tags split arbitrarily across SSE chunks without buffering normal content.
    """

    _OPEN_TAG = "<think>"
    _CLOSE_TAG = "</think>"

    def __init__(self) -> None:
        self._state = "start"  # "start" | "in_think" | "body"
        self._buf = ""
        self.ended_in_unclosed_think = False

    def feed(self, chunk: str) -> tuple[str, str]:
        """Return `(thinking_delta, visible_text_delta)`."""
        if not chunk:
            return "", ""
        if self._state == "body":
            return "", chunk

        think_parts: list[str] = []
        vis_parts: list[str] = []
        self._buf += chunk

        while self._buf:
            if self._state == "start":
                # Allow leading whitespace before <think>
                stripped = self._buf.lstrip(" \t\r\n")
                if not stripped:
                    # Wait for first non-whitespace char (keep up to 16 spaces buffered)
                    if len(self._buf) > 16:
                        vis_parts.append(self._buf)
                        self._buf = ""
                        self._state = "body"
                    break
                low = stripped.lower()
                if low.startswith(self._OPEN_TAG):
                    self._buf = stripped[len(self._OPEN_TAG) :]
                    self._state = "in_think"
                    continue
                if self._OPEN_TAG.startswith(low):
                    # Potential partial `<think>` prefix at start of stream
                    break
                # Definitely not `<think>` — emit everything buffered as normal content
                vis_parts.append(self._buf)
                self._buf = ""
                self._state = "body"
                break

            if self._state == "in_think":
                low = self._buf.lower()
                close_idx = low.find(self._CLOSE_TAG)
                if close_idx >= 0:
                    if close_idx > 0:
                        think_parts.append(self._buf[:close_idx])
                    after = self._buf[close_idx + len(self._CLOSE_TAG) :]
                    # Trim single leading newline after </think>
                    if after.startswith("\r\n"):
                        after = after[2:]
                    elif after.startswith("\n"):
                        after = after[1:]
                    self._buf = ""
                    self._state = "body"
                    if after:
                        vis_parts.append(after)
                    break
                # Keep tail of up to len("</think>") - 1 chars in case closing tag spans chunks
                keep = len(self._CLOSE_TAG) - 1
                if len(self._buf) > keep:
                    think_parts.append(self._buf[:-keep])
                    self._buf = self._buf[-keep:]
                break

        return "".join(think_parts), "".join(vis_parts)

    def flush(self) -> tuple[str, str]:
        was_in_think = self._state == "in_think"
        if was_in_think:
            self.ended_in_unclosed_think = True
        if not self._buf:
            self._state = "body"
            return "", ""
        rem = self._buf
        self._buf = ""
        self._state = "body"
        if was_in_think:
            return rem, ""
        return "", rem


def _extract_reasoning_from_delta(delta: dict[str, Any]) -> str:
    parts: list[str] = []
    for key in ("reasoning", "reasoning_content"):
        val = delta.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    if not parts:
        details = delta.get("reasoning_details")
        if isinstance(details, list):
            for item in details:
                if isinstance(item, dict):
                    txt = item.get("text") or item.get("summary") or ""
                    if isinstance(txt, str) and txt:
                        parts.append(txt)
                elif isinstance(item, str) and item:
                    parts.append(item)
    return "".join(parts)


def _openrouter_sse_worker(
    *,
    api_key: str,
    payload: dict[str, Any],
    proxy_url: Any,
    timeout: float,
    cancel_event: threading.Event,
    loop: asyncio.AbstractEventLoop,
    queue: asyncio.Queue[tuple[str, Any]],
) -> None:
    """Blocking stdlib urllib SSE reader running inside a dedicated daemon thread."""
    url = f"{openrouter_service.OPENROUTER_API_BASE}/chat/completions"
    headers = {
        "Accept": "text/event-stream",
        "Content-Type": "application/json",
        "Authorization": f"Bearer {api_key}",
        "User-Agent": "AntigravityHub/179",
        "HTTP-Referer": f"http://127.0.0.1:{config.HUB_PORT}",
        "X-Title": "ZeroHub",
    }
    body_bytes = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=body_bytes, headers=headers, method="POST")
    opener = openrouter_service._build_url_opener(proxy_url)

    def _emit(kind: str, data: Any) -> None:
        try:
            loop.call_soon_threadsafe(queue.put_nowait, (kind, data))
        except RuntimeError:
            pass

    resp: Any = None
    try:
        if cancel_event.is_set():
            _emit("cancelled", None)
            return
        resp = opener.open(req, timeout=timeout)
        status_code = int(getattr(resp, "status", 200) or 200)
        if status_code >= 400:
            raw_err = resp.read().decode("utf-8", errors="replace")
            try:
                parsed_err = json.loads(raw_err) if raw_err.strip() else {}
            except Exception:
                parsed_err = {"error": {"message": raw_err.strip() or f"HTTP {status_code}"}}
            _emit("http_error", (status_code, parsed_err if isinstance(parsed_err, dict) else {}))
            return

        watcher_done = threading.Event()

        def _watch_until_done() -> None:
            while not watcher_done.is_set():
                if cancel_event.wait(0.12):
                    try:
                        if resp is not None:
                            resp.close()
                    except Exception:
                        pass
                    return

        watcher = threading.Thread(target=_watch_until_done, daemon=True)
        watcher.start()
        try:
            while True:
                if cancel_event.is_set():
                    _emit("cancelled", None)
                    return
                raw_line = resp.readline()
                if not raw_line:
                    break
                if cancel_event.is_set():
                    _emit("cancelled", None)
                    return
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line or line.startswith(":"):
                    continue
                if line.startswith("data:"):
                    data_str = line[5:].strip()
                    if not data_str:
                        continue
                    if data_str == "[DONE]":
                        break
                    try:
                        chunk_obj = json.loads(data_str)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(chunk_obj, dict):
                        if chunk_obj.get("error"):
                            _emit("stream_error", chunk_obj)
                            return
                        _emit("chunk", chunk_obj)
        finally:
            watcher_done.set()
            try:
                resp.close()
            except Exception:
                pass
        _emit("eof", None)
    except urllib.error.HTTPError as exc:
        try:
            status_code = int(exc.code or 500)
            raw_err = ""
            try:
                raw_err = exc.read().decode("utf-8", errors="replace")
            except Exception:
                raw_err = str(exc.reason or "")
            try:
                parsed_err = json.loads(raw_err) if raw_err.strip() else {}
                if not isinstance(parsed_err, dict):
                    parsed_err = {"error": {"message": str(parsed_err)}}
            except Exception:
                parsed_err = {"error": {"message": raw_err.strip() or f"HTTP {status_code}"}}
            _emit("http_error", (status_code, parsed_err))
        finally:
            try:
                exc.close()
            except Exception:
                pass
    except Exception as exc:
        if cancel_event.is_set():
            _emit("cancelled", None)
        else:
            _emit("net_error", str(exc))


async def _iter_openrouter_sse_round(
    *,
    api_key: str,
    payload: dict[str, Any],
    proxy_url: Any,
    run_state: Any,
    timeout: float = OPENROUTER_SSE_TIMEOUT_SEC,
) -> AsyncIterator[tuple[str, Any]]:
    """Async iterator bridging `_openrouter_sse_worker` with instant cancellation support."""
    loop = asyncio.get_running_loop()
    queue: asyncio.Queue[tuple[str, Any]] = asyncio.Queue()
    cancel_event = threading.Event()

    worker = threading.Thread(
        target=_openrouter_sse_worker,
        kwargs={
            "api_key": api_key,
            "payload": payload,
            "proxy_url": proxy_url,
            "timeout": timeout,
            "cancel_event": cancel_event,
            "loop": loop,
            "queue": queue,
        },
        daemon=True,
    )
    worker.start()

    try:
        while True:
            if run_state.cancelled:
                cancel_event.set()
                yield ("cancelled", None)
                return
            try:
                kind, data = await asyncio.wait_for(queue.get(), timeout=0.15)
            except asyncio.TimeoutError:
                if run_state.cancelled:
                    cancel_event.set()
                    yield ("cancelled", None)
                    return
                if not worker.is_alive() and queue.empty():
                    yield ("eof", None)
                    return
                continue
            yield (kind, data)
            if kind in ("eof", "http_error", "stream_error", "net_error", "cancelled"):
                return
    finally:
        cancel_event.set()


# ---------------------------------------------------------------------------
# 6. Main Streaming Turn Entrypoint (`stream_openrouter_turn`)
# ---------------------------------------------------------------------------


def _is_tools_unsupported_error(status_code: int, err_msg: str) -> bool:
    if status_code not in (400, 404, 422):
        return False
    low = (err_msg or "").lower()
    return any(
        k in low
        for k in (
            "tool",
            "function_call",
            "functions",
            "support tool",
            "no endpoints found that support tool",
        )
    )


def _is_reasoning_unsupported_error(status_code: int, err_msg: str) -> bool:
    if status_code not in (400, 422):
        return False
    low = (err_msg or "").lower()
    return "reasoning" in low or "effort" in low


def _is_image_unsupported_error(status_code: int, err_msg: str) -> bool:
    if status_code not in (400, 422):
        return False
    low = (err_msg or "").lower()
    return any(k in low for k in ("image", "vision", "multimodal", "image_url"))


_JSON_FENCE_RE = re.compile(
    r"^\s*```(?:json)?\s*\n?(.*?)\n?\s*```\s*$",
    re.DOTALL | re.IGNORECASE,
)
_TRAILING_COMMA_RE = re.compile(r",\s*([}\]])")
_INVALID_JSON_ESCAPE_RE = re.compile(r'\\(?:["\\/bfnrt]|u[0-9a-fA-F]{4})|\\')

_DSML_BLOCK_RE = re.compile(
    r"<(?:\s*(?:[｜|]DSML[｜|])?\s*)function_calls\s*>(.*?)</(?:\s*(?:[｜|]DSML[｜|])?\s*)function_calls\s*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_INVOKE_RE = re.compile(
    r"<(?:\s*(?:[｜|]DSML[｜|])?\s*)invoke\b(?P<attrs>[^>]*)>(?P<body>.*?)</(?:\s*(?:[｜|]DSML[｜|])?\s*)invoke\s*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_PARAM_RE = re.compile(
    r"<(?:\s*(?:[｜|]DSML[｜|])?\s*)parameter\b(?P<attrs>[^>]*)>(?P<val>.*?)</(?:\s*(?:[｜|]DSML[｜|])?\s*)parameter\s*>",
    re.DOTALL | re.IGNORECASE,
)
_DSML_ATTR_NAME_RE = re.compile(r"\bname\s*=\s*([\"'])(?P<val>[^\"']+)\1", re.IGNORECASE)
_DSML_ATTR_STRING_RE = re.compile(r"\bstring\s*=\s*([\"'])(?P<val>[^\"']+)\1", re.IGNORECASE)
_TOOL_CALL_TAG_RE = re.compile(
    r"<tool_call\s*>(.*?)</tool_call\s*>",
    re.DOTALL | re.IGNORECASE,
)
_DS_TOOL_CALLS_BLOCK_RE = re.compile(
    r"<[｜|]tool[▁_\s]calls[▁_\s]begin[｜|]>(.*?)<[｜|]tool[▁_\s]calls[▁_\s]end[｜|]>",
    re.DOTALL | re.IGNORECASE,
)
_DS_TOOL_CALL_ITEM_RE = re.compile(
    r"<[｜|]tool[▁_\s]call[▁_\s]begin[｜|]>(?P<body>.*?)<[｜|]tool[▁_\s]call[▁_\s]end[｜|]>",
    re.DOTALL | re.IGNORECASE,
)
_DS_TOOL_SEP_RE = re.compile(r"<[｜|]tool[▁_\s]sep[｜|]>", re.IGNORECASE)
_DS_ORPHAN_CALLS_TAG_RE = re.compile(
    r"<[｜|]tool[▁_\s]calls[▁_\s](?:begin|end)[｜|]>",
    re.IGNORECASE,
)
_RAW_TOOL_MARKUP_STRIP_PATTERNS: tuple[re.Pattern[str], ...] = (
    _DSML_BLOCK_RE,
    _DS_TOOL_CALLS_BLOCK_RE,
    _DS_TOOL_CALL_ITEM_RE,
    _TOOL_CALL_TAG_RE,
    re.compile(r"<(?:\s*(?:[｜|]DSML[｜|])?\s*)function_calls\s*>[\s\S]*$", re.IGNORECASE),
    re.compile(r"<[｜|]tool[▁_\s]calls?[▁_\s]begin[｜|]>[\s\S]*$", re.IGNORECASE),
    re.compile(r"<tool_call\s*>[\s\S]*$", re.IGNORECASE),
    _DS_ORPHAN_CALLS_TAG_RE,
    re.compile(r"</(?:\s*(?:[｜|]DSML[｜|])?\s*)function_calls\s*>", re.IGNORECASE),
    re.compile(r"</tool_call\s*>", re.IGNORECASE),
    re.compile(r"<[｜|]tool[▁_\s]call[▁_\s](?:begin|end)[｜|]>", re.IGNORECASE),
)
_OR_PROMISSORY_STATUS_PHRASES: tuple[str, ...] = (
    "сейчас изучу",
    "сейчас проверю",
    "сейчас прочитаю",
    "сейчас соберу",
    "сейчас подготовлю",
    "приступаю к анализу",
    "приступаю к изучению",
    "начинаю анализ",
    "соберу данные и вернусь",
    "вернусь с отчетом",
    "вернусь с подробным отчетом",
    "вернусь с результатом",
    "подготовлю подробный отчет",
    "подождите, я",
    "let me check",
    "let me read",
    "i will now inspect",
    "i'll analyze",
)


def _is_complete_json_object_str(raw: str) -> bool:
    s = str(raw or "").strip()
    if not (s.startswith("{") and s.endswith("}")):
        return False
    try:
        return isinstance(json.loads(s), dict)
    except Exception:
        return False


def _fix_invalid_json_backslashes(text: str) -> str:
    """
    Escape lone invalid backslashes (e.g. unescaped Windows paths `D:\\Project\\.venv\\Scripts\\python.exe`)
    while preserving valid JSON escape sequences (`\"`, `\\\\`, `\\/`, `\\b`, `\\f`, `\\n`, `\\r`, `\\t`, `\\uXXXX`).
    """
    return _INVALID_JSON_ESCAPE_RE.sub(
        lambda m: m.group(0) if len(m.group(0)) > 1 else r"\\",
        text,
    )


def _raw_decode_all_dicts(text: str) -> Optional[list[dict[str, Any]]]:
    dec = json.JSONDecoder()
    s = str(text or "").strip()
    if not s:
        return None
    idx = 0
    n = len(s)
    objs: list[dict[str, Any]] = []
    while idx < n:
        while idx < n and s[idx] in " \t\r\n":
            idx += 1
        if idx >= n:
            break
        try:
            val, end = dec.raw_decode(s, idx)
        except json.JSONDecodeError:
            return None
        if not isinstance(val, dict):
            return None
        objs.append(val)
        idx = end
    return objs if objs else None


def _parse_tool_arguments_resilient(
    raw_args_str: str,
) -> tuple[list[dict[str, Any]], str]:
    """
    Resilient parser for streamed tool-call JSON arguments:
      - Empty string -> `([{}], "")`.
      - Standard `json.loads` fast path.
      - Repairs markdown ```json fences, trailing commas before `}`/`]`, unescaped Windows backslashes,
        and concatenated JSON objects (`{"path":"a.py"}{"path":"b.py"}`) via `JSONDecoder.raw_decode`.
    """
    raw = str(raw_args_str or "").strip()
    if not raw:
        return [{}], ""

    first_err: Optional[Exception] = None
    try:
        loaded = json.loads(raw)
        if isinstance(loaded, dict):
            return [loaded], ""
        return [], "Аргументы инструмента должны быть JSON-объектом."
    except json.JSONDecodeError as exc:
        first_err = exc

    cand = raw
    fence_m = _JSON_FENCE_RE.match(cand)
    if fence_m:
        cand = fence_m.group(1).strip()
        if not cand:
            return [{}], ""

    repaired_bs = _fix_invalid_json_backslashes(cand)
    no_trailing_cand = _TRAILING_COMMA_RE.sub(r"\1", cand)
    no_trailing_bs = _TRAILING_COMMA_RE.sub(r"\1", repaired_bs)

    candidates: list[str] = []
    for c in (cand, repaired_bs, no_trailing_cand, no_trailing_bs):
        if c and c not in candidates:
            candidates.append(c)

    for c in candidates:
        try:
            loaded = json.loads(c)
            if isinstance(loaded, dict):
                return [loaded], ""
            return [], "Аргументы инструмента должны быть JSON-объектом."
        except json.JSONDecodeError:
            continue

    for c in candidates:
        multi = _raw_decode_all_dicts(c)
        if multi:
            return multi, ""

    return [], f"Некорректный JSON аргументов инструмента: {first_err}"


def _parse_deepseek_native_tool_call_body(
    body: str,
    allowed_tool_names: set[str],
    *,
    capture_disallowed_known_tools: bool = False,
) -> list[dict[str, Any]]:
    """
    Parse the inner body of one DeepSeek native `<｜tool▁call▁begin｜>...<｜tool▁call▁end｜>` call.
    Supports all 3 variants (fullwidth `｜`/`▁` and ASCII `|`/`_`):
      1) `function<sep><fn_name><sep><json>` or `function<sep><fn_name>\\n<json_or_fenced_json>`
      2) `<fn_name><sep><json_or_fenced_json>`
      3) Pure JSON `{"name": "...", "arguments": {...}}` (or `<fn_name>\\n<json_or_fenced_json>`)
    Accepts ONLY calls whose function name belongs to `allowed_tool_names`
    (or `allowed_tool_names | _KNOWN_TEXTUAL_TOOL_NAMES` when `capture_disallowed_known_tools=True`).
    """
    raw_body = str(body or "").strip()
    effective_names = (
        (set(allowed_tool_names) | _KNOWN_TEXTUAL_TOOL_NAMES)
        if capture_disallowed_known_tools
        else set(allowed_tool_names)
    )
    if not raw_body or not effective_names:
        return []

    parts = [p.strip() for p in _DS_TOOL_SEP_RE.split(raw_body)]
    calls: list[dict[str, Any]] = []

    def _emit_calls(fn_name: str, raw_args: Any) -> None:
        clean_fn = str(fn_name or "").strip()
        if not clean_fn or clean_fn not in effective_names:
            return
        args_dicts: list[dict[str, Any]] = []
        if isinstance(raw_args, dict):
            args_dicts = [raw_args]
        elif isinstance(raw_args, str):
            parsed_list, parse_err = _parse_tool_arguments_resilient(raw_args)
            if not parse_err and parsed_list:
                args_dicts = parsed_list
        elif raw_args is None:
            args_dicts = [{}]
        for a_dict in args_dicts:
            calls.append(
                {
                    "id": f"call_{secrets.token_hex(6)}",
                    "type": "function",
                    "function": {
                        "name": clean_fn,
                        "arguments": json.dumps(a_dict, ensure_ascii=False),
                    },
                }
            )

    def _parse_json_envelope(text_chunk: str) -> bool:
        parsed_objs, parse_err = _parse_tool_arguments_resilient(text_chunk)
        if parse_err or not parsed_objs:
            return False
        matched_any = False
        for obj in parsed_objs:
            fn_block = obj.get("function") if isinstance(obj.get("function"), dict) else {}
            fn_name = str(obj.get("name") or fn_block.get("name") or "").strip()
            if not fn_name:
                continue
            matched_any = True
            if "arguments" in obj:
                raw_fn_args = obj["arguments"]
            elif "parameters" in obj:
                raw_fn_args = obj["parameters"]
            elif "arguments" in fn_block:
                raw_fn_args = fn_block["arguments"]
            else:
                raw_fn_args = {}
            _emit_calls(fn_name, raw_fn_args)
        return matched_any

    if len(parts) >= 3:
        if parts[0].lower() in ("function", "tool", "call"):
            fn_name = parts[1].strip()
            raw_args_str = "\n".join(parts[2:]).strip()
        else:
            fn_name = parts[0].strip()
            raw_args_str = "\n".join(parts[1:]).strip()
        _emit_calls(fn_name, raw_args_str)
        return calls

    if len(parts) == 2:
        p0, p1 = parts[0], parts[1]
        if p0.lower() in ("function", "tool", "call"):
            if p1.startswith("{") or p1.startswith("```"):
                _parse_json_envelope(p1)
                return calls
            m_head = re.match(r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*(.*)$", p1, re.DOTALL)
            if m_head:
                _emit_calls(m_head.group(1), m_head.group(2).strip())
            return calls
        _emit_calls(p0, p1)
        return calls

    single = parts[0]
    if _parse_json_envelope(single):
        return calls
    m_head = re.match(
        r"^([A-Za-z_][A-Za-z0-9_.-]*)\s*(?:\n(.*)|(\{.*|```.*))$",
        single,
        re.DOTALL,
    )
    if m_head:
        tail_args = (m_head.group(2) if m_head.group(2) is not None else m_head.group(3) or "").strip()
        _emit_calls(m_head.group(1), tail_args)
    return calls


def _strip_any_raw_tool_markup(text: str) -> str:
    """Strip raw DSML, DeepSeek `<｜tool▁calls▁begin｜>`/`<｜tool▁call▁begin｜>`, and `<tool_call>` markup."""
    raw = str(text or "")
    if not raw:
        return ""
    cleaned = raw
    for pat in _RAW_TOOL_MARKUP_STRIP_PATTERNS:
        cleaned = pat.sub("", cleaned)
    if cleaned == raw:
        return raw
    return re.sub(r"\n{3,}", "\n\n", cleaned).strip()


def _normalize_openrouter_status_text(text: str) -> str:
    clean = re.sub(r"\[([^\]]+)\]\([^)]+\)", r"\1", text or "")
    clean = re.sub(r"[#>*_`~]+", " ", clean)
    clean = re.sub(r"\s+", " ", clean).strip().lower().replace("ё", "е")
    return clean


def detect_unfinished_openrouter_turn(
    accumulated_text: str,
    *,
    post_tool_text: str = "",
    finish_reason: str = "",
    had_tool_calls_in_turn: bool = False,
    had_thinking_in_turn: bool = False,
    ended_in_unclosed_think: bool = False,
) -> tuple[bool, str]:
    """
    Detect when a direct OpenRouter turn ended prematurely without a complete final report:
      - `unclosed_think`: stream ended inside an unclosed `<think>` with empty visible report
      - `empty_after_work`: empty text after tool calls, thinking, stripped raw tool markup, or `length`/`max_tokens` stop
      - `no_post_tool_report`: tool calls ran in this turn, but no visible text followed them
      - `truncated_length`: `finish_reason` is `length` / `max_tokens`
      - `truncated_syntax`: unclosed markdown code fence (odd ``` count)
      - `promissory_status`: short non-question answer ending on a promise to inspect/report later
    """
    norm_finish = str(finish_reason or "").strip().lower()
    acc_raw_orig = str(accumulated_text or "").rstrip()
    acc_clean = _strip_any_raw_tool_markup(acc_raw_orig).rstrip()
    post_clean = _strip_any_raw_tool_markup(str(post_tool_text or ""))
    stripped_acc_to_empty = bool(acc_raw_orig.strip() and not acc_clean.strip())

    if not acc_clean.strip():
        if ended_in_unclosed_think:
            return (True, "unclosed_think")
        if (
            had_tool_calls_in_turn
            or had_thinking_in_turn
            or stripped_acc_to_empty
            or norm_finish in ("length", "max_tokens")
        ):
            return (True, "empty_after_work")
        return (False, "")

    if had_tool_calls_in_turn and not post_clean.strip():
        if ended_in_unclosed_think:
            return (True, "unclosed_think")
        return (True, "no_post_tool_report")

    if norm_finish in ("length", "max_tokens"):
        return (True, "truncated_length")

    if acc_clean.upper().endswith("</TASK_PROFILE>"):
        return (False, "")

    if acc_clean.count("```") % 2 != 0:
        return (True, "truncated_syntax")

    segment = (post_clean if had_tool_calls_in_turn else acc_clean).strip()
    if 0 < len(segment) <= 900:
        seg_end = segment.rstrip("*_`»\"')]} ").rstrip()
        if not seg_end.endswith("?") and not segment.rstrip().endswith("```"):
            norm_seg = _normalize_openrouter_status_text(segment)
            if norm_seg:
                sentences = [
                    s.strip()
                    for s in re.split(r"(?<=[.!;])\s+", norm_seg)
                    if s.strip()
                ]
                recent_block = " ".join(sentences[-2:]) if sentences else norm_seg
                if any(phrase in recent_block for phrase in _OR_PROMISSORY_STATUS_PHRASES):
                    return (True, "promissory_status")

    return (False, "")


def _build_openrouter_auto_nudge_prompt(
    accumulated_text: str,
    *,
    reason: str,
    tools_enabled: bool,
) -> str:
    """Build focused Russian nudge instruction to recover truncated or unfinished OpenRouter turns."""
    partial = str(accumulated_text or "").rstrip()
    tail = partial[-400:] if partial else ""
    if reason in ("truncated_length", "truncated_syntax"):
        tail_clause = (
            f" Оборванный текст заканчивается на:\n«{tail}»\n"
            if tail
            else " "
        )
        return (
            "[СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА: ответ оборвался на полуслове или на незакрытом блоке кода."
            f"{tail_clause}"
            "Бесшовно продолжи текст РОВНО со следующего символа после хвоста — "
            "без повторов, извинений и вводных фраз, закрой незавершённые блоки и доведи отчёт до конца.]"
        )

    if reason == "unclosed_think":
        tool_clause = (
            " Не трать токены на повторные вызовы инструментов и рассуждения — сразу выведи готовый итог."
            if tools_enabled
            else " Вызовы инструментов отключены — опирайся на уже собранные в этом ходе данные."
        )
        tail_note = (
            f"\nПользователь уже видит текст, заканчивающийся на:\n«{tail}»\n"
            "Не повторяй уже выведенное."
            if tail
            else ""
        )
        return (
            "[СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА: предыдущий раунд полностью ушёл в незакрытый блок `<think>` "
            "без видимого ответа пользователю. "
            "НЕМЕДЛЕННО выведи полный готовый итоговый отчёт обычным видимым Markdown-текстом — "
            "СТРОГО БЕЗ тегов `<think>` / `</think>` и без повторных внутренних рассуждений, "
            f"сразу начиная с содержательного ответа по всем пунктам запроса.{tool_clause}"
            f"{tail_note}]"
        )

    reason_notes = {
        "empty_after_work": "предыдущий раунд завершился после работы/рассуждений без текстового ответа пользователю",
        "no_post_tool_report": "предыдущий раунд завершился сразу после вызова инструментов без итогового отчёта",
        "promissory_status": "предыдущий ответ остановился на промежуточном обещании без итогового результата",
    }
    reason_desc = reason_notes.get(
        reason, "предыдущий шаг завершился без полного итогового отчёта"
    )
    tool_clause = (
        " Если требуемое действие ещё не выполнено, сразу вызови нужный инструмент в этом же раунде; "
        "иначе немедленно выведи готовый итог."
        if tools_enabled
        else " Не вызывай инструменты — опирайся на уже собранные в этом ходе данные."
    )
    tail_note = (
        f"\nПользователь уже видит текст, заканчивающийся на:\n«{tail}»\n"
        "Не повторяй уже выведенное."
        if tail
        else ""
    )
    return (
        f"[СИСТЕМНОЕ ПРОДОЛЖЕНИЕ ХОДА: {reason_desc}. "
        "Фоновых процессов вне текущего хода нет — после окончания твоего ответа работа остановится. "
        "Немедленно, без извинений и промежуточных комментариев, выдай полный структурированный "
        f"итоговый отчёт по запросу пользователя на основе уже собранных данных.{tool_clause}"
        f"{tail_note}]"
    )


def _apply_openrouter_paragraph_stitch(existing_text: str, first_delta: str) -> str:
    """Ensure a clean `\\n\\n` boundary when stitching a post-tool or post-nudge text round."""
    if not existing_text or not first_delta:
        return first_delta
    if existing_text.endswith("\n\n") or first_delta.startswith("\n\n"):
        return first_delta
    if existing_text.endswith("\n") and first_delta.startswith("\n"):
        return first_delta
    if existing_text.endswith("\n") or first_delta.startswith("\n"):
        return "\n" + first_delta.lstrip(" ")
    return "\n\n" + first_delta.lstrip(" ")


def _extract_textual_tool_calls_fallback(
    text: str,
    allowed_tool_names: set[str],
    *,
    capture_disallowed_known_tools: bool = False,
) -> tuple[list[dict[str, Any]], str]:
    """
    Fallback interceptor for raw DeepSeek DSML (`<｜DSML｜function_calls>`, `<|DSML|function_calls>`,
    `<function_calls><invoke ...>`), Qwen/DeepSeek `<tool_call>{...}</tool_call>`, and native
    DeepSeek `<｜tool▁calls▁begin｜>...<｜tool▁call▁begin｜>...<｜tool▁call▁end｜><｜tool▁calls▁end｜>`
    blocks emitted as plain text when the upstream provider fails to parse structured `tool_calls`.
    Accepts ONLY calls whose function name belongs to `allowed_tool_names`
    (or `allowed_tool_names | _KNOWN_TEXTUAL_TOOL_NAMES` when `capture_disallowed_known_tools=True`).
    Returns `(extracted_tool_calls, cleaned_text)`.
    """
    raw = str(text or "")
    effective_names = (
        (set(allowed_tool_names) | _KNOWN_TEXTUAL_TOOL_NAMES)
        if capture_disallowed_known_tools
        else set(allowed_tool_names)
    )
    if not raw or not effective_names:
        return [], raw

    extracted: list[dict[str, Any]] = []
    strip_spans: list[tuple[int, int]] = []
    had_standalone_ds_item = False

    # 1) DSML / XML `<function_calls>` blocks
    for block_m in _DSML_BLOCK_RE.finditer(raw):
        block_inner = block_m.group(1) or ""
        block_calls: list[dict[str, Any]] = []
        for inv_m in _DSML_INVOKE_RE.finditer(block_inner):
            name_m = _DSML_ATTR_NAME_RE.search(inv_m.group("attrs") or "")
            if not name_m:
                continue
            fn_name = name_m.group("val").strip()
            if fn_name not in effective_names:
                continue
            params_dict: dict[str, Any] = {}
            inv_body = inv_m.group("body") or ""
            for p_m in _DSML_PARAM_RE.finditer(inv_body):
                p_attrs = p_m.group("attrs") or ""
                p_name_m = _DSML_ATTR_NAME_RE.search(p_attrs)
                if not p_name_m:
                    continue
                p_name = p_name_m.group("val").strip()
                p_raw_val = p_m.group("val")
                p_str_m = _DSML_ATTR_STRING_RE.search(p_attrs)
                if p_str_m and p_str_m.group("val").strip().lower() == "false":
                    try:
                        p_val: Any = json.loads(p_raw_val.strip())
                    except Exception:
                        p_val = p_raw_val
                else:
                    p_val = p_raw_val
                params_dict[p_name] = p_val
            block_calls.append(
                {
                    "id": f"call_{secrets.token_hex(6)}",
                    "type": "function",
                    "function": {
                        "name": fn_name,
                        "arguments": json.dumps(params_dict, ensure_ascii=False),
                    },
                }
            )
        if block_calls:
            extracted.extend(block_calls)
            strip_spans.append((block_m.start(), block_m.end()))

    # 2) `<tool_call>{...}</tool_call>` blocks
    for tc_m in _TOOL_CALL_TAG_RE.finditer(raw):
        if any(s <= tc_m.start() < e for s, e in strip_spans):
            continue
        inner = (tc_m.group(1) or "").strip()
        if not inner:
            continue
        parsed_objs, parse_err = _parse_tool_arguments_resilient(inner)
        if parse_err or not parsed_objs:
            continue
        tag_calls: list[dict[str, Any]] = []
        for obj in parsed_objs:
            fn_block = obj.get("function") if isinstance(obj.get("function"), dict) else {}
            fn_name = str(obj.get("name") or fn_block.get("name") or "").strip()
            if not fn_name or fn_name not in effective_names:
                continue
            if "arguments" in obj:
                raw_fn_args = obj["arguments"]
            elif "parameters" in obj:
                raw_fn_args = obj["parameters"]
            elif "arguments" in fn_block:
                raw_fn_args = fn_block["arguments"]
            else:
                raw_fn_args = {}

            args_dicts: list[dict[str, Any]] = []
            if isinstance(raw_fn_args, dict):
                args_dicts = [raw_fn_args]
            elif isinstance(raw_fn_args, str):
                sub_dicts, sub_err = _parse_tool_arguments_resilient(raw_fn_args)
                if not sub_err and sub_dicts:
                    args_dicts = sub_dicts
            elif raw_fn_args is None:
                args_dicts = [{}]

            for a_dict in args_dicts:
                tag_calls.append(
                    {
                        "id": f"call_{secrets.token_hex(6)}",
                        "type": "function",
                        "function": {
                            "name": fn_name,
                            "arguments": json.dumps(a_dict, ensure_ascii=False),
                        },
                    }
                )
        if tag_calls:
            extracted.extend(tag_calls)
            strip_spans.append((tc_m.start(), tc_m.end()))

    # 3) Native DeepSeek `<｜tool▁calls▁begin｜>...<｜tool▁calls▁end｜>` wrapper blocks
    for ds_blk_m in _DS_TOOL_CALLS_BLOCK_RE.finditer(raw):
        if any(s <= ds_blk_m.start() < e for s, e in strip_spans):
            continue
        blk_inner = ds_blk_m.group(1) or ""
        blk_calls: list[dict[str, Any]] = []
        for item_m in _DS_TOOL_CALL_ITEM_RE.finditer(blk_inner):
            blk_calls.extend(
                _parse_deepseek_native_tool_call_body(
                    item_m.group("body") or "",
                    allowed_tool_names,
                    capture_disallowed_known_tools=capture_disallowed_known_tools,
                )
            )
        if blk_calls:
            extracted.extend(blk_calls)
            strip_spans.append((ds_blk_m.start(), ds_blk_m.end()))

    # 4) Standalone DeepSeek `<｜tool▁call▁begin｜>...<｜tool▁call▁end｜>` blocks (outside matched wrappers)
    for item_m in _DS_TOOL_CALL_ITEM_RE.finditer(raw):
        if any(s <= item_m.start() < e for s, e in strip_spans):
            continue
        item_calls = _parse_deepseek_native_tool_call_body(
            item_m.group("body") or "",
            allowed_tool_names,
            capture_disallowed_known_tools=capture_disallowed_known_tools,
        )
        if item_calls:
            extracted.extend(item_calls)
            strip_spans.append((item_m.start(), item_m.end()))
            had_standalone_ds_item = True

    if not extracted:
        return [], raw

    # Remove matched markup spans in reverse order so offsets stay valid
    cleaned = raw
    for start_i, end_i in sorted(strip_spans, key=lambda pair: pair[0], reverse=True):
        cleaned = cleaned[:start_i] + cleaned[end_i:]
    if had_standalone_ds_item:
        cleaned = _DS_ORPHAN_CALLS_TAG_RE.sub("", cleaned)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned).strip()
    return extracted, cleaned


async def stream_openrouter_turn(
    *,
    chat_id: str,
    kind: str,
    project_name: str,
    model: str,
    access_mode: str,
    prompt: str,
    attachments: Optional[list[dict[str, Any]]] = None,
    history_messages: Optional[list[dict[str, Any]]] = None,
    compacted_summary: str = "",
    compacted_up_to_msg_id: int = 0,
    user: Optional[dict[str, Any]] = None,
    resolved_project_dir: Optional[Path] = None,
    execution_mode: str = "host",
    chat_title: str = "",
    project_scope_key: str = "",
    project_changelog: Optional[list[dict[str, Any]]] = None,
    recent_project_chats: Optional[list[dict[str, Any]]] = None,
    prev_chat_updated_at: str = "",
    referenced_chat_blocks: Optional[list[str]] = None,
    initial_content: str = "",
    initial_thinking: str = "",
    initial_tool_calls: Optional[list[dict[str, Any]]] = None,
    is_continue_turn: bool = False,
    extra_dirs: Optional[list[Path]] = None,
    disable_default_guardrails: bool = False,
    active_agents: Optional[list[dict[str, Any]]] = None,
) -> AsyncIterator[dict[str, Any]]:
    """
    Stream a full direct OpenRouter agent turn with SSE reasoning, RBAC tools,
    live cancellation, and exact per-user billing/telemetry logging (`purpose="agent_turn"`).
    """
    eff_user = dict(user or {"id": "admin", "username": "admin", "role": "admin"})
    user_id = str(eff_user.get("id") or "admin").strip()
    is_admin = str(eff_user.get("role") or "").strip().lower() == "admin"
    init_tools: list[dict[str, Any]] = [
        dict(tc) for tc in (initial_tool_calls or []) if isinstance(tc, dict)
    ]

    def _err_evt(msg: str, usage_obj: Optional[dict[str, Any]] = None) -> dict[str, Any]:
        ev: dict[str, Any] = {
            "type": "error",
            "error": msg,
            "content": initial_content or "",
            "thinking": initial_thinking or "",
            "tool_calls": init_tools,
        }
        if usage_obj:
            ev["usage"] = usage_obj
        return ev

    # 1) Parse and validate model spec (blocks `:batch` before any network call)
    try:
        slug, effort = parse_openrouter_model_spec(model)
    except ValueError as exc:
        yield _err_evt(str(exc))
        return

    # 2) Verify personal OpenRouter key & guardrails
    bundle = await database.get_user_openrouter_secret_bundle(user_id)
    if not bundle or not bundle.get("has_key") or not bundle.get("api_key"):
        yield _err_evt(
            "Личный ключ OpenRouter не подключён. Откройте карточку OpenRouter в левой панели, "
            "добавьте API-ключ `sk-or-v1-...` и повторите запрос."
        )
        return
    if not bundle.get("is_enabled"):
        yield _err_evt(
            "Персональный ключ OpenRouter сейчас поставлен на паузу. "
            "Включите его в окне OpenRouter, чтобы продолжить."
        )
        return

    api_key = str(bundle["api_key"]).strip()
    max_price_limit = max(0.0, float(bundle.get("max_price_per_m") or 0.0))
    daily_limit = max(0.0, float(bundle.get("daily_spend_limit_usd") or 0.0))
    sanitized_prompt_preview, _ = openrouter_service.sanitize_outbound_openrouter_text(
        str(prompt or "").strip()[:500]
    )

    # Pre-flight daily spend limit
    if daily_limit > 0.0:
        today_spend = await openrouter_service._compute_effective_today_spend_usd(bundle)
        if today_spend >= daily_limit:
            err_msg = (
                f"Ход заблокирован защитой ZeroHub: достигнут суточный лимит расходов "
                f"OpenRouter (${today_spend:.4f} из ${daily_limit:g} за сегодня UTC). "
                f"Увеличьте или отключите суточный потолок в окне OpenRouter."
            )
            log_row = await database.add_openrouter_log(
                user_id,
                chat_id=chat_id,
                chat_title=chat_title,
                project_name=project_name if kind == "project" else "",
                requested_model=slug,
                resolved_model="",
                status="blocked",
                finish_reason="guardrail_daily_limit",
                prompt_preview=sanitized_prompt_preview,
                error_text=err_msg,
                purpose="agent_turn",
                items_count=0,
            )
            await openrouter_service.notify_openrouter_user(user_id, log_entry=log_row)
            yield _err_evt(err_msg)
            return

    # Pre-flight max price per 1M tokens (use cached snapshot or catalog lookup if needed)
    cat_info = openrouter_service.lookup_cached_catalog_model_sync(slug)
    if cat_info is None and max_price_limit > 0.0:
        try:
            cat_info = await openrouter_service.lookup_catalog_model(slug)
        except Exception:
            cat_info = None

    if max_price_limit > 0.0 and cat_info is not None and not cat_info.get("is_dynamic_pricing"):
        in_p = float(cat_info.get("prompt_price_per_m") or 0.0)
        out_p = float(cat_info.get("completion_price_per_m") or 0.0)
        if in_p > max_price_limit or out_p > max_price_limit:
            err_msg = (
                f"Модель `{slug}` заблокирована ценовым фильтром пользователя: "
                f"вход ${in_p:g}/1M, выход ${out_p:g}/1M при потолке ${max_price_limit:g}/1M. "
                f"Выберите более доступную модель в каталоге OpenRouter или увеличьте потолок цены."
            )
            log_row = await database.add_openrouter_log(
                user_id,
                chat_id=chat_id,
                chat_title=chat_title,
                project_name=project_name if kind == "project" else "",
                requested_model=slug,
                resolved_model=slug,
                status="blocked",
                finish_reason="guardrail_max_price",
                prompt_preview=sanitized_prompt_preview,
                error_text=err_msg,
                purpose="agent_turn",
                items_count=0,
            )
            await openrouter_service.notify_openrouter_user(user_id, log_entry=log_row)
            yield _err_evt(err_msg)
            return

    # 3) Resolve project workspace, RBAC contour & extra dirs
    proj_dir: Optional[Path] = None
    validated_extra_dirs: list[Path] = []
    if kind == "project" and project_name:
        if resolved_project_dir is not None and Path(resolved_project_dir).is_dir():
            proj_dir = Path(resolved_project_dir).resolve()
        elif is_admin:
            proj_dir = resolve_project_dir(project_name)
        if not proj_dir or not proj_dir.is_dir():
            yield _err_evt(f"Папка проекта '{project_name}' не найдена или недоступна.")
            return
        for ed in extra_dirs or []:
            try:
                ed_p = Path(ed).resolve()
                if ed_p.is_dir() and ed_p != proj_dir and ed_p not in validated_extra_dirs:
                    validated_extra_dirs.append(ed_p)
            except OSError:
                continue

    eff_access = access_mode if kind == "project" else "read_only"
    if eff_access not in ("read_only", "write_files", "full_access"):
        eff_access = "read_only"

    host_eligible = host_service_manager.is_user_host_eligible(eff_user)
    raw_exec_mode = str(execution_mode or "host").strip().lower()
    if kind == "project" and eff_access == "full_access":
        if raw_exec_mode == "docker" or not host_eligible:
            execution_contour = "docker"
        else:
            execution_contour = "host"
    else:
        execution_contour = "files_only"

    # Determine deterministic owner for chat exports (`users/<owner_slug>/chats/<safe_cid>/exports`)
    owner_ref_for_exports: Any = eff_user
    try:
        chat_row = await database.get_chat(chat_id)
    except Exception:
        chat_row = None
    if isinstance(chat_row, dict):
        owner_id_db = str(chat_row.get("owner_id") or "").strip()
        if owner_id_db and owner_id_db != user_id:
            try:
                owner_user_obj = await database.get_user_by_id(owner_id_db)
                if owner_user_obj:
                    owner_ref_for_exports = owner_user_obj
            except Exception:
                pass

    # 4) Register active run in ACTIVE_RUNS (for stop button, file traffic light, and telemetry)
    prev_active_run = ACTIVE_RUNS.get(chat_id)
    run_state = register_chat_turn(
        chat_id,
        user_id=user_id,
        project_name=project_name if kind == "project" else "",
        chat_title=chat_title,
        access_mode=eff_access,
        scope_key=project_scope_key if kind == "project" else "",
        model=str(model or ""),
        engine="openrouter",
    )
    run_state.kind = kind
    run_state.project_dir = proj_dir
    run_state.workspace_dir = (
        proj_dir
        if proj_dir is not None
        else config.resolve_user_chat_sandbox_dir(owner_ref_for_exports, chat_id, create=True)
    )
    run_state.sandbox_allowed = bool(
        kind == "project" and eff_access == "full_access" and execution_contour == "docker"
    )
    run_state.host_allowed = bool(
        kind == "project"
        and eff_access == "full_access"
        and execution_contour == "host"
        and host_eligible
    )
    run_state.sandbox_network = (
        str(eff_user.get("sandbox_network") or "internet").strip().lower() or "internet"
    )
    run_state.extra_dirs = list(validated_extra_dirs)
    run_state.active_agent_ids = [
        str(a["id"]).strip()
        for a in (active_agents or [])
        if isinstance(a, dict) and str(a.get("id") or "").strip()
    ]
    run_state.accumulated_text = initial_content or ""
    run_state.accumulated_thinking = initial_thinking or ""
    run_state.tool_calls = list(init_tools)
    run_state.thinking_active = False

    # Build ResolvedFilesRun & ResolvedSandboxRun contexts directly for in-process tools
    files_run_ctx: Optional[workspace_mcp.ResolvedFilesRun] = None
    sandbox_run_ctx: Optional[sandbox_service.ResolvedSandboxRun] = None
    if kind == "project" and proj_dir is not None:
        max_mode = "host_full" if is_admin else str(eff_user.get("max_access_mode") or "write_files").strip().lower()
        can_write = bool(
            eff_access in ("write_files", "full_access")
            and (is_admin or max_mode in ("write_files", "docker_full", "host_full"))
        )
        is_shared_proj = workspace_mcp._is_within_dir(
            proj_dir, config.SHARED_PROJECTS_DIR.resolve(strict=False)
        )
        cand_uploads = config.resolve_chat_upload_dirs_for_turn(
            {"id": chat_id, "user_id": user_id},
            chat_id=chat_id,
            owner_username=str(eff_user.get("username") or ""),
            is_shared_project=is_shared_proj,
        )
        files_run_ctx = workspace_mcp.ResolvedFilesRun(
            user=eff_user,
            chat_id=chat_id,
            run_state=run_state,
            workspace_dir=proj_dir,
            project_dir=proj_dir,
            uploads_dir=cand_uploads[0] if cand_uploads else None,
            can_write=can_write,
            upload_dirs=tuple(cand_uploads),
        )
        if execution_contour == "docker" and eff_access == "full_access":
            sandbox_run_ctx = sandbox_service.ResolvedSandboxRun(
                user=eff_user,
                chat_id=chat_id,
                project_name=project_name,
                project_dir=proj_dir,
                sandbox_network=run_state.sandbox_network,
            )

    # 5) Determine tools availability (respecting catalog `supports_tools == False` auto-fallback)
    tools_payload, allowed_tool_names = build_agent_tools_for_turn(
        kind=kind,
        access_mode=eff_access,
        execution_contour=execution_contour,
        user=eff_user,
        has_project_dir=(proj_dir is not None),
        active_agents=active_agents,
    )
    use_tools = bool(tools_payload)
    if cat_info is not None and cat_info.get("supports_tools") is False:
        use_tools = False

    # 6) Assemble clean system prompt & messages
    project_hub_rules = ""
    project_pulse = ""
    if kind == "project" and proj_dir is not None:
        proj_mem_obj: Optional[dict[str, Any]] = None
        if project_scope_key:
            try:
                proj_mem_obj = await database.get_project_memory(
                    project_scope_key,
                    project_name=project_name,
                    owner_id=user_id,
                )
            except Exception:
                proj_mem_obj = None
        project_hub_rules = await asyncio.to_thread(
            lambda: config.read_project_hub_rules(
                proj_dir,
                access_mode=eff_access,
                disable_default_guardrails=disable_default_guardrails,
                project_memory=proj_mem_obj,
            )
        )
        project_pulse = build_project_pulse_block(
            project_name=project_name,
            chat_id=chat_id,
            is_first_turn=True,
            scope_key=project_scope_key,
            changelog=project_changelog,
            recent_chats=recent_project_chats,
            prev_chat_updated_at=prev_chat_updated_at,
        )

    def _make_sys_prompt(enabled: bool) -> str:
        return build_openrouter_agent_system_prompt(
            kind=kind,
            access_mode=eff_access,
            execution_contour=execution_contour,
            project_name=project_name,
            project_dir=proj_dir,
            extra_dirs=validated_extra_dirs,
            user_global_rules=str(eff_user.get("custom_rules") or ""),
            project_hub_rules=project_hub_rules,
            project_pulse_block=project_pulse,
            referenced_chat_blocks=None,
            agent_rules=str(bundle.get("agent_rules") or ""),
            compacted_summary=compacted_summary,
            allowed_tool_names=sorted(allowed_tool_names) if enabled else [],
            tools_enabled=enabled,
            active_agents=active_agents,
        )

    system_prompt = _make_sys_prompt(use_tools)

    messages, has_images = build_openrouter_messages(
        system_prompt=system_prompt,
        history_messages=history_messages,
        compacted_up_to_msg_id=int(compacted_up_to_msg_id or 0),
        current_prompt=prompt,
        attachments=attachments,
        is_continue_turn=is_continue_turn,
        initial_content=initial_content,
        initial_tool_calls=init_tools,
        referenced_chat_blocks=referenced_chat_blocks,
        kind=kind,
    )

    # Resolve outbound proxy
    try:
        proxy_url = await proxy_router.ensure_proxy_for_context("global")
    except proxy_router.ProxyRouteError as exc:
        ACTIVE_RUNS.pop(chat_id, None)
        yield _err_evt(str(exc))
        return

    # Cumulative telemetry across all agent tool rounds
    t_turn_start = time.perf_counter()
    total_prompt_tokens = 0
    total_completion_tokens = 0
    total_reasoning_tokens = 0
    total_cached_tokens = 0
    total_cost_usd = 0.0
    resolved_model_name = slug
    provider_name = ""
    last_generation_id = ""
    last_finish_reason = ""
    rounds_executed = 0

    use_reasoning = effort in ("low", "medium", "high")
    step_counter = max([int(tc.get("step") or tc.get("step_index") or 0) for tc in run_state.tool_calls] or [0])
    tools_unavailable_step_emitted = False

    def _next_seq() -> int:
        run_state.seq += 1
        return run_state.seq

    def _build_tools_unavailable_step() -> Optional[dict[str, Any]]:
        nonlocal step_counter, tools_unavailable_step_emitted
        if tools_unavailable_step_emitted:
            return None
        if not (kind == "project" and eff_access in ("write_files", "full_access") and bool(tools_payload)):
            return None
        tools_unavailable_step_emitted = True
        step_counter += 1
        diag_msg = (
            f"Модель «{slug}» (или её доступные провайдеры в OpenRouter) не поддерживает "
            f"function calling (tools), поэтому команды терминала и прямая запись файлов недоступны. "
            f"Выберите в каталоге OpenRouter модель со значком инструментов 🔧 "
            f"(например `deepseek/deepseek-chat-v3-0324`, `qwen/qwen3-coder`, `anthropic/claude-sonnet-4`)."
        )
        step_obj: dict[str, Any] = {
            "id": f"tools_unavailable_{secrets.token_hex(4)}",
            "step": step_counter,
            "step_index": step_counter,
            "tool": "tools_unavailable",
            "name": "tools_unavailable",
            "title": "Инструменты недоступны для модели",
            "summary": f"{slug} не поддерживает вызов инструментов (tools)",
            "status": "error",
            "parameters": {"model": slug, "access_mode": eff_access},
            "result_preview": diag_msg,
            "error": diag_msg,
        }
        run_state.tool_calls.append(step_obj)
        return step_obj

    def _build_usage_dict() -> dict[str, Any]:
        tot_tok = total_prompt_tokens + total_completion_tokens
        return {
            "input_tokens": total_prompt_tokens,
            "output_tokens": total_completion_tokens,
            "reasoning_tokens": total_reasoning_tokens,
            "thinking_tokens": total_reasoning_tokens,
            "cached_tokens": total_cached_tokens,
            "cache_read_tokens": total_cached_tokens,
            "total_tokens": tot_tok,
            "cost_usd": round(total_cost_usd, 6),
            "resolved_model": resolved_model_name,
            "provider_name": provider_name,
            "engine": "openrouter",
            "rounds": rounds_executed,
        }

    async def _persist_turn_log(*, status: str, error_text: str = "") -> None:
        latency_ms = max(1, int(round((time.perf_counter() - t_turn_start) * 1000)))
        resp_prev, _ = openrouter_service.sanitize_outbound_openrouter_text(
            (run_state.accumulated_text or "")[:600]
        )
        try:
            log_row = await database.add_openrouter_log(
                user_id,
                chat_id=chat_id,
                chat_title=chat_title,
                project_name=project_name if kind == "project" else "",
                requested_model=slug,
                resolved_model=resolved_model_name,
                provider_name=provider_name,
                generation_id=last_generation_id,
                prompt_tokens=total_prompt_tokens,
                completion_tokens=total_completion_tokens,
                reasoning_tokens=total_reasoning_tokens,
                cached_tokens=total_cached_tokens,
                cost_usd=round(total_cost_usd, 6),
                latency_ms=latency_ms,
                status=status,
                finish_reason=last_finish_reason or status,
                prompt_preview=sanitized_prompt_preview,
                response_preview=resp_prev,
                error_text=error_text,
                purpose="agent_turn",
                items_count=max(1, rounds_executed),
            )
            if total_cost_usd > 0.0:
                await database.deduct_user_openrouter_cached_spend(user_id, total_cost_usd)
            await openrouter_service.notify_openrouter_user(user_id, log_entry=log_row)
        except Exception:
            pass

    try:
        if not use_tools:
            unavail_step = _build_tools_unavailable_step()
            if unavail_step is not None:
                yield {"type": "tool_step", "step": dict(unavail_step), "seq": _next_seq()}

        effective_max_tool_rounds, effective_warn_remaining = resolve_openrouter_tool_round_budget(
            eff_access
        )
        readonly_tool_cache: dict[tuple[str, str], str] = {}
        consecutive_all_cached_rounds = 0

        downgraded_images = False
        tool_rounds_used = 0
        auto_nudges_used = 0
        synthesis_mode = False
        post_tool_text = ""
        had_any_thinking = bool((initial_thinking or "").strip())
        had_any_tools = bool(
            [
                tc
                for tc in init_tools
                if str(tc.get("name") or tc.get("tool") or "").strip() != "tools_unavailable"
            ]
        )
        stitch_next_vis_delta = bool((initial_content or "").strip())
        stitch_seamless = False
        turn_completed_cleanly = False
        max_loop_iterations = effective_max_tool_rounds + MAX_AGENT_AUTO_NUDGES + 10
        loop_iter = 0

        def _prepare_vis_delta(piece: str) -> str:
            nonlocal stitch_next_vis_delta, stitch_seamless
            if stitch_next_vis_delta:
                if not stitch_seamless:
                    piece = _apply_openrouter_paragraph_stitch(
                        run_state.accumulated_text, piece
                    )
                stitch_next_vis_delta = False
            stitch_seamless = False
            return piece

        while loop_iter < max_loop_iterations:
            loop_iter += 1
            if run_state.cancelled:
                await _persist_turn_log(status="ok" if rounds_executed > 0 else "error", error_text="cancelled")
                yield {
                    "type": "cancelled",
                    "content": run_state.accumulated_text,
                    "thinking": run_state.accumulated_thinking,
                    "tool_calls": list(run_state.tool_calls),
                    "usage": _build_usage_dict(),
                }
                return

            req_body: dict[str, Any] = {
                "model": slug,
                "messages": messages,
                "stream": True,
                "usage": {"include": True},
                "provider": {"allow_fallbacks": True},
            }
            if max_price_limit > 0.0:
                req_body["provider"]["max_price"] = {
                    "prompt": max_price_limit,
                    "completion": max_price_limit,
                }
            round_reasoning_effort = _resolve_openrouter_round_reasoning_effort(
                effort,
                use_reasoning=use_reasoning,
                synthesis_mode=synthesis_mode,
                auto_nudges_used=auto_nudges_used,
            )
            if round_reasoning_effort:
                req_body["reasoning"] = {"effort": round_reasoning_effort}
            if use_tools and tools_payload and not synthesis_mode:
                req_body["tools"] = tools_payload
                req_body["tool_choice"] = "auto"

            round_text_parts: list[str] = []
            round_text_start_len = len(run_state.accumulated_text)
            round_thinking_parts: list[str] = []
            round_thinking_start_len = len(run_state.accumulated_thinking)
            round_started_seamless = stitch_seamless
            round_reasoning_details: list[Any] = []
            round_tool_calls_by_idx: dict[int, dict[str, Any]] = {}
            tc_id_to_slot_idx: dict[str, int] = {}
            round_usage: dict[str, Any] = {}
            round_finish_reason = ""
            round_emitted_any = False
            think_parser = _InlineThinkParser()
            thinking_is_active_this_round = False

            retry_same_round = False
            fatal_error_msg = ""

            async for ev_kind, ev_data in _iter_openrouter_sse_round(
                api_key=api_key,
                payload=req_body,
                proxy_url=proxy_url,
                run_state=run_state,
            ):
                if ev_kind == "cancelled":
                    await _persist_turn_log(status="ok" if rounds_executed > 0 else "error", error_text="cancelled")
                    yield {
                        "type": "cancelled",
                        "content": run_state.accumulated_text,
                        "thinking": run_state.accumulated_thinking,
                        "tool_calls": list(run_state.tool_calls),
                        "usage": _build_usage_dict(),
                    }
                    return

                if ev_kind == "http_error":
                    st_code, err_payload = ev_data
                    err_msg = openrouter_service._extract_openrouter_error_message(
                        st_code, err_payload
                    )
                    # Transparent auto-fallbacks before any output has been emitted
                    if not round_emitted_any:
                        if use_tools and not synthesis_mode and _is_tools_unsupported_error(st_code, err_msg):
                            use_tools = False
                            system_prompt = _make_sys_prompt(False)
                            if messages and messages[0].get("role") == "system":
                                messages = [{"role": "system", "content": system_prompt}, *messages[1:]]
                            else:
                                messages = [{"role": "system", "content": system_prompt}, *messages]
                            unavail_step = _build_tools_unavailable_step()
                            if unavail_step is not None:
                                yield {"type": "tool_step", "step": dict(unavail_step), "seq": _next_seq()}
                            retry_same_round = True
                            break
                        if use_reasoning and round_reasoning_effort and _is_reasoning_unsupported_error(st_code, err_msg):
                            use_reasoning = False
                            retry_same_round = True
                            break
                        if has_images and not downgraded_images and _is_image_unsupported_error(st_code, err_msg):
                            messages = _strip_internal_or_downgrade_images(messages)
                            downgraded_images = True
                            retry_same_round = True
                            break
                    if st_code in (401, 402, 403):
                        openrouter_service.schedule_openrouter_live_refresh(
                            user_id, force=True, max_age_sec=15.0
                        )
                    if cat_info is None and st_code in (402, 404):
                        try:
                            cat_info = await openrouter_service.lookup_catalog_model(slug)
                        except Exception:
                            cat_info = None
                    fatal_error_msg = openrouter_service.format_openrouter_human_error(
                        st_code,
                        err_msg,
                        model_slug=slug,
                        cached_status=bundle.get("cached_status"),
                        catalog_info=cat_info,
                        max_price_limit=max_price_limit,
                    )
                    break

                if ev_kind == "stream_error":
                    stream_err_code = 502
                    if isinstance(ev_data, dict):
                        err_obj = ev_data.get("error")
                        if isinstance(err_obj, dict):
                            try:
                                parsed_code = int(err_obj.get("code") or 502)
                                if parsed_code >= 400:
                                    stream_err_code = parsed_code
                            except (TypeError, ValueError):
                                stream_err_code = 502
                    err_msg = openrouter_service._extract_openrouter_error_message(
                        stream_err_code, ev_data
                    )
                    if stream_err_code in (401, 402, 403):
                        openrouter_service.schedule_openrouter_live_refresh(
                            user_id, force=True, max_age_sec=15.0
                        )
                    if cat_info is None and stream_err_code in (402, 404):
                        try:
                            cat_info = await openrouter_service.lookup_catalog_model(slug)
                        except Exception:
                            cat_info = None
                    fatal_error_msg = openrouter_service.format_openrouter_human_error(
                        stream_err_code,
                        err_msg,
                        model_slug=slug,
                        cached_status=bundle.get("cached_status"),
                        catalog_info=cat_info,
                        max_price_limit=max_price_limit,
                    )
                    break

                if ev_kind == "net_error":
                    fatal_error_msg = f"Сетевая ошибка OpenRouter ({slug}): {ev_data}"
                    break

                if ev_kind == "eof":
                    break

                if ev_kind != "chunk" or not isinstance(ev_data, dict):
                    continue

                if ev_data.get("id"):
                    last_generation_id = str(ev_data["id"])
                if ev_data.get("model"):
                    resolved_model_name = str(ev_data["model"])
                if ev_data.get("provider"):
                    provider_name = str(ev_data["provider"])

                if isinstance(ev_data.get("usage"), dict) and ev_data["usage"]:
                    round_usage = ev_data["usage"]

                choices = ev_data.get("choices")
                if not isinstance(choices, list) or not choices:
                    continue
                ch0 = choices[0] if isinstance(choices[0], dict) else {}
                if ch0.get("finish_reason"):
                    round_finish_reason = str(ch0["finish_reason"])
                    last_finish_reason = round_finish_reason

                delta = ch0.get("delta") if isinstance(ch0.get("delta"), dict) else {}
                if not delta:
                    continue

                # 1) Explicit reasoning fields (`delta.reasoning` / `reasoning_content` / `reasoning_details`)
                raw_r_details = delta.get("reasoning_details")
                if isinstance(raw_r_details, list) and raw_r_details:
                    round_emitted_any = True
                    round_reasoning_details.extend(raw_r_details)
                r_delta = _extract_reasoning_from_delta(delta)
                if r_delta:
                    round_emitted_any = True
                    if not thinking_is_active_this_round:
                        thinking_is_active_this_round = True
                        run_state.thinking_active = True
                        yield {"type": "thinking_status", "active": True, "seq": _next_seq()}
                    round_thinking_parts.append(r_delta)
                    run_state.accumulated_thinking += r_delta
                    yield {
                        "type": "thinking_update",
                        "thinking": run_state.accumulated_thinking,
                        "seq": _next_seq(),
                    }

                # 2) Text content + inline `<think>...</think>` streaming parser
                raw_content = delta.get("content")
                if isinstance(raw_content, str) and raw_content:
                    think_piece, vis_piece = think_parser.feed(raw_content)
                    if think_piece:
                        round_emitted_any = True
                        if not thinking_is_active_this_round:
                            thinking_is_active_this_round = True
                            run_state.thinking_active = True
                            yield {"type": "thinking_status", "active": True, "seq": _next_seq()}
                        round_thinking_parts.append(think_piece)
                        run_state.accumulated_thinking += think_piece
                        yield {
                            "type": "thinking_update",
                            "thinking": run_state.accumulated_thinking,
                            "seq": _next_seq(),
                        }
                    if vis_piece:
                        round_emitted_any = True
                        if thinking_is_active_this_round:
                            thinking_is_active_this_round = False
                            run_state.thinking_active = False
                            yield {"type": "thinking_status", "active": False, "seq": _next_seq()}
                        vis_piece = _prepare_vis_delta(vis_piece)
                        round_text_parts.append(vis_piece)
                        run_state.accumulated_text += vis_piece
                        yield {
                            "type": "text_delta",
                            "delta": vis_piece,
                            "seq": _next_seq(),
                        }

                # 3) Incremental tool calls assembly (collision-safe for missing `index` and repeated `name`)
                tc_deltas = delta.get("tool_calls")
                if isinstance(tc_deltas, list):
                    for tc in tc_deltas:
                        if not isinstance(tc, dict):
                            continue
                        round_emitted_any = True
                        incoming_id = str(tc.get("id") or "").strip()
                        has_explicit_index = tc.get("index") is not None
                        raw_idx = 0
                        if has_explicit_index:
                            try:
                                raw_idx = int(tc["index"])
                            except (TypeError, ValueError):
                                has_explicit_index = False
                                raw_idx = 0

                        if incoming_id and incoming_id in tc_id_to_slot_idx:
                            tc_idx = tc_id_to_slot_idx[incoming_id]
                        else:
                            if not has_explicit_index and not incoming_id and round_tool_calls_by_idx:
                                tc_idx = max(round_tool_calls_by_idx.keys())
                            else:
                                tc_idx = raw_idx
                            existing_slot = round_tool_calls_by_idx.get(tc_idx)
                            if existing_slot is not None:
                                existing_pid = str(existing_slot.get("_provider_id") or "")
                                existing_name = str(existing_slot["function"].get("name") or "").strip()
                                existing_args = str(existing_slot["function"].get("arguments") or "")
                                collision_by_id = bool(
                                    incoming_id and existing_pid and incoming_id != existing_pid
                                )
                                collision_no_index = bool(
                                    not has_explicit_index
                                    and (
                                        (incoming_id and existing_name)
                                        or (existing_name and _is_complete_json_object_str(existing_args))
                                    )
                                )
                                if collision_by_id or collision_no_index:
                                    tc_idx = max(round_tool_calls_by_idx.keys(), default=-1) + 1

                        slot = round_tool_calls_by_idx.setdefault(
                            tc_idx,
                            {
                                "id": incoming_id or f"call_{secrets.token_hex(6)}",
                                "_provider_id": incoming_id,
                                "type": "function",
                                "function": {"name": "", "arguments": ""},
                            },
                        )
                        if incoming_id:
                            slot["id"] = incoming_id
                            slot["_provider_id"] = incoming_id
                            tc_id_to_slot_idx[incoming_id] = tc_idx
                        fn_obj = tc.get("function")
                        if isinstance(fn_obj, dict):
                            raw_fn_name = fn_obj.get("name")
                            if raw_fn_name:
                                incoming_name = str(raw_fn_name)
                                cur_name = str(slot["function"]["name"] or "")
                                if not cur_name:
                                    slot["function"]["name"] = incoming_name
                                elif cur_name != incoming_name:
                                    slot["function"]["name"] = cur_name + incoming_name
                            raw_fn_args = fn_obj.get("arguments")
                            if raw_fn_args is not None and raw_fn_args != "":
                                slot["function"]["arguments"] += str(raw_fn_args)

            if retry_same_round:
                continue

            # Flush any trailing buffered bytes in inline `<think>` parser
            tail_think, tail_vis = think_parser.flush()
            if tail_think:
                if not thinking_is_active_this_round:
                    thinking_is_active_this_round = True
                    run_state.thinking_active = True
                    yield {"type": "thinking_status", "active": True, "seq": _next_seq()}
                round_thinking_parts.append(tail_think)
                run_state.accumulated_thinking += tail_think
                yield {
                    "type": "thinking_update",
                    "thinking": run_state.accumulated_thinking,
                    "seq": _next_seq(),
                }
            if tail_vis:
                if thinking_is_active_this_round:
                    thinking_is_active_this_round = False
                    run_state.thinking_active = False
                    yield {"type": "thinking_status", "active": False, "seq": _next_seq()}
                tail_vis = _prepare_vis_delta(tail_vis)
                round_text_parts.append(tail_vis)
                run_state.accumulated_text += tail_vis
                yield {"type": "text_delta", "delta": tail_vis, "seq": _next_seq()}

            if thinking_is_active_this_round:
                thinking_is_active_this_round = False
                run_state.thinking_active = False
                yield {"type": "thinking_status", "active": False, "seq": _next_seq()}

            if fatal_error_msg:
                await _persist_turn_log(status="error", error_text=fatal_error_msg)
                yield {
                    "type": "error",
                    "error": fatal_error_msg,
                    "content": run_state.accumulated_text,
                    "thinking": run_state.accumulated_thinking,
                    "tool_calls": list(run_state.tool_calls),
                    "usage": _build_usage_dict(),
                }
                return

            rounds_executed += 1

            # Accumulate token & cost usage for this round
            if round_usage:
                p_tok = int(round_usage.get("prompt_tokens") or 0)
                c_tok = int(round_usage.get("completion_tokens") or 0)
                p_det = round_usage.get("prompt_tokens_details")
                c_det = round_usage.get("completion_tokens_details")
                r_tok = int(
                    (c_det.get("reasoning_tokens") if isinstance(c_det, dict) else 0)
                    or round_usage.get("reasoning_tokens")
                    or 0
                )
                k_tok = int(
                    (p_det.get("cached_tokens") if isinstance(p_det, dict) else 0)
                    or round_usage.get("cached_tokens")
                    or 0
                )
                total_prompt_tokens += p_tok
                total_completion_tokens += c_tok
                total_reasoning_tokens += r_tok
                total_cached_tokens += k_tok
                raw_cost = round_usage.get("cost")
                if raw_cost is not None:
                    try:
                        total_cost_usd += max(0.0, float(raw_cost))
                    except (TypeError, ValueError):
                        pass
                elif cat_info is not None and not cat_info.get("is_free") and not cat_info.get("is_dynamic_pricing"):
                    est_in = (p_tok / 1_000_000.0) * float(cat_info.get("prompt_price_per_m") or 0.0)
                    est_out = (c_tok / 1_000_000.0) * float(cat_info.get("completion_price_per_m") or 0.0)
                    total_cost_usd += max(0.0, est_in + est_out)

            if round_thinking_parts or round_reasoning_details:
                had_any_thinking = True

            # In final synthesis mode, tools are forcibly disabled; in regular rounds check structured & textual calls.
            if synthesis_mode:
                raw_ordered_tool_calls: list[dict[str, Any]] = []
            else:
                # Check if the model requested tool calls (structured SSE or textual DSML/`<tool_call>`/DeepSeek native fallback)
                raw_ordered_tool_calls = [
                    round_tool_calls_by_idx[k]
                    for k in sorted(round_tool_calls_by_idx.keys())
                    if str(round_tool_calls_by_idx[k]["function"].get("name") or "").strip()
                ]
                if not raw_ordered_tool_calls and use_tools and allowed_tool_names:
                    round_raw_text = "".join(round_text_parts)
                    fb_calls, cleaned_round_text = _extract_textual_tool_calls_fallback(
                        round_raw_text,
                        allowed_tool_names,
                        capture_disallowed_known_tools=True,
                    )
                    if fb_calls:
                        raw_ordered_tool_calls = fb_calls
                        cleaned_round_text = _strip_any_raw_tool_markup(cleaned_round_text)
                        if cleaned_round_text and round_text_start_len > 0 and not round_started_seamless:
                            cleaned_round_text = _apply_openrouter_paragraph_stitch(
                                run_state.accumulated_text[:round_text_start_len],
                                cleaned_round_text,
                            )
                        round_text_parts = [cleaned_round_text] if cleaned_round_text else []
                        run_state.accumulated_text = (
                            run_state.accumulated_text[:round_text_start_len] + cleaned_round_text
                        )
                    elif not round_raw_text.strip() and round_thinking_parts:
                        round_raw_think = "".join(round_thinking_parts)
                        fb_think_calls, cleaned_round_think = _extract_textual_tool_calls_fallback(
                            round_raw_think,
                            allowed_tool_names,
                            capture_disallowed_known_tools=True,
                        )
                        if fb_think_calls:
                            raw_ordered_tool_calls = fb_think_calls
                            round_thinking_parts = [cleaned_round_think] if cleaned_round_think else []
                            run_state.accumulated_thinking = (
                                run_state.accumulated_thinking[:round_thinking_start_len]
                                + cleaned_round_think
                            )
                            yield {
                                "type": "thinking_update",
                                "thinking": run_state.accumulated_thinking,
                                "seq": _next_seq(),
                            }

            if not raw_ordered_tool_calls:
                round_raw_text = "".join(round_text_parts)
                round_clean_text = _strip_any_raw_tool_markup(round_raw_text)
                stripped_only_markup_this_round = bool(
                    round_raw_text.strip() and not round_clean_text.strip()
                )
                if round_clean_text != round_raw_text:
                    if round_clean_text and round_text_start_len > 0 and not round_started_seamless:
                        round_clean_text = _apply_openrouter_paragraph_stitch(
                            run_state.accumulated_text[:round_text_start_len],
                            round_clean_text,
                        )
                    round_text_parts = [round_clean_text] if round_clean_text else []
                    run_state.accumulated_text = (
                        run_state.accumulated_text[:round_text_start_len] + round_clean_text
                    )
                if round_clean_text:
                    post_tool_text += round_clean_text

                is_unfin, unfin_reason = detect_unfinished_openrouter_turn(
                    run_state.accumulated_text,
                    post_tool_text=post_tool_text,
                    finish_reason=round_finish_reason,
                    had_tool_calls_in_turn=had_any_tools,
                    had_thinking_in_turn=bool(had_any_thinking or stripped_only_markup_this_round),
                    ended_in_unclosed_think=bool(think_parser.ended_in_unclosed_think),
                )
                if (
                    not is_unfin
                    and auto_nudges_used > 0
                    and think_parser.ended_in_unclosed_think
                    and not round_clean_text.strip()
                ):
                    is_unfin, unfin_reason = True, "unclosed_think"
                if not is_unfin:
                    turn_completed_cleanly = True
                    break

                if auto_nudges_used < MAX_AGENT_AUTO_NUDGES:
                    auto_nudges_used += 1
                    if (
                        eff_access == "read_only"
                        and had_any_tools
                        and unfin_reason in ("empty_after_work", "no_post_tool_report", "unclosed_think")
                        and auto_nudges_used >= 2
                    ):
                        synthesis_mode = True
                    round_thinking_str = "".join(round_thinking_parts)
                    asst_nudge_msg: dict[str, Any] = {
                        "role": "assistant",
                        "content": round_clean_text or "",
                    }
                    if round_thinking_str:
                        asst_nudge_msg["reasoning"] = round_thinking_str
                        if slug.lower().startswith("deepseek/"):
                            asst_nudge_msg["reasoning_content"] = round_thinking_str
                    if round_reasoning_details:
                        asst_nudge_msg["reasoning_details"] = round_reasoning_details
                    messages.append(asst_nudge_msg)
                    messages.append(
                        {
                            "role": "user",
                            "content": _build_openrouter_auto_nudge_prompt(
                                run_state.accumulated_text,
                                reason=unfin_reason,
                                tools_enabled=bool(use_tools and tools_payload and not synthesis_mode),
                            ),
                        }
                    )
                    stitch_seamless = unfin_reason in ("truncated_length", "truncated_syntax")
                    stitch_next_vis_delta = not stitch_seamless
                    continue

                last_finish_reason = (
                    f"unfinished_{unfin_reason}" if unfin_reason else "unfinished_turn"
                )
                err_msg = (
                    f"Модель OpenRouter ({slug}) завершила ход без полного итогового отчёта "
                    f"после {auto_nudges_used} автоматических попыток доводки. "
                    "Все собранные данные и выполненные шаги сохранены — нажмите «▶ Продолжить с места остановки» "
                    "или переключите модель в селекторе вверху чата."
                )
                await _persist_turn_log(status="error", error_text=err_msg)
                yield {
                    "type": "error",
                    "error": err_msg,
                    "content": run_state.accumulated_text,
                    "thinking": run_state.accumulated_thinking,
                    "tool_calls": list(run_state.tool_calls),
                    "usage": _build_usage_dict(),
                }
                return

            # Resiliently parse arguments (repair Windows backslashes, expand concatenated `{...}{...}`)
            # and strip internal fields like `_provider_id` before appending to conversation history
            ordered_tool_calls: list[dict[str, Any]] = []
            exec_plan: list[tuple[dict[str, Any], dict[str, Any], str]] = []
            used_tc_ids: set[str] = set()
            for raw_tc in raw_ordered_tool_calls:
                base_id = str(raw_tc.get("id") or "").strip() or f"call_{secrets.token_hex(6)}"
                tc_name = str(raw_tc["function"].get("name") or "").strip()
                raw_args_str = str(raw_tc["function"].get("arguments") or "").strip()
                parsed_args_list, parse_err = _parse_tool_arguments_resilient(raw_args_str)
                if parse_err or not parsed_args_list:
                    tc_id = base_id if base_id not in used_tc_ids else f"call_{secrets.token_hex(6)}"
                    used_tc_ids.add(tc_id)
                    clean_tc = {
                        "id": tc_id,
                        "type": "function",
                        "function": {"name": tc_name, "arguments": raw_args_str or "{}"},
                    }
                    ordered_tool_calls.append(clean_tc)
                    exec_plan.append((clean_tc, {}, parse_err or "Некорректный JSON аргументов инструмента."))
                else:
                    for sub_idx, arg_dict in enumerate(parsed_args_list):
                        cand_id = base_id if (sub_idx == 0 and base_id not in used_tc_ids) else f"call_{secrets.token_hex(6)}"
                        while cand_id in used_tc_ids:
                            cand_id = f"call_{secrets.token_hex(6)}"
                        used_tc_ids.add(cand_id)
                        clean_tc = {
                            "id": cand_id,
                            "type": "function",
                            "function": {
                                "name": tc_name,
                                "arguments": json.dumps(arg_dict, ensure_ascii=False),
                            },
                        }
                        ordered_tool_calls.append(clean_tc)
                        exec_plan.append((clean_tc, arg_dict, ""))

            # Append assistant tool-call turn to conversation history for next round
            round_thinking_str = "".join(round_thinking_parts)
            assistant_turn_msg: dict[str, Any] = {
                "role": "assistant",
                "content": "".join(round_text_parts) or None,
                "tool_calls": ordered_tool_calls,
            }
            if round_thinking_str:
                assistant_turn_msg["reasoning"] = round_thinking_str
                if slug.lower().startswith("deepseek/"):
                    assistant_turn_msg["reasoning_content"] = round_thinking_str
            if round_reasoning_details:
                assistant_turn_msg["reasoning_details"] = round_reasoning_details
            messages.append(assistant_turn_msg)

            # Execute each requested tool sequentially with live tool_step updates
            round_cached_calls = 0
            round_total_calls = len(exec_plan)
            for tc_obj, parsed_args, args_parse_error in exec_plan:
                if run_state.cancelled:
                    await _persist_turn_log(status="ok", error_text="cancelled")
                    yield {
                        "type": "cancelled",
                        "content": run_state.accumulated_text,
                        "thinking": run_state.accumulated_thinking,
                        "tool_calls": list(run_state.tool_calls),
                        "usage": _build_usage_dict(),
                    }
                    return

                tc_id = str(tc_obj["id"])
                tc_name = str(tc_obj["function"]["name"]).strip()

                step_counter += 1
                title_ru, summary_ru = _summarize_tool_call(tc_name, parsed_args)
                step_obj: dict[str, Any] = {
                    "id": tc_id,
                    "step": step_counter,
                    "step_index": step_counter,
                    "tool": tc_name,
                    "name": tc_name,
                    "title": title_ru,
                    "summary": summary_ru,
                    "status": "running",
                    "parameters": parsed_args,
                    "result_preview": "",
                }
                run_state.tool_calls.append(step_obj)
                yield {"type": "tool_step", "step": dict(step_obj), "seq": _next_seq()}

                readonly_cache_key: Optional[tuple[str, str]] = None
                served_from_cache = False
                if (
                    not args_parse_error
                    and tc_name in _IDEMPOTENT_READONLY_TOOLS
                    and tc_name in allowed_tool_names
                ):
                    readonly_cache_key = (
                        tc_name,
                        json.dumps(parsed_args, ensure_ascii=False, sort_keys=True),
                    )

                if args_parse_error:
                    tool_ok = False
                    tool_result = args_parse_error
                elif readonly_cache_key is not None and readonly_cache_key in readonly_tool_cache:
                    served_from_cache = True
                    round_cached_calls += 1
                    cached_full = readonly_tool_cache[readonly_cache_key]
                    cached_preview_600 = cached_full[:600] + (
                        "…" if len(cached_full) > 600 else ""
                    )
                    tool_ok = True
                    tool_result = (
                        f"[ПОВТОРНЫЙ ВЫЗОВ В ЭТОМ ЖЕ ХОДЕ: инструмент `{tc_name}` с этими же аргументами "
                        f"уже выполнялся выше. Краткое напоминание результата:\n{cached_preview_600}\n"
                        "Не читай повторно уже проверенные участки — переходи к следующим файлам или сразу формируй итоговый отчёт.]"
                    )
                else:
                    tool_ok, tool_result = await _execute_agent_tool(
                        tool_name=tc_name,
                        arguments=parsed_args,
                        allowed_tool_names=allowed_tool_names,
                        files_run_ctx=files_run_ctx,
                        sandbox_run_ctx=sandbox_run_ctx,
                        owner_ref_for_exports=owner_ref_for_exports,
                        chat_id=chat_id,
                        project_name=project_name,
                        project_dir=proj_dir,
                        extra_dirs=validated_extra_dirs,
                        user=eff_user,
                        run_state=run_state,
                        active_agent_ids=run_state.active_agent_ids,
                    )
                    if tc_name in _STATE_MUTATING_TOOLS and tc_name in allowed_tool_names:
                        readonly_tool_cache.clear()

                san_result, _ = openrouter_service.sanitize_outbound_openrouter_text(
                    str(tool_result or "")
                )
                if len(san_result) > OPENROUTER_MAX_TOOL_RESULT_CHARS:
                    san_result = (
                        san_result[: OPENROUTER_MAX_TOOL_RESULT_CHARS - 120]
                        + f"\n…[результат инструмента сокращён, всего {len(san_result)} симв.]"
                    )

                if (
                    not served_from_cache
                    and tool_ok
                    and readonly_cache_key is not None
                ):
                    readonly_tool_cache[readonly_cache_key] = san_result

                step_obj["status"] = "done" if tool_ok else "error"
                step_obj["result_preview"] = san_result[:400]
                if not tool_ok:
                    step_obj["error"] = san_result[:300]
                yield {"type": "tool_step", "step": dict(step_obj), "seq": _next_seq()}

                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": tc_id,
                        "name": tc_name,
                        "content": san_result,
                    }
                )

            if round_total_calls > 0 and round_cached_calls == round_total_calls:
                consecutive_all_cached_rounds += 1
            else:
                consecutive_all_cached_rounds = 0

            tool_rounds_used += 1
            had_any_tools = True
            post_tool_text = ""
            stitch_next_vis_delta = True
            stitch_seamless = False

            if (
                eff_access == "read_only"
                and consecutive_all_cached_rounds >= 3
                and not synthesis_mode
            ):
                synthesis_mode = True
                messages.append(
                    {
                        "role": "user",
                        "content": (
                            f"[СИСТЕМНАЯ ДИРЕКТИВА ФИНАЛЬНОГО СИНТЕЗА: последние {consecutive_all_cached_rounds} "
                            "инструментальных раундов подряд повторяли уже выполненные чтения/поиски без новой информации, "
                            "поэтому новые вызовы инструментов отключены. "
                            "Немедленно сформируй полный структурированный итоговый ответ пользователю по всем пунктам запроса "
                            "на основе уже собранных результатов инструментов. Не вызывай инструменты и не выводи сырую разметку вызовов.]"
                        ),
                    }
                )
                continue

            remaining = effective_max_tool_rounds - tool_rounds_used
            if (
                1 <= remaining <= effective_warn_remaining
                and effective_max_tool_rounds > effective_warn_remaining
                and messages
                and messages[-1].get("role") == "tool"
            ):
                messages[-1]["content"] = (
                    str(messages[-1].get("content") or "")
                    + f"\n\n[СИСТЕМНОЕ УВЕДОМЛЕНИЕ О БЮДЖЕТЕ: осталось {remaining} инструментальных "
                    f"раундов из {effective_max_tool_rounds}. Завершай сбор данных и переходи к итоговому отчёту.]"
                )

            if tool_rounds_used >= effective_max_tool_rounds:
                if eff_access == "read_only":
                    if not synthesis_mode:
                        synthesis_mode = True
                        messages.append(
                            {
                                "role": "user",
                                "content": (
                                    f"[СИСТЕМНАЯ ДИРЕКТИВА ФИНАЛЬНОГО СИНТЕЗА: поисковый бюджет этого хода "
                                    f"({effective_max_tool_rounds} инструментальных раундов) завершён, новые вызовы инструментов отключены. "
                                    "Немедленно сформируй полный структурированный итоговый ответ пользователю по всем пунктам запроса "
                                    "на основе уже собранных результатов инструментов. Не вызывай инструменты и не выводи сырую разметку вызовов.]"
                                ),
                            }
                        )
                        continue
                else:
                    last_finish_reason = "max_tool_rounds_paused"
                    pause_msg = (
                        f"Достигнут защитный лимит инструментальных раундов за один ход "
                        f"({effective_max_tool_rounds} раундов). Все выполненные шаги сохранены — "
                        "нажмите «▶ Продолжить с места остановки», чтобы агент продолжил работу с текущего места."
                    )
                    await _persist_turn_log(status="ok", error_text=pause_msg)
                    yield {
                        "type": "error",
                        "error": pause_msg,
                        "paused_by_round_limit": True,
                        "content": run_state.accumulated_text,
                        "thinking": run_state.accumulated_thinking,
                        "tool_calls": list(run_state.tool_calls),
                        "usage": _build_usage_dict(),
                    }
                    return

        if not turn_completed_cleanly:
            last_finish_reason = "unfinished_loop_limit"
            err_msg = (
                f"Модель OpenRouter ({slug}) завершила ход без полного итогового отчёта. "
                "Все собранные данные и выполненные шаги сохранены — нажмите «▶ Продолжить с места остановки» "
                "или переключите модель в селекторе вверху чата."
            )
            await _persist_turn_log(status="error", error_text=err_msg)
            yield {
                "type": "error",
                "error": err_msg,
                "content": run_state.accumulated_text,
                "thinking": run_state.accumulated_thinking,
                "tool_calls": list(run_state.tool_calls),
                "usage": _build_usage_dict(),
            }
            return

        # Turn completed normally
        await _persist_turn_log(status="ok")
        yield {
            "type": "done",
            "content": run_state.accumulated_text,
            "thinking": run_state.accumulated_thinking,
            "tool_calls": list(run_state.tool_calls),
            "usage": _build_usage_dict(),
        }
    finally:
        if ACTIVE_RUNS.get(chat_id) is run_state:
            ACTIVE_RUNS.pop(chat_id, None)
        elif prev_active_run is not None and ACTIVE_RUNS.get(chat_id) is run_state:
            ACTIVE_RUNS[chat_id] = prev_active_run
