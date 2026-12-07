"""
Zero-Trust In-Process Document Generator & MCP Gateway (`hub_docs`) for ZeroHub (v178).

Generates real office documents (`.docx`, `.pdf`, `.xlsx`, `.csv`, `.tsv`, `.rtf`, `.html`,
`.md`, `.txt`, `.json`) using 100% Python stdlib (`0` third-party packages, `0` OS child
processes, `0% GPU`), strictly scoped to each chat's isolated `users/<slug>/chats/<cid>/exports/`
directory over loopback Streamable HTTP (`/mcp/docs/{mcp_token}`).
"""

from __future__ import annotations

import asyncio
import base64
import bisect
import csv
import hashlib
import hmac
import html as html_lib
import io
import json
import math
import os
import re
import secrets
import struct
import zipfile
import zlib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import Any, Optional
from xml.sax.saxutils import escape as xml_escape

from fastapi import Request
from fastapi.responses import JSONResponse, Response

from . import config, database
from .agy_engine import ACTIVE_RUNS, ActiveRun
from .sandbox_service import is_loopback_mcp_request

# ---------------------------------------------------------------------------
# 1. Constants, Security Limits & Format Aliases
# ---------------------------------------------------------------------------

MCP_DOCS_SERVER_NAME = "hub_docs"
USER_SCOPED_DOCS_CHAT_ID = "_user"
MCP_PROTOCOL_VERSION = "2025-03-26"
_SUPPORTED_MCP_PROTOCOLS = {"2024-11-05", "2025-03-26", "2025-06-18", "2025-11-25"}

MAX_DOC_CONTENT_CHARS = 1_500_000
MAX_DOC_OUTPUT_BYTES = 25 * 1024 * 1024
MAX_XLSX_CELLS = 200_000

SUPPORTED_DOC_FORMATS: frozenset[str] = frozenset(
    {"docx", "pdf", "xlsx", "csv", "tsv", "rtf", "html", "md", "txt", "json"}
)
DOC_FORMAT_ALIASES: dict[str, str] = {
    "doc": "docx",
    "xls": "xlsx",
    "markdown": "md",
    "text": "txt",
}

_WIN_RESERVED_NAMES: frozenset[str] = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }
)
_FILE_ATTRIBUTE_REPARSE_POINT = 0x400
_INVALID_XML_CHAR_RE = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f-\x84\x86-\x9f\ud800-\udfff]")
_WIN_FORBIDDEN_FILENAME_RE = re.compile(r'[<>:"/\\|?*\x00-\x1f\x7f]+')

DOCS_EXPORT_PROMPT_NOTE = (
    "Для создания и отправки пользователю готовых файлов документов "
    "(`.docx`, `.pdf`, `.xlsx`, `.csv`, `.tsv`, `.rtf`, `.html`, `.md`, `.txt`, `.json`) "
    "вызывай MCP-инструмент `hub_docs` → `export_document` "
    "(для договоров, заявлений, актов и официальных бумаг указывай `style_preset=\"legal\"`; "
    "поддерживаются `<right>...</right>`, `<center>...</center>`, `<!-- borderless -->` перед таблицами подписей и `<!-- pagebreak -->`), "
    "затем вставь в ответ готовую карточку `![Краткая подпись](file:///...)` из результата инструмента."
)

_HUB_DOCS_INSTRUCTIONS_MD = (
    "# Шлюз генерации и экспорта документов (`hub_docs`)\n\n"
    "Инструмент `export_document` создаёт готовые офисные файлы (`.docx`, `.pdf`, `.xlsx`, `.csv`, `.tsv`, `.rtf`, `.html`, `.md`, `.txt`, `.json`) "
    "в изолированной папке экспорта текущего чата (работает и в обычных чатах без терминала, и в проектных вкладках).\n"
    "- Для договоров, заявлений, исков, доверенностей и актов используй `style_preset=\"legal\"` "
    "(A4, ГОСТ-поля 25/15/20/20 мм, Times New Roman 12 pt, интервал 1.15, выравнивание по ширине).\n"
    "- Поддерживается разметка: `#`..`####`, `**жирный**`, `*курсив*`, `__подчёркнутый__` / `<u>...</u>`, `~~зачёркнутый~~`, "
    "списки, цитаты, таблицы, `<right>...</right>` (правая шапка 45%), `<center>...</center>`, "
    "`<!-- borderless -->` перед безрамочной таблицей реквизитов/подписей и `<!-- pagebreak -->`.\n"
    "- После вызова вставь в ответ ровно одну карточку `![Краткая подпись](file:///...)` из результата `export_document`.\n"
)

_DOC_EXPORT_SKILL_MD = (
    "---\n"
    "name: doc-export\n"
    "description: Генерация и выгрузка готовых документов (.docx, .pdf, .xlsx, .csv, .rtf, .html, .md, .txt) "
    "через встроенный MCP-сервер hub_docs (export_document) в обычных чатах и проектах без терминала.\n"
    "---\n\n"
    "# Экспорт документов через `hub_docs`\n\n"
    "Когда пользователь просит создать, оформить, перевести в файл или прислать для скачивания документ "
    "(Word `.docx`, PDF `.pdf`, Excel `.xlsx`, таблицу `.csv`/`.tsv`, `.rtf`, `.html`, `.md`, `.txt`, `.json`), "
    "**особенно в обычных чатах и режимах без терминала**:\n\n"
    "1. Вызови MCP-инструмент `hub_docs` → `export_document` (`call_mcp_tool` с `ServerName='hub_docs'`, `ToolName='export_document'`).\n"
    "2. Для юридических и официальных документов (договоры, заявления, претензии, акты, доверенности) "
    "задавай `style_preset=\"legal\"` (формат A4, ГОСТ-поля 25/15/20/20 мм, Times New Roman 12 pt).\n"
    "3. Используй расширенную разметку для аккуратной вёрстки:\n"
    "   - `<right>...</right>` — правая «шапка» адресата (отступ слева 45%);\n"
    "   - `<center>...</center>` — центрированные заголовки и подзаголовки;\n"
    "   - `<!-- borderless -->` непосредственно перед Markdown-таблицей — безрамочные реквизиты, строка «город — дата» и блок подписей;\n"
    "   - `<!-- pagebreak -->` — принудительный разрыв страницы.\n"
    "4. Для `.xlsx` передавай структурированный массив `sheets` (`[{\"name\": \"...\", \"headers\": [...], \"rows\": [[...]]}]`) "
    "либо Markdown-таблицы в `content`.\n"
    "5. После получения результата вставь в ответ пользователю готовую карточку скачивания `![Подпись](file:///...)`.\n"
)


def _xml_clean(text: Any) -> str:
    if text is None:
        return ""
    return _INVALID_XML_CHAR_RE.sub("", str(text))


def _xml_esc(text: Any) -> str:
    return xml_escape(_xml_clean(text), {'"': "&quot;", "'": "&apos;"})


# ---------------------------------------------------------------------------
# 2. Path Isolation, Filename Sanitization & Atomic Write
# ---------------------------------------------------------------------------


def _is_within_dir(child: Path, parent: Path) -> bool:
    try:
        c_res = child.resolve(strict=False)
        p_res = parent.resolve(strict=False)
        return c_res == p_res or p_res in c_res.parents
    except Exception:
        return False


def _is_reparse_or_symlink(p: Path) -> bool:
    try:
        if p.is_symlink():
            return True
        if hasattr(os.path, "isjunction") and os.path.isjunction(p):
            return True
        st = os.lstat(p)
        file_attrs = int(getattr(st, "st_file_attributes", 0) or 0)
        if file_attrs & _FILE_ATTRIBUTE_REPARSE_POINT:
            return True
    except OSError:
        return False
    return False


def _has_reparse_in_chain(target: Path, allowed_root: Path) -> bool:
    if _is_reparse_or_symlink(allowed_root):
        return True
    try:
        rel = target.relative_to(allowed_root)
    except ValueError:
        return True
    cur = allowed_root
    for part in rel.parts:
        cur = cur / part
        if cur.exists() or _is_reparse_or_symlink(cur):
            if _is_reparse_or_symlink(cur):
                return True
    return False


def normalize_doc_format(raw_fmt: str = "", filename_hint: str = "") -> str:
    """Normalize format string or infer it from `filename_hint`, resolving aliases (`doc -> docx`, etc.)."""
    cand = str(raw_fmt or "").strip().lower().lstrip(".")
    if not cand and filename_hint:
        base = re.split(r"[\\/]+", str(filename_hint).strip())[-1]
        if "." in base and not base.startswith("."):
            cand = base.rsplit(".", 1)[-1].strip().lower()
    cand = DOC_FORMAT_ALIASES.get(cand, cand)
    if cand not in SUPPORTED_DOC_FORMATS:
        supported = ", ".join(sorted(SUPPORTED_DOC_FORMATS))
        raise ValueError(
            f"Неподдерживаемый формат документа '{raw_fmt or cand}'. Поддерживаются: {supported}."
        )
    return cand


def sanitize_export_filename(raw_name: str, fmt: str) -> str:
    """Sanitize export filename to a safe basename inside `exports/` with guaranteed `.{fmt}` suffix (<= 120 chars)."""
    norm_fmt = normalize_doc_format(fmt, raw_name)
    text = str(raw_name or "").replace("\x00", "").strip()

    # Strip any directory segments (`/` or `\`) and Windows drive prefixes (`C:`)
    segments = [seg for seg in re.split(r"[\\/]+", text) if seg]
    base = segments[-1] if segments else ""
    base = re.sub(r"^[A-Za-z]:+", "", base).strip()

    # Block dotfiles (`.env*`, `.secret*`, anything starting with `.`)
    if not base or base.startswith(".") or base in {".", ".."}:
        stem = ""
    else:
        # Remove control chars and Windows forbidden chars
        cleaned = _WIN_FORBIDDEN_FILENAME_RE.sub(" ", base)
        # Keep Unicode word chars (Cyrillic, Kazakh, Latin, digits, _), spaces, `-`, `–`, `—`, `()`, `№`, `.`
        cleaned = re.sub(r"[^\w\s\-–—()№.]", " ", cleaned, flags=re.UNICODE)
        cleaned = re.sub(r"\.{2,}", ".", cleaned)
        cleaned = re.sub(r"\s+", " ", cleaned).strip(" .")

        # Strip existing trailing format/alias extension so we never emit `report.doc.docx`
        if "." in cleaned:
            possible_stem, possible_ext = cleaned.rsplit(".", 1)
            ext_low = possible_ext.strip().lower()
            if ext_low in SUPPORTED_DOC_FORMATS or ext_low in DOC_FORMAT_ALIASES:
                cleaned = possible_stem.strip(" .")

        # Block hidden/sensitive names that might survive after stripping leading punctuation
        low_clean = cleaned.lower()
        if not cleaned or low_clean.startswith(".env") or low_clean.startswith(".secret"):
            stem = ""
        else:
            stem = cleaned

    if not stem:
        stem = "Document"

    # Guard against Windows reserved device names (`CON`, `PRN`, `AUX`, `NUL`, `COM1..9`, `LPT1..9`)
    first_token = stem.split(".", 1)[0].strip().upper()
    if first_token in _WIN_RESERVED_NAMES:
        stem = f"Document_{stem}"

    max_stem_len = max(1, 120 - 1 - len(norm_fmt))
    if len(stem) > max_stem_len:
        stem = stem[:max_stem_len].rstrip(" .")
    if not stem:
        stem = "Document"

    return f"{stem}.{norm_fmt}"


def resolve_chat_exports_dir(
    owner_user_or_name: Any,
    chat_id: str,
    *,
    create: bool = True,
) -> Path:
    """Resolve and validate `users/<owner_slug>/chats/<safe_chat_id>/exports` without symlinks/reparse points."""
    users_root = config.get_effective_users_dir()
    if users_root.exists() and _is_reparse_or_symlink(users_root):
        raise PermissionError("Корневой каталог users/ содержит недопустимую символическую ссылку.")

    chat_dir = config.resolve_user_chat_sandbox_dir(owner_user_or_name, chat_id, create=create)
    if not _is_within_dir(chat_dir, users_root):
        raise PermissionError("Папка чата выходит за пределы каталога users/.")
    if chat_dir.exists() and _is_reparse_or_symlink(chat_dir):
        raise PermissionError("Папка чата является символической ссылкой или junction.")
    if users_root.exists() and _has_reparse_in_chain(chat_dir, users_root):
        raise PermissionError("Путь к папке чата содержит символическую ссылку или junction.")

    exports_dir = chat_dir / "exports"
    if exports_dir.exists() or _is_reparse_or_symlink(exports_dir):
        if _is_reparse_or_symlink(exports_dir):
            raise PermissionError("Папка экспорта чата содержит символическую ссылку или junction.")
        if not exports_dir.is_dir():
            raise PermissionError("Путь экспорта чата занят файлом вместо директории.")
    elif create:
        exports_dir.mkdir(parents=True, exist_ok=True)

    resolved_exports = exports_dir.resolve(strict=False)
    resolved_chat = chat_dir.resolve(strict=False)
    if not _is_within_dir(resolved_exports, resolved_chat) or resolved_exports == resolved_chat:
        raise PermissionError("Каталог экспорта выходит за пределы изолированной папки чата.")
    if resolved_exports.exists() and _is_reparse_or_symlink(resolved_exports):
        raise PermissionError("Каталог экспорта является символической ссылкой.")
    return resolved_exports


def format_export_file_uri(target_path: Path) -> str:
    """Format an absolute `file:///` URI safe for Markdown cards (`![Caption](file:///...)`)."""
    posix = target_path.resolve(strict=False).as_posix()
    encoded = (
        posix.replace("%", "%25")
        .replace(" ", "%20")
        .replace("(", "%28")
        .replace(")", "%29")
    )
    if encoded.startswith("/"):
        return f"file://{encoded}"
    return f"file:///{encoded}"


def _atomic_write_bytes(target: Path, data: bytes) -> None:
    if len(data) > MAX_DOC_OUTPUT_BYTES:
        raise ValueError(
            f"Размер сгенерированного файла ({len(data)} байт) превышает лимит {MAX_DOC_OUTPUT_BYTES} байт (25 МиБ)."
        )
    parent = target.parent
    if _is_reparse_or_symlink(parent):
        raise PermissionError("Целевая папка экспорта содержит символическую ссылку.")
    if target.exists() and _is_reparse_or_symlink(target):
        raise PermissionError("Целевой файл экспорта является символической ссылкой.")
    prev_mtime_ns: Optional[int] = None
    try:
        if target.exists():
            prev_mtime_ns = target.stat().st_mtime_ns
    except OSError:
        prev_mtime_ns = None

    parent.mkdir(parents=True, exist_ok=True)
    tmp = parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(4)}.tmp"
    try:
        with tmp.open("wb") as fh:
            fh.write(data)
            fh.flush()
        os.replace(tmp, target)
        if prev_mtime_ns is not None:
            try:
                cur_st = target.stat()
                if cur_st.st_mtime_ns <= prev_mtime_ns:
                    bumped = prev_mtime_ns + 1_000_000_000
                    os.utime(target, ns=(cur_st.st_atime_ns, bumped))
            except OSError:
                pass
    except Exception:
        try:
            tmp.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _atomic_write_cli_text(target: Path, content: str) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    try:
        if target.exists() and target.read_text(encoding="utf-8") == content:
            return
    except OSError:
        pass
    tmp = target.parent / f".{target.name}.{os.getpid()}.{secrets.token_hex(3)}.tmp"
    tmp.write_text(content, encoding="utf-8", newline="\n")
    os.replace(tmp, target)


# ---------------------------------------------------------------------------
# 3. Unified Extended Markdown Document Parser
# ---------------------------------------------------------------------------


@dataclass
class InlineRun:
    text: str
    bold: bool = False
    italic: bool = False
    underline: bool = False
    strike: bool = False
    code: bool = False
    link_url: str = ""
    line_break: bool = False


@dataclass
class DocBlock:
    kind: str  # heading | paragraph | list_item | blockquote | code_block | hr | pagebreak | table
    runs: list[InlineRun] = field(default_factory=list)
    level: int = 0
    align: Optional[str] = None  # left | center | right | justify | None
    indent_left_pct: int = 0
    ordered: bool = False
    marker: str = ""
    lang: str = ""
    code: str = ""
    headers: list[list[InlineRun]] = field(default_factory=list)
    rows: list[list[list[InlineRun]]] = field(default_factory=list)
    alignments: list[str] = field(default_factory=list)
    borderless: bool = False
    tight: bool = False


_INLINE_TOKEN_RE = re.compile(
    r"(?P<br><br\s*/?>)"
    r"|(?P<code>`[^`\n]+`)"
    r"|(?P<link>\[([^\]]+)\]\((https?://[^)\s]+|mailto:[^)\s]+)\))"
    r"|(?P<bold_italic>\*\*\*(?=\S)(.+?)(?<=\S)\*\*\*)"
    r"|(?P<bold>\*\*(?=\S)(.+?)(?<=\S)\*\*)"
    r"|(?P<underline_md>(?<!_)__(?=[^\s_])(.+?)(?<=[^\s_])__(?!_))"
    r"|(?P<underline_html><u>(.*?)</u>)"
    r"|(?P<strike>~~(?=\S)(.+?)(?<=\S)~~)"
    r"|(?P<italic>(?<!\*)\*(?=\S)(?!\*)([^*]+?)(?<=\S)\*(?!\*))",
    re.IGNORECASE,
)


def parse_inline_runs(
    text: str,
    *,
    bold: bool = False,
    italic: bool = False,
    underline: bool = False,
    strike: bool = False,
    link_url: str = "",
) -> list[InlineRun]:
    """Parse inline Markdown + `<u>...</u>` + `<br/>` into flat styled `InlineRun` items."""
    raw = str(text or "")
    if not raw:
        return []
    out: list[InlineRun] = []
    pos = 0
    for m in _INLINE_TOKEN_RE.finditer(raw):
        if m.start() > pos:
            plain = raw[pos : m.start()]
            if plain:
                out.append(
                    InlineRun(
                        text=plain,
                        bold=bold,
                        italic=italic,
                        underline=underline,
                        strike=strike,
                        link_url=link_url,
                    )
                )
        kind = m.lastgroup
        if kind == "br":
            out.append(InlineRun(text="\n", line_break=True))
        elif kind == "code":
            inner = m.group("code")[1:-1]
            out.append(
                InlineRun(
                    text=inner,
                    bold=bold,
                    italic=italic,
                    underline=underline,
                    strike=strike,
                    code=True,
                    link_url=link_url,
                )
            )
        elif kind == "link":
            lbl = m.group(4) or ""
            url = m.group(5) or ""
            out.extend(
                parse_inline_runs(
                    lbl,
                    bold=bold,
                    italic=italic,
                    underline=True,
                    strike=strike,
                    link_url=url,
                )
            )
        elif kind == "bold_italic":
            inner = m.group(7) or ""
            out.extend(
                parse_inline_runs(
                    inner,
                    bold=True,
                    italic=True,
                    underline=underline,
                    strike=strike,
                    link_url=link_url,
                )
            )
        elif kind == "bold":
            inner = m.group(9) or ""
            out.extend(
                parse_inline_runs(
                    inner,
                    bold=True,
                    italic=italic,
                    underline=underline,
                    strike=strike,
                    link_url=link_url,
                )
            )
        elif kind == "underline_md":
            inner = m.group(11) or ""
            out.extend(
                parse_inline_runs(
                    inner,
                    bold=bold,
                    italic=italic,
                    underline=True,
                    strike=strike,
                    link_url=link_url,
                )
            )
        elif kind == "underline_html":
            inner = m.group(13) or ""
            out.extend(
                parse_inline_runs(
                    inner,
                    bold=bold,
                    italic=italic,
                    underline=True,
                    strike=strike,
                    link_url=link_url,
                )
            )
        elif kind == "strike":
            inner = m.group(15) or ""
            out.extend(
                parse_inline_runs(
                    inner,
                    bold=bold,
                    italic=italic,
                    underline=underline,
                    strike=True,
                    link_url=link_url,
                )
            )
        elif kind == "italic":
            inner = m.group(17) or ""
            out.extend(
                parse_inline_runs(
                    inner,
                    bold=bold,
                    italic=True,
                    underline=underline,
                    strike=strike,
                    link_url=link_url,
                )
            )
        pos = m.end()

    if pos < len(raw):
        tail = raw[pos:]
        if tail:
            out.append(
                InlineRun(
                    text=tail,
                    bold=bold,
                    italic=italic,
                    underline=underline,
                    strike=strike,
                    link_url=link_url,
                )
            )
    return out


def _runs_plain_text(runs: list[InlineRun]) -> str:
    return "".join("\n" if r.line_break else r.text for r in runs)


_PAGEBREAK_RE = re.compile(
    r"^(?:<!--\s*page[-_\s]?break\s*-->|-{3,}\s*page[-_\s]?break\s*-{3,}|\f)$",
    re.IGNORECASE,
)
_BORDERLESS_RE = re.compile(r"^<!--\s*borderless\s*-->$", re.IGNORECASE)
_HR_RE = re.compile(r"^(?:[-]{3,}|[*]{3,}|[_]{3,})$")
_HEADING_RE = re.compile(r"^(#{1,4})\s+(.+?)\s*#*$")
_UNORDERED_RE = re.compile(r"^(\s*)(?:[-*•])\s+(.+)$")
_ORDERED_RE = re.compile(r"^(\s*)(\d+[.)])\s+(.+)$")
_TABLE_SEP_CELL_RE = re.compile(r"^:?-{2,}:?$")


def _split_md_table_row(line: str) -> list[str]:
    s = line.strip()
    if s.startswith("|"):
        s = s[1:]
    if s.endswith("|") and not s.endswith("\\|"):
        s = s[:-1]
    cells: list[str] = []
    buf: list[str] = []
    escaped = False
    for ch in s:
        if escaped:
            buf.append(ch)
            escaped = False
        elif ch == "\\":
            escaped = True
        elif ch == "|":
            cells.append("".join(buf).strip())
            buf = []
        else:
            buf.append(ch)
    if escaped:
        buf.append("\\")
    cells.append("".join(buf).strip())
    return cells


def _parse_table_alignments(sep_line: str) -> Optional[list[str]]:
    if "|" not in sep_line:
        return None
    cells = _split_md_table_row(sep_line)
    if not cells:
        return None
    aligns: list[str] = []
    for c in cells:
        cc = c.strip()
        if not _TABLE_SEP_CELL_RE.match(cc):
            return None
        if cc.startswith(":") and cc.endswith(":"):
            aligns.append("center")
        elif cc.endswith(":"):
            aligns.append("right")
        else:
            aligns.append("left")
    return aligns


def _emit_aligned_inner_lines(
    inner_lines: list[str],
    *,
    tag: str,
    blocks: list[DocBlock],
) -> None:
    clean_lines = [ln.strip() for ln in inner_lines if ln.strip()]
    if not clean_lines:
        return
    is_right = tag == "right"
    multi_line = len(clean_lines) > 1
    for idx, ln in enumerate(clean_lines):
        m_h = _HEADING_RE.match(ln)
        if m_h:
            blocks.append(
                DocBlock(
                    kind="heading",
                    level=len(m_h.group(1)),
                    runs=parse_inline_runs(m_h.group(2).strip()),
                    align="center" if not is_right else ("left" if multi_line else "right"),
                    indent_left_pct=45 if is_right else 0,
                )
            )
            continue
        blocks.append(
            DocBlock(
                kind="paragraph",
                runs=parse_inline_runs(ln),
                align=("left" if multi_line else "right") if is_right else "center",
                indent_left_pct=45 if is_right else 0,
                tight=(multi_line and idx < len(clean_lines) - 1),
            )
        )


def parse_document_blocks(content: str) -> list[DocBlock]:
    """Parse extended Markdown document into structured `DocBlock` list."""
    text = str(content or "").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")
    n = len(lines)
    i = 0
    blocks: list[DocBlock] = []
    next_table_borderless = False

    while i < n:
        raw_line = lines[i]
        stripped = raw_line.strip()

        if not stripped:
            i += 1
            continue

        # Directives
        if _BORDERLESS_RE.match(stripped):
            next_table_borderless = True
            i += 1
            continue

        if _PAGEBREAK_RE.match(stripped):
            next_table_borderless = False
            blocks.append(DocBlock(kind="pagebreak"))
            i += 1
            continue

        # Fenced code block
        if stripped.startswith("```"):
            next_table_borderless = False
            lang = stripped[3:].strip()
            i += 1
            code_lines: list[str] = []
            while i < n and not lines[i].strip().startswith("```"):
                code_lines.append(lines[i])
                i += 1
            if i < n and lines[i].strip().startswith("```"):
                i += 1
            blocks.append(DocBlock(kind="code_block", lang=lang, code="\n".join(code_lines)))
            continue

        # Alignment block: <right>...</right> or <center>...</center>
        m_align_single = re.match(
            r"^<(right|center)>(.*?)</\1>$", stripped, flags=re.IGNORECASE
        )
        if m_align_single:
            next_table_borderless = False
            tag = m_align_single.group(1).lower()
            inner = m_align_single.group(2)
            _emit_aligned_inner_lines(re.split(r"<br\s*/?>", inner, flags=re.IGNORECASE), tag=tag, blocks=blocks)
            i += 1
            continue

        m_align_open = re.match(r"^<(right|center)>(.*)$", stripped, flags=re.IGNORECASE)
        if m_align_open:
            next_table_borderless = False
            tag = m_align_open.group(1).lower()
            close_pat = re.compile(rf"^(.*?)</{tag}>$", flags=re.IGNORECASE)
            inner_lines: list[str] = []
            first_tail = m_align_open.group(2).strip()
            if first_tail:
                inner_lines.append(first_tail)
            i += 1
            while i < n:
                cur_s = lines[i].strip()
                m_close = close_pat.match(cur_s)
                if m_close:
                    before_close = m_close.group(1).strip()
                    if before_close:
                        inner_lines.append(before_close)
                    i += 1
                    break
                inner_lines.append(lines[i])
                i += 1
            _emit_aligned_inner_lines(inner_lines, tag=tag, blocks=blocks)
            continue

        # Markdown table
        if "|" in stripped and i + 1 < n:
            aligns = _parse_table_alignments(lines[i + 1].strip())
            if aligns is not None:
                hdr_cells = _split_md_table_row(stripped)
                col_count = max(len(hdr_cells), len(aligns))
                while len(hdr_cells) < col_count:
                    hdr_cells.append("")
                while len(aligns) < col_count:
                    aligns.append("left")
                headers_runs = [parse_inline_runs(c) for c in hdr_cells[:col_count]]
                body_rows: list[list[list[InlineRun]]] = []
                i += 2
                while i < n:
                    r_str = lines[i].strip()
                    if not r_str or "|" not in r_str:
                        break
                    r_cells = _split_md_table_row(r_str)
                    while len(r_cells) < col_count:
                        r_cells.append("")
                    body_rows.append([parse_inline_runs(c) for c in r_cells[:col_count]])
                    i += 1
                blocks.append(
                    DocBlock(
                        kind="table",
                        headers=headers_runs,
                        rows=body_rows,
                        alignments=aligns[:col_count],
                        borderless=next_table_borderless,
                    )
                )
                next_table_borderless = False
                continue

        next_table_borderless = False

        # Horizontal rule
        if _HR_RE.match(stripped):
            blocks.append(DocBlock(kind="hr"))
            i += 1
            continue

        # Headings
        m_h = _HEADING_RE.match(stripped)
        if m_h:
            blocks.append(
                DocBlock(
                    kind="heading",
                    level=len(m_h.group(1)),
                    runs=parse_inline_runs(m_h.group(2).strip()),
                )
            )
            i += 1
            continue

        # Blockquote
        if stripped.startswith(">"):
            q_lines: list[str] = []
            while i < n and lines[i].strip().startswith(">"):
                q_lines.append(re.sub(r"^>\s?", "", lines[i].strip()))
                i += 1
            blocks.append(
                DocBlock(
                    kind="blockquote",
                    runs=parse_inline_runs(" ".join(ln for ln in q_lines if ln)),
                )
            )
            continue

        # Lists
        m_ul = _UNORDERED_RE.match(raw_line)
        if m_ul:
            indent_spaces = len(m_ul.group(1).expandtabs(2))
            blocks.append(
                DocBlock(
                    kind="list_item",
                    ordered=False,
                    marker="•",
                    level=min(3, indent_spaces // 2),
                    runs=parse_inline_runs(m_ul.group(2).strip()),
                )
            )
            i += 1
            continue

        m_ol = _ORDERED_RE.match(raw_line)
        if m_ol:
            indent_spaces = len(m_ol.group(1).expandtabs(2))
            blocks.append(
                DocBlock(
                    kind="list_item",
                    ordered=True,
                    marker=m_ol.group(2),
                    level=min(3, indent_spaces // 2),
                    runs=parse_inline_runs(m_ol.group(3).strip()),
                )
            )
            i += 1
            continue

        # Regular paragraph (merge consecutive non-special lines)
        p_lines: list[str] = [stripped]
        i += 1
        while i < n:
            nxt_raw = lines[i]
            nxt = nxt_raw.strip()
            if (
                not nxt
                or nxt.startswith("```")
                or nxt.startswith(">")
                or _HEADING_RE.match(nxt)
                or _UNORDERED_RE.match(nxt_raw)
                or _ORDERED_RE.match(nxt_raw)
                or _HR_RE.match(nxt)
                or _PAGEBREAK_RE.match(nxt)
                or _BORDERLESS_RE.match(nxt)
                or re.match(r"^<(?:right|center)>", nxt, flags=re.IGNORECASE)
                or ("|" in nxt and i + 1 < n and _parse_table_alignments(lines[i + 1].strip()) is not None)
            ):
                break
            p_lines.append(nxt)
            i += 1
        blocks.append(DocBlock(kind="paragraph", runs=parse_inline_runs(" ".join(p_lines))))

    return blocks


# ---------------------------------------------------------------------------
# 4. Style Presets
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _StylePreset:
    name: str
    font_family: str
    mono_family: str
    body_pt: float
    line_spacing: float
    body_align: str
    margin_left_mm: float
    margin_right_mm: float
    margin_top_mm: float
    margin_bottom_mm: float
    heading_color_hex: str
    border_color_hex: str
    header_fill_hex: str
    heading_pts: tuple[float, float, float, float]


def _get_style_preset(name: str) -> _StylePreset:
    key = str(name or "standard").strip().lower()
    if key == "legal":
        return _StylePreset(
            name="legal",
            font_family="Times New Roman",
            mono_family="Courier New",
            body_pt=12.0,
            line_spacing=1.15,
            body_align="justify",
            margin_left_mm=25.0,
            margin_right_mm=15.0,
            margin_top_mm=20.0,
            margin_bottom_mm=20.0,
            heading_color_hex="000000",
            border_color_hex="333333",
            header_fill_hex="F3F4F6",
            heading_pts=(14.0, 13.0, 12.0, 12.0),
        )
    if key in ("modern", "report"):
        return _StylePreset(
            name=key,
            font_family="Calibri" if key == "modern" else "Arial",
            mono_family="Consolas",
            body_pt=11.0,
            line_spacing=1.15,
            body_align="left",
            margin_left_mm=20.0,
            margin_right_mm=20.0,
            margin_top_mm=20.0,
            margin_bottom_mm=20.0,
            heading_color_hex="1E3A5F" if key == "report" else "111827",
            border_color_hex="CBD5E1",
            header_fill_hex="F3F4F6",
            heading_pts=(16.0, 13.5, 12.0, 11.0),
        )
    return _StylePreset(
        name="standard",
        font_family="Calibri",
        mono_family="Consolas",
        body_pt=11.0,
        line_spacing=1.15,
        body_align="left",
        margin_left_mm=20.0,
        margin_right_mm=20.0,
        margin_top_mm=20.0,
        margin_bottom_mm=20.0,
        heading_color_hex="111827",
        border_color_hex="CBD5E1",
        header_fill_hex="F3F4F6",
        heading_pts=(16.0, 13.5, 12.0, 11.0),
    )


def _mm_to_twips(mm: float) -> int:
    return int(round(mm * 56.6929133858))


def _mm_to_pt(mm: float) -> float:
    return mm * 72.0 / 25.4


# ---------------------------------------------------------------------------
# 5. DOCX Generator (100% Stdlib ECMA-376 OpenXML ZIP)
# ---------------------------------------------------------------------------


def _docx_jc(align: str) -> str:
    return {"left": "left", "center": "center", "right": "right", "justify": "both"}.get(align, "left")


def _docx_rfonts(family: str) -> str:
    esc = _xml_esc(family)
    return f'<w:rFonts w:ascii="{esc}" w:hAnsi="{esc}" w:cs="{esc}" w:eastAsia="{esc}"/>'


def _docx_render_runs(
    runs: list[InlineRun],
    *,
    preset: _StylePreset,
    base_size_half_pt: int,
    force_bold: bool = False,
    force_italic: bool = False,
    color_hex: str = "",
    hyperlinks: list[tuple[str, str]],
) -> str:
    parts: list[str] = []
    for run in runs:
        if run.line_break:
            parts.append("<w:r><w:br/></w:r>")
            continue
        rpr: list[str] = []
        fam = preset.mono_family if run.code else preset.font_family
        rpr.append(_docx_rfonts(fam))
        sz = max(14, base_size_half_pt - 2) if run.code else base_size_half_pt
        rpr.append(f'<w:sz w:val="{sz}"/><w:szCs w:val="{sz}"/>')
        if force_bold or run.bold:
            rpr.append("<w:b/><w:bCs/>")
        if force_italic or run.italic:
            rpr.append("<w:i/><w:iCs/>")
        if run.underline or run.link_url:
            rpr.append('<w:u w:val="single"/>')
        if run.strike:
            rpr.append("<w:strike/>")
        if run.link_url:
            rpr.append('<w:color w:val="1D4ED8"/>')
        elif color_hex:
            rpr.append(f'<w:color w:val="{color_hex}"/>')
        if run.code:
            rpr.append('<w:shd w:val="clear" w:color="auto" w:fill="F3F4F6"/>')
        txt = _xml_esc(run.text)
        preserve = ' xml:space="preserve"' if (run.text.startswith(" ") or run.text.endswith(" ") or "  " in run.text) else ""
        r_xml = f"<w:r><w:rPr>{''.join(rpr)}</w:rPr><w:t{preserve}>{txt}</w:t></w:r>"
        if run.link_url:
            rid = f"rIdLink{len(hyperlinks) + 1}"
            hyperlinks.append((rid, run.link_url))
            parts.append(f'<w:hyperlink r:id="{rid}" w:history="1">{r_xml}</w:hyperlink>')
        else:
            parts.append(r_xml)
    return "".join(parts)


def render_docx_bytes(
    content: str,
    *,
    title: str = "",
    style_preset: str = "standard",
    page_orientation: str = "portrait",
    page_numbers: bool = True,
    table_borders: str = "auto",
) -> bytes:
    """Render extended Markdown content into a valid ECMA-376 `.docx` archive."""
    preset = _get_style_preset(style_preset)
    landscape = str(page_orientation or "portrait").strip().lower() == "landscape"
    page_w = 16838 if landscape else 11906
    page_h = 11906 if landscape else 16838
    marg_l = _mm_to_twips(preset.margin_left_mm)
    marg_r = _mm_to_twips(preset.margin_right_mm)
    marg_t = _mm_to_twips(preset.margin_top_mm)
    marg_b = _mm_to_twips(preset.margin_bottom_mm)
    content_w = max(2000, page_w - marg_l - marg_r)
    line_twips = int(round(240 * preset.line_spacing))
    body_half_pt = int(round(preset.body_pt * 2))

    blocks = parse_document_blocks(content)
    hyperlinks: list[tuple[str, str]] = []
    ordered_list_num_ids: list[int] = []
    cur_ordered_num_id = 0
    in_ordered_list = False
    body_parts: list[str] = []
    borders_mode = str(table_borders or "auto").strip().lower()

    for blk in blocks:
        if blk.kind != "list_item" or not blk.ordered:
            in_ordered_list = False

        if blk.kind == "pagebreak":
            body_parts.append('<w:p><w:r><w:br w:type="page"/></w:r></w:p>')
            continue

        if blk.kind == "hr":
            body_parts.append(
                '<w:p><w:pPr>'
                '<w:pBdr><w:bottom w:val="single" w:sz="6" w:space="1" w:color="CBD5E1"/></w:pBdr>'
                '<w:spacing w:before="120" w:after="120"/>'
                '</w:pPr></w:p>'
            )
            continue

        if blk.kind == "heading":
            lvl = max(1, min(4, int(blk.level or 1)))
            h_pt = preset.heading_pts[lvl - 1]
            h_half_pt = int(round(h_pt * 2))
            jc = _docx_jc(blk.align or ("center" if (preset.name == "legal" and lvl == 1) else "left"))
            ind_xml = (
                f'<w:ind w:left="{int(round(content_w * blk.indent_left_pct / 100.0))}"/>'
                if blk.indent_left_pct
                else ""
            )
            before = 240 if lvl == 1 else (200 if lvl == 2 else 140)
            after = 120 if lvl <= 2 else 80
            ppr = (
                f'<w:pPr><w:pStyle w:val="Heading{lvl}"/>'
                f'<w:keepNext/><w:keepLines/>'
                f'<w:jc w:val="{jc}"/>{ind_xml}'
                f'<w:spacing w:before="{before}" w:after="{after}" w:line="{line_twips}" w:lineRule="auto"/>'
                f"</w:pPr>"
            )
            runs_xml = _docx_render_runs(
                blk.runs,
                preset=preset,
                base_size_half_pt=h_half_pt,
                force_bold=True,
                color_hex=preset.heading_color_hex,
                hyperlinks=hyperlinks,
            )
            body_parts.append(f"<w:p>{ppr}{runs_xml}</w:p>")
            continue

        if blk.kind == "paragraph":
            eff_align = blk.align or preset.body_align
            jc = _docx_jc(eff_align)
            ind_xml = (
                f'<w:ind w:left="{int(round(content_w * blk.indent_left_pct / 100.0))}"/>'
                if blk.indent_left_pct
                else ""
            )
            after_sp = 40 if blk.tight else (100 if preset.name == "legal" else 120)
            ppr = (
                f'<w:pPr><w:jc w:val="{jc}"/>{ind_xml}'
                f'<w:spacing w:before="0" w:after="{after_sp}" w:line="{line_twips}" w:lineRule="auto"/>'
                f"</w:pPr>"
            )
            runs_xml = _docx_render_runs(
                blk.runs,
                preset=preset,
                base_size_half_pt=body_half_pt,
                hyperlinks=hyperlinks,
            )
            body_parts.append(f"<w:p>{ppr}{runs_xml}</w:p>")
            continue

        if blk.kind == "list_item":
            ilvl = max(0, min(3, int(blk.level or 0)))
            if blk.ordered:
                if not in_ordered_list:
                    cur_ordered_num_id = 2 + len(ordered_list_num_ids)
                    ordered_list_num_ids.append(cur_ordered_num_id)
                    in_ordered_list = True
                num_id = cur_ordered_num_id
            else:
                num_id = 1
            jc = _docx_jc(preset.body_align)
            ppr = (
                f'<w:pPr><w:pStyle w:val="ListParagraph"/>'
                f'<w:numPr><w:ilvl w:val="{ilvl}"/><w:numId w:val="{num_id}"/></w:numPr>'
                f'<w:jc w:val="{jc}"/>'
                f'<w:spacing w:before="0" w:after="80" w:line="{line_twips}" w:lineRule="auto"/>'
                f"</w:pPr>"
            )
            runs_xml = _docx_render_runs(
                blk.runs,
                preset=preset,
                base_size_half_pt=body_half_pt,
                hyperlinks=hyperlinks,
            )
            body_parts.append(f"<w:p>{ppr}{runs_xml}</w:p>")
            continue

        if blk.kind == "blockquote":
            ppr = (
                '<w:pPr><w:pStyle w:val="Quote"/>'
                '<w:pBdr><w:left w:val="single" w:sz="18" w:space="8" w:color="94A3B8"/></w:pBdr>'
                '<w:ind w:left="480" w:right="240"/>'
                f'<w:spacing w:before="80" w:after="120" w:line="{line_twips}" w:lineRule="auto"/>'
                "</w:pPr>"
            )
            runs_xml = _docx_render_runs(
                blk.runs,
                preset=preset,
                base_size_half_pt=body_half_pt,
                force_italic=True,
                color_hex="475569",
                hyperlinks=hyperlinks,
            )
            body_parts.append(f"<w:p>{ppr}{runs_xml}</w:p>")
            continue

        if blk.kind == "code_block":
            code_lines = blk.code.split("\n") or [""]
            c_half_pt = max(16, body_half_pt - 4)
            for idx_c, c_ln in enumerate(code_lines):
                ppr = (
                    '<w:pPr><w:shd w:val="clear" w:color="auto" w:fill="F3F4F6"/>'
                    '<w:ind w:left="240" w:right="240"/>'
                    f'<w:spacing w:before="{80 if idx_c == 0 else 0}" w:after="{80 if idx_c == len(code_lines) - 1 else 0}" w:line="240" w:lineRule="auto"/>'
                    "</w:pPr>"
                )
                txt = _xml_esc(c_ln)
                body_parts.append(
                    f"<w:p>{ppr}<w:r><w:rPr>{_docx_rfonts(preset.mono_family)}"
                    f'<w:sz w:val="{c_half_pt}"/><w:szCs w:val="{c_half_pt}"/></w:rPr>'
                    f'<w:t xml:space="preserve">{txt}</w:t></w:r></w:p>'
                )
            continue

        if blk.kind == "table":
            all_rows = [blk.headers] + list(blk.rows)
            col_count = max(1, len(blk.headers))
            is_borderless = (borders_mode == "none") or (borders_mode == "auto" and blk.borderless)

            # Estimate proportional column widths from max text length
            col_weights: list[float] = [6.0] * col_count
            for r_cells in all_rows:
                for ci in range(min(col_count, len(r_cells))):
                    w_len = max(4.0, min(60.0, float(len(_runs_plain_text(r_cells[ci])))))
                    if w_len > col_weights[ci]:
                        col_weights[ci] = w_len
            total_w = sum(col_weights) or float(col_count)
            col_twips = [max(700, int(round(content_w * w / total_w))) for w in col_weights]
            # Adjust rounding diff on last column
            diff = content_w - sum(col_twips)
            col_twips[-1] = max(700, col_twips[-1] + diff)

            if is_borderless:
                borders_xml = (
                    '<w:tblBorders>'
                    '<w:top w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
                    '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
                    '<w:bottom w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
                    '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
                    '<w:insideH w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
                    '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
                    '</w:tblBorders>'
                )
            else:
                bc = preset.border_color_hex
                borders_xml = (
                    '<w:tblBorders>'
                    f'<w:top w:val="single" w:sz="4" w:space="0" w:color="{bc}"/>'
                    f'<w:left w:val="single" w:sz="4" w:space="0" w:color="{bc}"/>'
                    f'<w:bottom w:val="single" w:sz="4" w:space="0" w:color="{bc}"/>'
                    f'<w:right w:val="single" w:sz="4" w:space="0" w:color="{bc}"/>'
                    f'<w:insideH w:val="single" w:sz="4" w:space="0" w:color="{bc}"/>'
                    f'<w:insideV w:val="single" w:sz="4" w:space="0" w:color="{bc}"/>'
                    '</w:tblBorders>'
                )

            tbl_pr = (
                f'<w:tblPr><w:tblW w:w="{content_w}" w:type="dxa"/>'
                f'<w:tblLayout w:type="fixed"/>{borders_xml}'
                '<w:tblCellMar>'
                '<w:top w:w="70" w:type="dxa"/><w:left w:w="110" w:type="dxa"/>'
                '<w:bottom w:w="70" w:type="dxa"/><w:right w:w="110" w:type="dxa"/>'
                '</w:tblCellMar></w:tblPr>'
            )
            tbl_grid = "<w:tblGrid>" + "".join(f'<w:gridCol w:w="{cw}"/>' for cw in col_twips) + "</w:tblGrid>"

            row_xmls: list[str] = []
            for r_idx, row_cells in enumerate(all_rows):
                is_hdr = (r_idx == 0) and (not is_borderless)
                tr_pr = "<w:trPr><w:cantSplit/>" + ("<w:tblHeader/>" if is_hdr else "") + "</w:trPr>"
                tc_xmls: list[str] = []
                for c_idx in range(col_count):
                    cell_runs = row_cells[c_idx] if c_idx < len(row_cells) else []
                    al = blk.alignments[c_idx] if c_idx < len(blk.alignments) else "left"
                    shd = f'<w:shd w:val="clear" w:color="auto" w:fill="{preset.header_fill_hex}"/>' if is_hdr else ""
                    tc_pr = f'<w:tcPr><w:tcW w:w="{col_twips[c_idx]}" w:type="dxa"/>{shd}<w:vAlign w:val="top"/></w:tcPr>'
                    p_runs = _docx_render_runs(
                        cell_runs,
                        preset=preset,
                        base_size_half_pt=body_half_pt if is_borderless else max(18, body_half_pt - 2),
                        force_bold=is_hdr,
                        hyperlinks=hyperlinks,
                    )
                    cell_p = (
                        f'<w:p><w:pPr><w:jc w:val="{_docx_jc(al)}"/>'
                        f'<w:spacing w:before="0" w:after="40" w:line="{line_twips}" w:lineRule="auto"/></w:pPr>'
                        f"{p_runs}</w:p>"
                    )
                    tc_xmls.append(f"<w:tc>{tc_pr}{cell_p}</w:tc>")
                row_xmls.append(f"<w:tr>{tr_pr}{''.join(tc_xmls)}</w:tr>")

            body_parts.append(f"<w:tbl>{tbl_pr}{tbl_grid}{''.join(row_xmls)}</w:tbl>")
            body_parts.append('<w:p><w:pPr><w:spacing w:before="0" w:after="80"/></w:pPr></w:p>')

    if not body_parts:
        body_parts.append("<w:p/>")

    pg_sz_orient = ' w:orient="landscape"' if landscape else ""
    footer_ref = '<w:footerReference w:type="default" r:id="rIdFooter1"/>' if page_numbers else ""
    sect_pr = (
        f"<w:sectPr>{footer_ref}"
        f'<w:pgSz w:w="{page_w}" w:h="{page_h}"{pg_sz_orient}/>'
        f'<w:pgMar w:top="{marg_t}" w:right="{marg_r}" w:bottom="{marg_b}" w:left="{marg_l}" w:header="708" w:footer="708" w:gutter="0"/>'
        "</w:sectPr>"
    )

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:document xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<w:body>{''.join(body_parts)}{sect_pr}</w:body></w:document>"
    )

    # Styles
    heading_styles_xml: list[str] = []
    for idx_h, h_pt in enumerate(preset.heading_pts, start=1):
        h_sz = int(round(h_pt * 2))
        heading_styles_xml.append(
            f'<w:style w:type="paragraph" w:styleId="Heading{idx_h}">'
            f'<w:name w:val="heading {idx_h}"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/>'
            '<w:pPr><w:keepNext/><w:keepLines/></w:pPr>'
            f'<w:rPr>{_docx_rfonts(preset.font_family)}<w:b/><w:bCs/>'
            f'<w:color w:val="{preset.heading_color_hex}"/><w:sz w:val="{h_sz}"/><w:szCs w:val="{h_sz}"/></w:rPr>'
            "</w:style>"
        )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        "<w:docDefaults>"
        f'<w:rPrDefault><w:rPr>{_docx_rfonts(preset.font_family)}'
        f'<w:sz w:val="{body_half_pt}"/><w:szCs w:val="{body_half_pt}"/>'
        '<w:lang w:val="ru-RU" w:eastAsia="ru-RU" w:bidi="ru-RU"/></w:rPr></w:rPrDefault>'
        f'<w:pPrDefault><w:pPr><w:spacing w:after="100" w:line="{line_twips}" w:lineRule="auto"/></w:pPr></w:pPrDefault>'
        "</w:docDefaults>"
        '<w:style w:type="paragraph" w:default="1" w:styleId="Normal">'
        f'<w:name w:val="Normal"/><w:pPr><w:jc w:val="{_docx_jc(preset.body_align)}"/></w:pPr></w:style>'
        + "".join(heading_styles_xml)
        + '<w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/></w:style>'
        + '<w:style w:type="paragraph" w:styleId="Quote"><w:name w:val="Quote"/><w:basedOn w:val="Normal"/></w:style>'
        + "</w:styles>"
    )

    # Numbering (abstract 0 = bullets, abstract 1 = decimal ordered, plus per-list restart overrides)
    ul_lvls = "".join(
        f'<w:lvl w:ilvl="{lvl}"><w:start w:val="1"/><w:numFmt w:val="bullet"/>'
        f'<w:lvlText w:val="•"/><w:lvlJc w:val="left"/>'
        f'<w:pPr><w:ind w:left="{420 * (lvl + 1)}" w:hanging="240"/></w:pPr>'
        f'<w:rPr>{_docx_rfonts(preset.font_family)}</w:rPr></w:lvl>'
        for lvl in range(4)
    )
    ol_lvls = "".join(
        f'<w:lvl w:ilvl="{lvl}"><w:start w:val="1"/><w:numFmt w:val="decimal"/>'
        f'<w:lvlText w:val="%{lvl + 1}."/><w:lvlJc w:val="left"/>'
        f'<w:pPr><w:ind w:left="{420 * (lvl + 1)}" w:hanging="280"/></w:pPr>'
        f'<w:rPr>{_docx_rfonts(preset.font_family)}</w:rPr></w:lvl>'
        for lvl in range(4)
    )
    num_instances = ['<w:num w:numId="1"><w:abstractNumId w:val="0"/></w:num>']
    for nid in ordered_list_num_ids or [2]:
        num_instances.append(
            f'<w:num w:numId="{nid}"><w:abstractNumId w:val="1"/>'
            '<w:lvlOverride w:ilvl="0"><w:startOverride w:val="1"/></w:lvlOverride></w:num>'
        )
    numbering_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:numbering xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        f'<w:abstractNum w:abstractNumId="0"><w:multiLevelType w:val="hybridMultilevel"/>{ul_lvls}</w:abstractNum>'
        f'<w:abstractNum w:abstractNumId="1"><w:multiLevelType w:val="hybridMultilevel"/>{ol_lvls}</w:abstractNum>'
        + "".join(num_instances)
        + "</w:numbering>"
    )

    settings_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:settings xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:updateFields w:val="true"/>'
        '<w:defaultTabStop w:val="708"/>'
        "</w:settings>"
    )

    footer_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<w:ftr xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">'
        '<w:p><w:pPr><w:jc w:val="center"/></w:pPr>'
        f'<w:r><w:rPr>{_docx_rfonts(preset.font_family)}<w:sz w:val="20"/><w:szCs w:val="20"/><w:color w:val="64748B"/></w:rPr>'
        '<w:fldChar w:fldCharType="begin"/></w:r>'
        f'<w:r><w:rPr>{_docx_rfonts(preset.font_family)}<w:sz w:val="20"/><w:szCs w:val="20"/><w:color w:val="64748B"/></w:rPr>'
        '<w:instrText xml:space="preserve"> PAGE </w:instrText></w:r>'
        f'<w:r><w:rPr>{_docx_rfonts(preset.font_family)}<w:sz w:val="20"/><w:szCs w:val="20"/><w:color w:val="64748B"/></w:rPr>'
        '<w:fldChar w:fldCharType="separate"/></w:r>'
        f'<w:r><w:rPr>{_docx_rfonts(preset.font_family)}<w:sz w:val="20"/><w:szCs w:val="20"/><w:color w:val="64748B"/></w:rPr>'
        '<w:t>1</w:t></w:r>'
        f'<w:r><w:rPr>{_docx_rfonts(preset.font_family)}<w:sz w:val="20"/><w:szCs w:val="20"/><w:color w:val="64748B"/></w:rPr>'
        '<w:fldChar w:fldCharType="end"/></w:r>'
        "</w:p></w:ftr>"
    )

    doc_rels_items = [
        '<Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>',
        '<Relationship Id="rIdNumbering" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>',
        '<Relationship Id="rIdSettings" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" Target="settings.xml"/>',
    ]
    if page_numbers:
        doc_rels_items.append(
            '<Relationship Id="rIdFooter1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>'
        )
    for rid, url in hyperlinks:
        doc_rels_items.append(
            f'<Relationship Id="{rid}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink" '
            f'Target="{_xml_esc(url)}" TargetMode="External"/>'
        )
    doc_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(doc_rels_items)
        + "</Relationships>"
    )

    content_types_overrides = [
        '<Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>',
        '<Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>',
        '<Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>',
        '<Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
    ]
    if page_numbers:
        content_types_overrides.append(
            '<Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>'
        )
    content_types_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(content_types_overrides)
        + "</Types>"
    )

    root_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
        "</Relationships>"
    )

    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" '
        'xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{_xml_esc(title or 'Document')}</dc:title>"
        "<dc:creator>ZeroHub</dc:creator>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{now_iso}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now_iso}</dcterms:modified>'
        "</cp:coreProperties>"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>ZeroHub Document Generator</Application>"
        "</Properties>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels_xml.encode("utf-8"))
        zf.writestr("docProps/core.xml", core_xml.encode("utf-8"))
        zf.writestr("docProps/app.xml", app_xml.encode("utf-8"))
        zf.writestr("word/document.xml", document_xml.encode("utf-8"))
        zf.writestr("word/styles.xml", styles_xml.encode("utf-8"))
        zf.writestr("word/numbering.xml", numbering_xml.encode("utf-8"))
        zf.writestr("word/settings.xml", settings_xml.encode("utf-8"))
        zf.writestr("word/_rels/document.xml.rels", doc_rels_xml.encode("utf-8"))
        if page_numbers:
            zf.writestr("word/footer1.xml", footer_xml.encode("utf-8"))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 6. Pure-Python TrueType Parser & PDF 1.4 Generator (`/Type0` + `/Identity-H` + `/ToUnicode`)
# ---------------------------------------------------------------------------


@dataclass
class _TrueTypeFont:
    ps_name: str
    raw_ttf: bytes
    units_per_em: int
    bbox: tuple[int, int, int, int]
    ascent: int
    descent: int
    cap_height: int
    italic_angle: float
    widths_raw: list[int]
    bmp_cmap: dict[int, int]
    fmt12_starts: list[int]
    fmt12_groups: list[tuple[int, int, int]]

    def gid_for_cp(self, cp: int) -> int:
        gid = self.bmp_cmap.get(cp)
        if gid is not None:
            return gid
        if self.fmt12_starts:
            idx = bisect.bisect_right(self.fmt12_starts, cp) - 1
            if idx >= 0:
                s_cp, e_cp, s_gid = self.fmt12_groups[idx]
                if s_cp <= cp <= e_cp:
                    return s_gid + (cp - s_cp)
        return 0

    def width_1000(self, gid: int) -> int:
        if 0 <= gid < len(self.widths_raw):
            aw = self.widths_raw[gid]
        elif self.widths_raw:
            aw = self.widths_raw[-1]
        else:
            aw = self.units_per_em // 2
        return int(round(aw * 1000.0 / max(1, self.units_per_em)))

    def measure_text(self, text: str, font_size: float) -> float:
        total = 0
        for ch in text:
            gid = self.gid_for_cp(ord(ch))
            total += self.width_1000(gid)
        return (total * font_size) / 1000.0


def _extract_single_ttf_from_ttc(data: bytes) -> bytes:
    """Extract the first TrueType font from a `.ttc` collection as a standalone `.ttf` binary."""
    if len(data) < 16 or data[:4] != b"ttcf":
        return data
    num_fonts = struct.unpack_from(">I", data, 8)[0]
    if num_fonts < 1 or len(data) < 16:
        raise ValueError("Empty TTC font collection")
    first_off = struct.unpack_from(">I", data, 12)[0]
    sfnt_ver, num_tables = struct.unpack_from(">IH", data, first_off)
    tables: list[tuple[bytes, int, bytes]] = []
    rec_off = first_off + 12
    for idx in range(num_tables):
        tag, csum, offset, length = struct.unpack_from(">4sIII", data, rec_off + idx * 16)
        tables.append((tag, csum, data[offset : offset + length]))
    search_range = 1
    entry_sel = 0
    while search_range * 2 <= num_tables:
        search_range *= 2
        entry_sel += 1
    search_range *= 16
    range_shift = num_tables * 16 - search_range
    header = struct.pack(">IHHHH", sfnt_ver, num_tables, search_range, entry_sel, range_shift)
    cur_data_off = 12 + num_tables * 16
    dir_parts: list[bytes] = []
    body_parts: list[bytes] = []
    for tag, csum, tbl_bytes in tables:
        dir_parts.append(struct.pack(">4sIII", tag, csum, cur_data_off, len(tbl_bytes)))
        pad = (-len(tbl_bytes)) % 4
        body_parts.append(tbl_bytes + (b"\x00" * pad))
        cur_data_off += len(tbl_bytes) + pad
    return header + b"".join(dir_parts) + b"".join(body_parts)


@lru_cache(maxsize=8)
def _load_truetype_font(font_path_str: str) -> Optional[_TrueTypeFont]:
    """Parse TrueType `.ttf`/`.ttc` tables (`head`, `hhea`, `hmtx`, `maxp`, `OS/2`, `post`, `cmap`) via stdlib `struct`."""
    try:
        p = Path(font_path_str)
        if not p.is_file():
            return None
        raw = p.read_bytes()
        if raw[:4] == b"ttcf":
            raw = _extract_single_ttf_from_ttc(raw)
        if len(raw) < 12:
            return None
        sfnt_ver, num_tables = struct.unpack_from(">IH", raw, 0)
        # Only TrueType outlines (`0x00010000` or `true`); reject CFF OpenType (`OTTO`) which uses CIDFontType0
        if sfnt_ver not in (0x00010000, 0x74727565):
            return None
        tables: dict[bytes, tuple[int, int]] = {}
        for idx in range(num_tables):
            off_rec = 12 + idx * 16
            if off_rec + 16 > len(raw):
                break
            tag, _csum, offset, length = struct.unpack_from(">4sIII", raw, off_rec)
            tables[tag] = (offset, length)

        for req in (b"head", b"hhea", b"maxp", b"hmtx", b"cmap"):
            if req not in tables:
                return None

        head_off, _ = tables[b"head"]
        units_per_em = struct.unpack_from(">H", raw, head_off + 18)[0] or 1000
        xmin, ymin, xmax, ymax = struct.unpack_from(">hhhh", raw, head_off + 36)

        hhea_off, _ = tables[b"hhea"]
        ascent, descent = struct.unpack_from(">hh", raw, hhea_off + 4)
        num_hmetrics = struct.unpack_from(">H", raw, hhea_off + 34)[0]

        maxp_off, _ = tables[b"maxp"]
        num_glyphs = struct.unpack_from(">H", raw, maxp_off + 4)[0]

        cap_height = int(round(ascent * 0.72))
        if b"OS/2" in tables:
            os2_off, os2_len = tables[b"OS/2"]
            if os2_len >= 72:
                os2_ver = struct.unpack_from(">H", raw, os2_off)[0]
                typo_asc, typo_desc = struct.unpack_from(">hh", raw, os2_off + 68)
                if typo_asc > 0:
                    ascent = typo_asc
                if typo_desc < 0:
                    descent = typo_desc
                if os2_ver >= 2 and os2_len >= 90:
                    ch_val = struct.unpack_from(">h", raw, os2_off + 88)[0]
                    if ch_val > 0:
                        cap_height = ch_val

        italic_angle = 0.0
        if b"post" in tables:
            post_off, post_len = tables[b"post"]
            if post_len >= 8:
                fixed_ang = struct.unpack_from(">i", raw, post_off + 4)[0]
                italic_angle = round(fixed_ang / 65536.0, 2)

        hmtx_off, _ = tables[b"hmtx"]
        widths_raw: list[int] = []
        last_aw = units_per_em // 2
        for g in range(num_hmetrics):
            aw = struct.unpack_from(">H", raw, hmtx_off + g * 4)[0]
            widths_raw.append(aw)
            last_aw = aw
        while len(widths_raw) < num_glyphs:
            widths_raw.append(last_aw)

        cmap_off, _ = tables[b"cmap"]
        num_subtables = struct.unpack_from(">H", raw, cmap_off + 2)[0]
        fmt12_off: Optional[int] = None
        fmt4_off: Optional[int] = None
        for idx in range(num_subtables):
            plat, enc, sub_rel = struct.unpack_from(">HHI", raw, cmap_off + 4 + idx * 8)
            sub_abs = cmap_off + sub_rel
            if sub_abs + 2 > len(raw):
                continue
            fmt = struct.unpack_from(">H", raw, sub_abs)[0]
            if fmt == 12 and (plat, enc) in ((3, 10), (0, 4)):
                fmt12_off = sub_abs
            elif fmt == 4 and (plat, enc) in ((3, 1), (0, 3)):
                if fmt4_off is None or (plat, enc) == (3, 1):
                    fmt4_off = sub_abs

        bmp_cmap: dict[int, int] = {}
        fmt12_starts: list[int] = []
        fmt12_groups: list[tuple[int, int, int]] = []

        if fmt4_off is not None:
            seg_count_x2 = struct.unpack_from(">H", raw, fmt4_off + 6)[0]
            seg_count = seg_count_x2 // 2
            end_codes_off = fmt4_off + 14
            start_codes_off = end_codes_off + seg_count * 2 + 2
            id_delta_off = start_codes_off + seg_count * 2
            id_ro_off = id_delta_off + seg_count * 2
            for s_idx in range(seg_count):
                end_c = struct.unpack_from(">H", raw, end_codes_off + s_idx * 2)[0]
                start_c = struct.unpack_from(">H", raw, start_codes_off + s_idx * 2)[0]
                delta = struct.unpack_from(">h", raw, id_delta_off + s_idx * 2)[0]
                ro = struct.unpack_from(">H", raw, id_ro_off + s_idx * 2)[0]
                if start_c == 0xFFFF and end_c == 0xFFFF:
                    break
                for cp in range(start_c, end_c + 1):
                    if ro == 0:
                        gid = (cp + delta) & 0xFFFF
                    else:
                        addr = (id_ro_off + s_idx * 2) + ro + (cp - start_c) * 2
                        if addr + 2 > len(raw):
                            continue
                        raw_gid = struct.unpack_from(">H", raw, addr)[0]
                        gid = (raw_gid + delta) & 0xFFFF if raw_gid != 0 else 0
                    if gid != 0 and gid < num_glyphs:
                        bmp_cmap[cp] = gid

        if fmt12_off is not None:
            n_groups = struct.unpack_from(">I", raw, fmt12_off + 12)[0]
            for g_idx in range(n_groups):
                g_off = fmt12_off + 16 + g_idx * 12
                if g_off + 12 > len(raw):
                    break
                s_cp, e_cp, s_gid = struct.unpack_from(">III", raw, g_off)
                fmt12_starts.append(s_cp)
                fmt12_groups.append((s_cp, e_cp, s_gid))
                if not bmp_cmap and s_cp <= 0xFFFF:
                    cap_end = min(e_cp, 0xFFFF)
                    for cp in range(s_cp, cap_end + 1):
                        gid = s_gid + (cp - s_cp)
                        if gid < num_glyphs:
                            bmp_cmap[cp] = gid

        if not bmp_cmap and not fmt12_groups:
            return None

        scale = 1000.0 / max(1, units_per_em)
        bbox = (
            int(round(xmin * scale)),
            int(round(ymin * scale)),
            int(round(xmax * scale)),
            int(round(ymax * scale)),
        )
        clean_ps = re.sub(r"[^A-Za-z0-9_-]", "", p.stem) or "EmbeddedTTF"
        return _TrueTypeFont(
            ps_name=clean_ps[:48],
            raw_ttf=raw,
            units_per_em=units_per_em,
            bbox=bbox,
            ascent=int(round(ascent * scale)),
            descent=int(round(descent * scale)),
            cap_height=int(round(cap_height * scale)),
            italic_angle=italic_angle,
            widths_raw=widths_raw,
            bmp_cmap=bmp_cmap,
            fmt12_starts=fmt12_starts,
            fmt12_groups=fmt12_groups,
        )
    except Exception:
        return None


def _candidate_font_search_dirs() -> list[Path]:
    dirs: list[Path] = []
    windir = os.environ.get("WINDIR") or os.environ.get("SystemRoot") or ""
    if windir:
        dirs.append(Path(windir) / "Fonts")
    if os.name == "nt":
        dirs.append(Path("C:/Windows/Fonts"))
    dirs.extend(
        [
            Path("/usr/share/fonts"),
            Path("/usr/local/share/fonts"),
            Path("/System/Library/Fonts"),
            Path("/Library/Fonts"),
        ]
    )
    out: list[Path] = []
    seen: set[str] = set()
    for d in dirs:
        try:
            if d.is_dir():
                k = str(d.resolve()).lower()
                if k not in seen:
                    seen.add(k)
                    out.append(d)
        except OSError:
            continue
    return out


def _find_font_file(names: tuple[str, ...], search_dirs: list[Path]) -> Optional[Path]:
    # Direct lookup first (instant on Windows `%WINDIR%/Fonts`)
    for d in search_dirs:
        for nm in names:
            cand = d / nm
            try:
                if cand.is_file():
                    return cand
            except OSError:
                continue
    # Shallow recursive lookup for Linux `/usr/share/fonts/**/`
    names_low = {nm.lower(): idx for idx, nm in enumerate(names)}
    best: Optional[tuple[int, Path]] = None
    for d in search_dirs:
        if os.name == "nt" and d.name.lower() == "fonts":
            continue
        try:
            for root_s, _dirs, files in os.walk(d):
                for fn in files:
                    rank = names_low.get(fn.lower())
                    if rank is not None:
                        if best is None or rank < best[0]:
                            best = (rank, Path(root_s) / fn)
                            if rank == 0:
                                return best[1]
        except OSError:
            continue
    return best[1] if best else None


def _discover_pdf_fonts(style_preset: str) -> dict[str, Optional[_TrueTypeFont]]:
    search_dirs = _candidate_font_search_dirs()
    is_serif = str(style_preset or "").strip().lower() == "legal"
    if is_serif:
        specs = {
            "R": ("times.ttf", "LiberationSerif-Regular.ttf", "DejaVuSerif.ttf", "FreeSerif.ttf"),
            "B": ("timesbd.ttf", "LiberationSerif-Bold.ttf", "DejaVuSerif-Bold.ttf", "FreeSerifBold.ttf"),
            "I": ("timesi.ttf", "LiberationSerif-Italic.ttf", "DejaVuSerif-Italic.ttf", "FreeSerifItalic.ttf"),
            "BI": ("timesbi.ttf", "LiberationSerif-BoldItalic.ttf", "DejaVuSerif-BoldItalic.ttf", "FreeSerifBoldItalic.ttf"),
            "M": ("cour.ttf", "consola.ttf", "LiberationMono-Regular.ttf", "DejaVuSansMono.ttf"),
        }
    else:
        specs = {
            "R": ("arial.ttf", "calibri.ttf", "segoeui.ttf", "DejaVuSans.ttf", "LiberationSans-Regular.ttf", "FreeSans.ttf"),
            "B": ("arialbd.ttf", "calibrib.ttf", "segoeuib.ttf", "DejaVuSans-Bold.ttf", "LiberationSans-Bold.ttf", "FreeSansBold.ttf"),
            "I": ("ariali.ttf", "calibrii.ttf", "segoeuii.ttf", "DejaVuSans-Oblique.ttf", "LiberationSans-Italic.ttf", "FreeSansOblique.ttf"),
            "BI": ("arialbi.ttf", "calibriz.ttf", "segoeuiz.ttf", "DejaVuSans-BoldOblique.ttf", "LiberationSans-BoldItalic.ttf", "FreeSansBoldOblique.ttf"),
            "M": ("consola.ttf", "cour.ttf", "DejaVuSansMono.ttf", "LiberationMono-Regular.ttf"),
        }
    found: dict[str, Optional[_TrueTypeFont]] = {}
    for role, filenames in specs.items():
        fp = _find_font_file(filenames, search_dirs)
        found[role] = _load_truetype_font(str(fp)) if fp is not None else None
    reg = found.get("R")
    if reg is not None:
        for role in ("B", "I", "BI", "M"):
            if found.get(role) is None:
                found[role] = reg
    return found


_TRANSLIT_MAP: dict[str, str] = {
    "А": "A", "Б": "B", "В": "V", "Г": "G", "Д": "D", "Е": "E", "Ё": "Yo", "Ж": "Zh",
    "З": "Z", "И": "I", "Й": "Y", "К": "K", "Л": "L", "М": "M", "Н": "N", "О": "O",
    "П": "P", "Р": "R", "С": "S", "Т": "T", "У": "U", "Ф": "F", "Х": "Kh", "Ц": "Ts",
    "Ч": "Ch", "Ш": "Sh", "Щ": "Shch", "Ъ": "", "Ы": "Y", "Ь": "", "Э": "E", "Ю": "Yu", "Я": "Ya",
    "а": "a", "б": "b", "в": "v", "г": "g", "д": "d", "е": "e", "ё": "yo", "ж": "zh",
    "з": "z", "и": "i", "й": "y", "к": "k", "л": "l", "м": "m", "н": "n", "о": "o",
    "п": "p", "р": "r", "с": "s", "т": "t", "у": "u", "ф": "f", "х": "kh", "ц": "ts",
    "ч": "ch", "ш": "sh", "щ": "shch", "ъ": "", "ы": "y", "ь": "", "э": "e", "ю": "yu", "я": "ya",
    "Ә": "A", "ә": "a", "Ғ": "Gh", "ғ": "gh", "Қ": "Q", "қ": "q", "Ң": "Ng", "ң": "ng",
    "Ө": "O", "ө": "o", "Ұ": "U", "ұ": "u", "Ү": "U", "ү": "u", "Һ": "H", "һ": "h",
    "І": "I", "і": "i", "№": "No.", "«": '"', "»": '"', "—": "-", "–": "-", "•": "*",
}


def _safe_type1_text(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ord(ch) < 128:
            out.append(ch)
        elif ch in _TRANSLIT_MAP:
            out.append(_TRANSLIT_MAP[ch])
        else:
            try:
                ch.encode("cp1252")
                out.append(ch)
            except UnicodeEncodeError:
                out.append("?")
    return "".join(out)


def _pdf_escape_literal(text: str) -> str:
    s = _safe_type1_text(text)
    raw = s.encode("cp1252", errors="replace")
    parts: list[str] = []
    for b in raw:
        if b == 0x5C:
            parts.append("\\\\")
        elif b == 0x28:
            parts.append("\\(")
        elif b == 0x29:
            parts.append("\\)")
        elif 32 <= b <= 126:
            parts.append(chr(b))
        else:
            parts.append(f"\\{b:03o}")
    return "(" + "".join(parts) + ")"


def _hex_to_rgb_floats(hex_str: str) -> tuple[float, float, float]:
    h = (hex_str or "000000").strip().lstrip("#")
    if len(h) != 6:
        return (0.0, 0.0, 0.0)
    try:
        return (int(h[0:2], 16) / 255.0, int(h[2:4], 16) / 255.0, int(h[4:6], 16) / 255.0)
    except ValueError:
        return (0.0, 0.0, 0.0)


@dataclass
class _PdfWordAtom:
    text: str
    role: str  # R | B | I | BI | M
    size: float
    underline: bool = False
    strike: bool = False
    color_rgb: tuple[float, float, float] = (0.0, 0.0, 0.0)
    is_space: bool = False
    width: float = 0.0


class _PdfLayoutEngine:
    def __init__(
        self,
        *,
        preset: _StylePreset,
        landscape: bool,
        page_numbers: bool,
        table_borders: str,
        fonts: dict[str, Optional[_TrueTypeFont]],
    ) -> None:
        self.preset = preset
        self.page_w = 841.89 if landscape else 595.28
        self.page_h = 595.28 if landscape else 841.89
        self.margin_l = _mm_to_pt(preset.margin_left_mm)
        self.margin_r = _mm_to_pt(preset.margin_right_mm)
        self.margin_t = _mm_to_pt(preset.margin_top_mm)
        self.margin_b = _mm_to_pt(preset.margin_bottom_mm)
        self.content_w = max(120.0, self.page_w - self.margin_l - self.margin_r)
        self.page_numbers = page_numbers
        self.table_borders = str(table_borders or "auto").strip().lower()
        self.fonts = fonts
        self.use_ttf = fonts.get("R") is not None
        self.used_gids: dict[str, dict[int, int]] = {k: {0: 0} for k in ("R", "B", "I", "BI", "M")}
        self.used_roles: set[str] = set()
        self.pages: list[list[str]] = [[]]
        self.cursor_y = self.page_h - self.margin_t

    def _font_role(self, run: InlineRun, *, force_bold: bool = False, force_italic: bool = False) -> str:
        if run.code:
            return "M"
        b = force_bold or run.bold
        it = force_italic or run.italic
        if b and it:
            return "BI"
        if b:
            return "B"
        if it:
            return "I"
        return "R"

    def _measure(self, text: str, role: str, size: float) -> float:
        if self.use_ttf:
            ttf = self.fonts.get(role) or self.fonts["R"]
            assert ttf is not None
            return ttf.measure_text(text, size)
        safe = _safe_type1_text(text)
        factor = 0.60 if role == "M" else (0.54 if role in ("B", "BI") else 0.50)
        return len(safe) * size * factor

    def _encode_text_op(self, text: str, role: str) -> str:
        self.used_roles.add(role)
        if self.use_ttf:
            ttf = self.fonts.get(role) or self.fonts["R"]
            assert ttf is not None
            hex_parts: list[str] = []
            gid_map = self.used_gids[role]
            for ch in text:
                cp = ord(ch)
                gid = ttf.gid_for_cp(cp)
                if gid == 0 and ch == "\u00a0":
                    gid = ttf.gid_for_cp(32)
                if gid not in gid_map and cp > 0:
                    gid_map[gid] = cp
                hex_parts.append(f"{gid:04X}")
            return "<" + "".join(hex_parts) + ">"
        return _pdf_escape_literal(text)

    def _new_page(self) -> None:
        self.pages.append([])
        self.cursor_y = self.page_h - self.margin_t

    def _ensure_space(self, needed_h: float) -> None:
        if self.cursor_y - needed_h < self.margin_b and self.pages[-1]:
            self._new_page()

    def _runs_to_wrapped_lines(
        self,
        runs: list[InlineRun],
        *,
        max_width: float,
        base_size: float,
        force_bold: bool = False,
        force_italic: bool = False,
        color_rgb: tuple[float, float, float] = (0.0, 0.0, 0.0),
    ) -> list[list[_PdfWordAtom]]:
        # Break into paragraphs by explicit line breaks
        segments: list[list[_PdfWordAtom]] = [[]]
        for run in runs:
            if run.line_break:
                segments.append([])
                continue
            role = self._font_role(run, force_bold=force_bold, force_italic=force_italic)
            sz = max(7.5, base_size - 1.0) if run.code else base_size
            col = (0.114, 0.306, 0.847) if run.link_url else color_rgb
            tokens = re.findall(r"\s+|\S+", run.text)
            for tok in tokens:
                is_sp = tok.isspace()
                t_val = " " if is_sp else tok
                w_val = self._measure(t_val, role, sz)
                segments[-1].append(
                    _PdfWordAtom(
                        text=t_val,
                        role=role,
                        size=sz,
                        underline=bool(run.underline or run.link_url),
                        strike=bool(run.strike),
                        color_rgb=col,
                        is_space=is_sp,
                        width=w_val,
                    )
                )

        wrapped: list[list[_PdfWordAtom]] = []
        eff_max = max(24.0, max_width)
        for seg in segments:
            if not seg:
                wrapped.append([])
                continue
            cur_line: list[_PdfWordAtom] = []
            cur_w = 0.0
            for atom in seg:
                if atom.is_space and not cur_line:
                    continue
                if not atom.is_space and atom.width > eff_max:
                    # Hard-break an overly long word/URL by character
                    if cur_line:
                        while cur_line and cur_line[-1].is_space:
                            cur_line.pop()
                        wrapped.append(cur_line)
                        cur_line = []
                        cur_w = 0.0
                    chunk = ""
                    chunk_w = 0.0
                    for ch in atom.text:
                        cw = self._measure(ch, atom.role, atom.size)
                        if chunk and chunk_w + cw > eff_max:
                            wrapped.append(
                                [
                                    _PdfWordAtom(
                                        text=chunk,
                                        role=atom.role,
                                        size=atom.size,
                                        underline=atom.underline,
                                        strike=atom.strike,
                                        color_rgb=atom.color_rgb,
                                        is_space=False,
                                        width=chunk_w,
                                    )
                                ]
                            )
                            chunk = ch
                            chunk_w = cw
                        else:
                            chunk += ch
                            chunk_w += cw
                    if chunk:
                        cur_line = [
                            _PdfWordAtom(
                                text=chunk,
                                role=atom.role,
                                size=atom.size,
                                underline=atom.underline,
                                strike=atom.strike,
                                color_rgb=atom.color_rgb,
                                is_space=False,
                                width=chunk_w,
                            )
                        ]
                        cur_w = chunk_w
                    continue

                if cur_line and not atom.is_space and (cur_w + atom.width > eff_max):
                    while cur_line and cur_line[-1].is_space:
                        cur_line.pop()
                    if cur_line:
                        wrapped.append(cur_line)
                    cur_line = [atom]
                    cur_w = atom.width
                else:
                    cur_line.append(atom)
                    cur_w += atom.width
            while cur_line and cur_line[-1].is_space:
                cur_line.pop()
            if cur_line:
                wrapped.append(cur_line)
        return wrapped or [[]]

    def _draw_line(
        self,
        atoms: list[_PdfWordAtom],
        *,
        x_left: float,
        y_baseline: float,
        max_width: float,
        align: str,
        is_last_line: bool,
    ) -> None:
        if not atoms:
            return
        total_w = sum(a.width for a in atoms)
        space_indices = [idx for idx, a in enumerate(atoms) if a.is_space]
        extra_per_space = 0.0
        start_x = x_left
        if align == "center":
            start_x = x_left + max(0.0, (max_width - total_w) / 2.0)
        elif align == "right":
            start_x = x_left + max(0.0, max_width - total_w)
        elif align == "justify" and not is_last_line and space_indices and total_w < max_width:
            extra_per_space = min(14.0, (max_width - total_w) / len(space_indices))

        cmds = self.pages[-1]
        cur_x = start_x
        cmds.append("BT")
        for a in atoms:
            if a.is_space:
                cur_x += a.width + extra_per_space
                continue
            r, g, b = a.color_rgb
            encoded = self._encode_text_op(a.text, a.role)
            cmds.append(
                f"{r:.3f} {g:.3f} {b:.3f} rg /F{a.role} {a.size:.2f} Tf "
                f"1 0 0 1 {cur_x:.2f} {y_baseline:.2f} Tm {encoded} Tj"
            )
            if a.underline or a.strike:
                cmds.append("ET")
                cmds.append(f"{r:.3f} {g:.3f} {b:.3f} RG 0.6 w")
                if a.underline:
                    uy = y_baseline - a.size * 0.14
                    cmds.append(f"{cur_x:.2f} {uy:.2f} m {cur_x + a.width:.2f} {uy:.2f} l S")
                if a.strike:
                    sy = y_baseline + a.size * 0.28
                    cmds.append(f"{cur_x:.2f} {sy:.2f} m {cur_x + a.width:.2f} {sy:.2f} l S")
                cmds.append("BT")
            cur_x += a.width
        cmds.append("ET")

    def render_blocks(self, blocks: list[DocBlock]) -> None:
        line_mult = max(1.15, self.preset.line_spacing + 0.15)
        body_sz = self.preset.body_pt
        heading_rgb = _hex_to_rgb_floats(self.preset.heading_color_hex)
        border_rgb = _hex_to_rgb_floats(self.preset.border_color_hex)
        hdr_fill_rgb = _hex_to_rgb_floats(self.preset.header_fill_hex)

        for blk in blocks:
            if blk.kind == "pagebreak":
                if self.pages[-1]:
                    self._new_page()
                continue

            if blk.kind == "hr":
                self._ensure_space(16.0)
                self.cursor_y -= 8.0
                self.pages[-1].append(
                    f"0.80 0.84 0.88 RG 0.7 w {self.margin_l:.2f} {self.cursor_y:.2f} m "
                    f"{self.page_w - self.margin_r:.2f} {self.cursor_y:.2f} l S"
                )
                self.cursor_y -= 8.0
                continue

            if blk.kind == "heading":
                lvl = max(1, min(4, int(blk.level or 1)))
                h_sz = self.preset.heading_pts[lvl - 1]
                lh = h_sz * line_mult
                x_off = self.content_w * (blk.indent_left_pct / 100.0)
                w_avail = max(80.0, self.content_w - x_off)
                lines = self._runs_to_wrapped_lines(
                    blk.runs,
                    max_width=w_avail,
                    base_size=h_sz,
                    force_bold=True,
                    color_rgb=heading_rgb,
                )
                sp_before = 10.0 if self.pages[-1] else 0.0
                # keep_with_next: ensure room for heading + at least 2 body lines
                self._ensure_space(sp_before + len(lines) * lh + body_sz * line_mult * 2.0)
                if self.pages[-1]:
                    self.cursor_y -= sp_before
                align = blk.align or ("center" if (self.preset.name == "legal" and lvl == 1) else "left")
                for idx_l, ln in enumerate(lines):
                    self.cursor_y -= lh
                    self._draw_line(
                        ln,
                        x_left=self.margin_l + x_off,
                        y_baseline=self.cursor_y + lh * 0.25,
                        max_width=w_avail,
                        align=align,
                        is_last_line=(idx_l == len(lines) - 1),
                    )
                self.cursor_y -= 5.0
                continue

            if blk.kind == "paragraph":
                lh = body_sz * line_mult
                x_off = self.content_w * (blk.indent_left_pct / 100.0)
                w_avail = max(80.0, self.content_w - x_off)
                align = blk.align or self.preset.body_align
                lines = self._runs_to_wrapped_lines(blk.runs, max_width=w_avail, base_size=body_sz)
                for idx_l, ln in enumerate(lines):
                    self._ensure_space(lh)
                    self.cursor_y -= lh
                    self._draw_line(
                        ln,
                        x_left=self.margin_l + x_off,
                        y_baseline=self.cursor_y + lh * 0.25,
                        max_width=w_avail,
                        align=align,
                        is_last_line=(idx_l == len(lines) - 1),
                    )
                self.cursor_y -= 2.0 if blk.tight else 6.0
                continue

            if blk.kind == "list_item":
                lh = body_sz * line_mult
                indent_pt = 16.0 * (blk.level + 1)
                marker_txt = blk.marker or "•"
                marker_w = max(14.0, self._measure(marker_txt + " ", "R", body_sz) + 2.0)
                text_x = self.margin_l + indent_pt + marker_w
                w_avail = max(80.0, self.content_w - indent_pt - marker_w)
                lines = self._runs_to_wrapped_lines(blk.runs, max_width=w_avail, base_size=body_sz)
                for idx_l, ln in enumerate(lines):
                    self._ensure_space(lh)
                    self.cursor_y -= lh
                    base_y = self.cursor_y + lh * 0.25
                    if idx_l == 0:
                        m_atom = _PdfWordAtom(
                            text=marker_txt,
                            role="R",
                            size=body_sz,
                            width=self._measure(marker_txt, "R", body_sz),
                        )
                        self._draw_line(
                            [m_atom],
                            x_left=self.margin_l + indent_pt,
                            y_baseline=base_y,
                            max_width=marker_w,
                            align="left",
                            is_last_line=True,
                        )
                    self._draw_line(
                        ln,
                        x_left=text_x,
                        y_baseline=base_y,
                        max_width=w_avail,
                        align=self.preset.body_align,
                        is_last_line=(idx_l == len(lines) - 1),
                    )
                self.cursor_y -= 3.5
                continue

            if blk.kind == "blockquote":
                lh = body_sz * line_mult
                x_left = self.margin_l + 18.0
                w_avail = max(80.0, self.content_w - 26.0)
                lines = self._runs_to_wrapped_lines(
                    blk.runs,
                    max_width=w_avail,
                    base_size=body_sz,
                    force_italic=True,
                    color_rgb=(0.28, 0.33, 0.41),
                )
                for idx_l, ln in enumerate(lines):
                    self._ensure_space(lh)
                    top_y = self.cursor_y
                    self.cursor_y -= lh
                    self.pages[-1].append(
                        f"0.58 0.64 0.72 RG 2.0 w {self.margin_l + 8.0:.2f} {self.cursor_y:.2f} m "
                        f"{self.margin_l + 8.0:.2f} {top_y:.2f} l S"
                    )
                    self._draw_line(
                        ln,
                        x_left=x_left,
                        y_baseline=self.cursor_y + lh * 0.25,
                        max_width=w_avail,
                        align="left",
                        is_last_line=(idx_l == len(lines) - 1),
                    )
                self.cursor_y -= 6.0
                continue

            if blk.kind == "code_block":
                c_sz = max(8.0, body_sz - 2.0)
                lh = c_sz * 1.35
                code_lines = blk.code.split("\n") or [""]
                for c_ln in code_lines:
                    w_lines = self._runs_to_wrapped_lines(
                        [InlineRun(text=c_ln or " ", code=True)],
                        max_width=self.content_w - 16.0,
                        base_size=c_sz + 1.0,
                    )
                    for ln in w_lines:
                        self._ensure_space(lh)
                        top_y = self.cursor_y
                        self.cursor_y -= lh
                        self.pages[-1].append(
                            f"0.953 0.957 0.965 rg {self.margin_l:.2f} {self.cursor_y:.2f} "
                            f"{self.content_w:.2f} {top_y - self.cursor_y:.2f} re f"
                        )
                        self._draw_line(
                            ln,
                            x_left=self.margin_l + 8.0,
                            y_baseline=self.cursor_y + lh * 0.26,
                            max_width=self.content_w - 16.0,
                            align="left",
                            is_last_line=True,
                        )
                self.cursor_y -= 6.0
                continue

            if blk.kind == "table":
                self._render_table(blk, body_sz=body_sz, line_mult=line_mult, border_rgb=border_rgb, hdr_fill_rgb=hdr_fill_rgb)

    def _render_table(
        self,
        blk: DocBlock,
        *,
        body_sz: float,
        line_mult: float,
        border_rgb: tuple[float, float, float],
        hdr_fill_rgb: tuple[float, float, float],
    ) -> None:
        all_rows = [blk.headers] + list(blk.rows)
        col_count = max(1, len(blk.headers))
        is_borderless = (self.table_borders == "none") or (self.table_borders == "auto" and blk.borderless)
        cell_sz = body_sz if is_borderless else max(8.5, body_sz - 1.0)
        lh = cell_sz * line_mult
        pad_x = 5.0
        pad_y = 4.0

        weights = [6.0] * col_count
        for row in all_rows:
            for ci in range(min(col_count, len(row))):
                w_len = max(4.0, min(55.0, float(len(_runs_plain_text(row[ci])))))
                if w_len > weights[ci]:
                    weights[ci] = w_len
        tot = sum(weights) or float(col_count)
        col_ws = [max(36.0, self.content_w * w / tot) for w in weights]
        scale = self.content_w / sum(col_ws)
        col_ws = [w * scale for w in col_ws]

        def _measure_row(row_cells: list[list[InlineRun]], *, is_hdr: bool) -> tuple[float, list[list[list[_PdfWordAtom]]]]:
            wrapped_cols: list[list[list[_PdfWordAtom]]] = []
            max_lines = 1
            for ci in range(col_count):
                runs = row_cells[ci] if ci < len(row_cells) else []
                w_lines = self._runs_to_wrapped_lines(
                    runs,
                    max_width=max(16.0, col_ws[ci] - 2 * pad_x),
                    base_size=cell_sz,
                    force_bold=is_hdr,
                )
                wrapped_cols.append(w_lines)
                if len(w_lines) > max_lines:
                    max_lines = len(w_lines)
            row_h = max_lines * lh + 2 * pad_y
            return row_h, wrapped_cols

        def _draw_row(row_h: float, wrapped_cols: list[list[list[_PdfWordAtom]]], *, is_hdr: bool) -> None:
            y_top = self.cursor_y
            y_bot = y_top - row_h
            cmds = self.pages[-1]
            cur_x = self.margin_l
            for ci in range(col_count):
                cw = col_ws[ci]
                if is_hdr and not is_borderless:
                    r, g, b = hdr_fill_rgb
                    cmds.append(f"{r:.3f} {g:.3f} {b:.3f} rg {cur_x:.2f} {y_bot:.2f} {cw:.2f} {row_h:.2f} re f")
                if not is_borderless:
                    br, bg, bb = border_rgb
                    cmds.append(f"{br:.3f} {bg:.3f} {bb:.3f} RG 0.5 w {cur_x:.2f} {y_bot:.2f} {cw:.2f} {row_h:.2f} re S")
                al = blk.alignments[ci] if ci < len(blk.alignments) else "left"
                cell_lines = wrapped_cols[ci]
                y_line = y_top - pad_y
                for idx_l, ln in enumerate(cell_lines):
                    y_line -= lh
                    self._draw_line(
                        ln,
                        x_left=cur_x + pad_x,
                        y_baseline=y_line + lh * 0.25,
                        max_width=max(12.0, cw - 2 * pad_x),
                        align=al,
                        is_last_line=(idx_l == len(cell_lines) - 1),
                    )
                cur_x += cw
            self.cursor_y = y_bot

        hdr_h, hdr_wrapped = _measure_row(all_rows[0], is_hdr=(not is_borderless))
        for r_idx, row_cells in enumerate(all_rows):
            is_hdr = (r_idx == 0) and (not is_borderless)
            r_h, r_wrapped = (hdr_h, hdr_wrapped) if r_idx == 0 else _measure_row(row_cells, is_hdr=False)
            if self.cursor_y - r_h < self.margin_b and self.pages[-1]:
                self._new_page()
                if r_idx > 0 and not is_borderless:
                    _draw_row(hdr_h, hdr_wrapped, is_hdr=True)
            _draw_row(r_h, r_wrapped, is_hdr=is_hdr)
        self.cursor_y -= 6.0

    def _add_page_numbers(self) -> None:
        if not self.page_numbers:
            return
        total = len(self.pages)
        num_sz = 9.5
        y_num = max(16.0, self.margin_b * 0.45)
        for idx, page_cmds in enumerate(self.pages, start=1):
            label = f"{idx} / {total}" if total > 1 else f"{idx}"
            w_lbl = self._measure(label, "R", num_sz)
            x_lbl = (self.page_w - w_lbl) / 2.0
            encoded = self._encode_text_op(label, "R")
            page_cmds.append(
                f"BT 0.39 0.45 0.55 rg /FR {num_sz:.2f} Tf 1 0 0 1 {x_lbl:.2f} {y_num:.2f} Tm {encoded} Tj ET"
            )

    def build_pdf_bytes(self, *, title: str = "") -> bytes:
        self._add_page_numbers()
        if not self.used_roles:
            self.used_roles.add("R")

        objects: dict[int, bytes] = {}
        next_id = 3  # 1 = Catalog, 2 = Info

        def alloc() -> int:
            nonlocal next_id
            oid = next_id
            next_id += 1
            return oid

        # Fonts
        font_res_entries: list[str] = []
        if self.use_ttf:
            # Deduplicate identical underlying TTF files across roles
            ttf_stream_cache: dict[int, int] = {}
            for role in sorted(self.used_roles):
                ttf = self.fonts.get(role) or self.fonts["R"]
                assert ttf is not None
                ttf_key = id(ttf)
                if ttf_key not in ttf_stream_cache:
                    stream_oid = alloc()
                    compressed = zlib.compress(ttf.raw_ttf, level=6)
                    objects[stream_oid] = (
                        f"<< /Length {len(compressed)} /Length1 {len(ttf.raw_ttf)} /Filter /FlateDecode >>\n"
                        f"stream\n".encode("ascii")
                        + compressed
                        + b"\nendstream"
                    )
                    ttf_stream_cache[ttf_key] = stream_oid
                font_file_oid = ttf_stream_cache[ttf_key]

                fd_oid = alloc()
                bx0, by0, bx1, by1 = ttf.bbox
                ps_nm = f"{ttf.ps_name}_{role}"
                objects[fd_oid] = (
                    f"<< /Type /FontDescriptor /FontName /{ps_nm} /Flags 32 "
                    f"/FontBBox [{bx0} {by0} {bx1} {by1}] "
                    f"/ItalicAngle {ttf.italic_angle:.2f} /Ascent {ttf.ascent} "
                    f"/Descent {ttf.descent} /CapHeight {ttf.cap_height} /StemV 80 "
                    f"/FontFile2 {font_file_oid} 0 R >>"
                ).encode("ascii")

                # Compact /W width runs for used GIDs
                gids_sorted = sorted(self.used_gids[role].keys())
                w_entries: list[str] = []
                idx_g = 0
                while idx_g < len(gids_sorted):
                    start_g = gids_sorted[idx_g]
                    run_ws = [str(ttf.width_1000(start_g))]
                    cur_g = start_g
                    idx_g += 1
                    while idx_g < len(gids_sorted) and gids_sorted[idx_g] == cur_g + 1:
                        cur_g = gids_sorted[idx_g]
                        run_ws.append(str(ttf.width_1000(cur_g)))
                        idx_g += 1
                    w_entries.append(f"{start_g} [{' '.join(run_ws)}]")

                cid_oid = alloc()
                objects[cid_oid] = (
                    f"<< /Type /Font /Subtype /CIDFontType2 /BaseFont /{ps_nm} "
                    f"/CIDSystemInfo << /Registry (Adobe) /Ordering (Identity) /Supplement 0 >> "
                    f"/FontDescriptor {fd_oid} 0 R /DW 500 /W [{' '.join(w_entries)}] "
                    f"/CIDToGIDMap /Identity >>"
                ).encode("ascii")

                # /ToUnicode CMap
                bf_pairs: list[str] = []
                for gid, cp in sorted(self.used_gids[role].items()):
                    if gid == 0 or cp <= 0:
                        continue
                    try:
                        u_hex = chr(cp).encode("utf-16-be").hex().upper()
                        bf_pairs.append(f"<{gid:04X}> <{u_hex}>")
                    except Exception:
                        continue
                cmap_lines = [
                    "/CIDInit /ProcSet findresource begin",
                    "12 dict begin",
                    "begincmap",
                    "/CIDSystemInfo << /Registry (Adobe) /Ordering (UCS) /Supplement 0 >> def",
                    "/CMapName /Adobe-Identity-UCS def",
                    "/CMapType 2 def",
                    "1 begincodespacerange",
                    "<0000> <FFFF>",
                    "endcodespacerange",
                ]
                for chunk_start in range(0, len(bf_pairs), 100):
                    chunk = bf_pairs[chunk_start : chunk_start + 100]
                    cmap_lines.append(f"{len(chunk)} beginbfchar")
                    cmap_lines.extend(chunk)
                    cmap_lines.append("endbfchar")
                cmap_lines.extend(
                    [
                        "endcmap",
                        "CMapName currentdict /CMap defineresource pop",
                        "end",
                        "end",
                    ]
                )
                cmap_raw = ("\n".join(cmap_lines) + "\n").encode("ascii")
                cmap_comp = zlib.compress(cmap_raw, level=6)
                tounicode_oid = alloc()
                objects[tounicode_oid] = (
                    f"<< /Length {len(cmap_comp)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
                    + cmap_comp
                    + b"\nendstream"
                )

                type0_oid = alloc()
                objects[type0_oid] = (
                    f"<< /Type /Font /Subtype /Type0 /BaseFont /{ps_nm} "
                    f"/Encoding /Identity-H /DescendantFonts [{cid_oid} 0 R] "
                    f"/ToUnicode {tounicode_oid} 0 R >>"
                ).encode("ascii")
                font_res_entries.append(f"/F{role} {type0_oid} 0 R")
        else:
            is_serif = self.preset.name == "legal"
            type1_map = {
                "R": "Times-Roman" if is_serif else "Helvetica",
                "B": "Times-Bold" if is_serif else "Helvetica-Bold",
                "I": "Times-Italic" if is_serif else "Helvetica-Oblique",
                "BI": "Times-BoldItalic" if is_serif else "Helvetica-BoldOblique",
                "M": "Courier",
            }
            for role in sorted(self.used_roles):
                f_oid = alloc()
                objects[f_oid] = (
                    f"<< /Type /Font /Subtype /Type1 /BaseFont /{type1_map[role]} /Encoding /WinAnsiEncoding >>"
                ).encode("ascii")
                font_res_entries.append(f"/F{role} {f_oid} 0 R")

        pages_oid = alloc()
        page_oids: list[int] = []
        font_res_dict = f"<< /Font << {' '.join(font_res_entries)} >> >>"

        for page_cmds in self.pages:
            content_bytes = ("\n".join(page_cmds) + "\n").encode("ascii")
            comp_stream = zlib.compress(content_bytes, level=6)
            stream_oid = alloc()
            objects[stream_oid] = (
                f"<< /Length {len(comp_stream)} /Filter /FlateDecode >>\nstream\n".encode("ascii")
                + comp_stream
                + b"\nendstream"
            )
            p_oid = alloc()
            objects[p_oid] = (
                f"<< /Type /Page /Parent {pages_oid} 0 R "
                f"/MediaBox [0 0 {self.page_w:.2f} {self.page_h:.2f}] "
                f"/Resources {font_res_dict} /Contents {stream_oid} 0 R >>"
            ).encode("ascii")
            page_oids.append(p_oid)

        kids_str = " ".join(f"{pid} 0 R" for pid in page_oids)
        objects[pages_oid] = (
            f"<< /Type /Pages /Kids [{kids_str}] /Count {len(page_oids)} >>"
        ).encode("ascii")

        objects[1] = f"<< /Type /Catalog /Pages {pages_oid} 0 R >>".encode("ascii")
        title_lit = _pdf_escape_literal(title or "Document")
        objects[2] = (
            f"<< /Title {title_lit} /Producer (ZeroHub Pure-Python PDF 1.4 Generator) >>"
        ).encode("ascii")

        # Assemble final PDF with exact byte-offset xref table
        out = bytearray(b"%PDF-1.4\n%\xe2\xe3\xcf\xd3\n")
        total_objs = next_id
        offsets = [0] * total_objs
        for oid in range(1, total_objs):
            offsets[oid] = len(out)
            out.extend(f"{oid} 0 obj\n".encode("ascii"))
            out.extend(objects[oid])
            out.extend(b"\nendobj\n")

        xref_pos = len(out)
        out.extend(f"xref\n0 {total_objs}\n".encode("ascii"))
        out.extend(b"0000000000 65535 f \n")
        for oid in range(1, total_objs):
            out.extend(f"{offsets[oid]:010d} 00000 n \n".encode("ascii"))
        out.extend(
            f"trailer\n<< /Size {total_objs} /Root 1 0 R /Info 2 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("ascii")
        )
        return bytes(out)


def render_pdf_bytes(
    content: str,
    *,
    title: str = "",
    style_preset: str = "standard",
    page_orientation: str = "portrait",
    page_numbers: bool = True,
    table_borders: str = "auto",
) -> bytes:
    """Render extended Markdown document into a Unicode PDF 1.4 binary (TrueType `/Type0` + `/ToUnicode` or Type1 fallback)."""
    preset = _get_style_preset(style_preset)
    landscape = str(page_orientation or "portrait").strip().lower() == "landscape"
    fonts = _discover_pdf_fonts(preset.name)
    blocks = parse_document_blocks(content)
    engine = _PdfLayoutEngine(
        preset=preset,
        landscape=landscape,
        page_numbers=page_numbers,
        table_borders=table_borders,
        fonts=fonts,
    )
    engine.render_blocks(blocks)
    return engine.build_pdf_bytes(title=title)


# ---------------------------------------------------------------------------
# 7. XLSX Generator (100% Stdlib ECMA-376 SpreadsheetML ZIP)
# ---------------------------------------------------------------------------

_XLSX_SHEET_INVALID_RE = re.compile(r"[:\\/?*\[\]]+")
_NUMERIC_STR_RE = re.compile(r"^[+-]?(?:0|[1-9]\d*)(?:\.\d+)?$")


def _sanitize_xlsx_sheet_name(raw_name: str, existing_lower: set[str], fallback_idx: int) -> str:
    clean = _XLSX_SHEET_INVALID_RE.sub(" ", _xml_clean(raw_name)).strip(" '")
    clean = re.sub(r"\s+", " ", clean)
    if not clean:
        clean = f"Лист {fallback_idx}"
    base = clean[:31].rstrip(" '") or f"Лист {fallback_idx}"
    cand = base
    suffix_n = 2
    while cand.lower() in existing_lower:
        suf = f" ({suffix_n})"
        cand = base[: 31 - len(suf)].rstrip(" '") + suf
        suffix_n += 1
    existing_lower.add(cand.lower())
    return cand


def _col_index_to_letter(col_idx_1based: int) -> str:
    n = col_idx_1based
    chars: list[str] = []
    while n > 0:
        n, rem = divmod(n - 1, 26)
        chars.append(chr(65 + rem))
    return "".join(reversed(chars))


def _coerce_sheets_input(content: str, sheets: Any) -> list[tuple[str, list[list[Any]]]]:
    """Normalize `sheets` JSON or extract tables/CSV/lines from `content` into `(sheet_name, rows)` tuples."""
    parsed_sheets: list[tuple[str, list[list[Any]]]] = []

    if sheets is not None:
        if isinstance(sheets, dict):
            if "rows" in sheets or "headers" in sheets:
                sheets = [sheets]
            else:
                sheets = [{"name": k, "rows": v} for k, v in sheets.items()]
        if isinstance(sheets, list):
            for idx, item in enumerate(sheets, start=1):
                if not isinstance(item, dict):
                    continue
                s_name = str(item.get("name") or item.get("title") or f"Лист {idx}")
                rows_out: list[list[Any]] = []
                hdrs = item.get("headers")
                if isinstance(hdrs, list) and hdrs:
                    rows_out.append(list(hdrs))
                raw_rows = item.get("rows")
                if isinstance(raw_rows, list):
                    for r in raw_rows:
                        if isinstance(r, list):
                            rows_out.append(list(r))
                        elif isinstance(r, dict):
                            if not rows_out and not hdrs:
                                keys = list(r.keys())
                                rows_out.append(keys)
                                rows_out.append([r.get(k, "") for k in keys])
                            else:
                                keys = [str(k) for k in rows_out[0]] if rows_out else list(r.keys())
                                rows_out.append([r.get(k, "") for k in keys])
                        else:
                            rows_out.append([r])
                parsed_sheets.append((s_name, rows_out))

    if parsed_sheets:
        return parsed_sheets

    # Fallback: extract Markdown tables from content
    blocks = parse_document_blocks(content)
    last_heading = ""
    md_tables: list[tuple[str, list[list[Any]]]] = []
    for blk in blocks:
        if blk.kind == "heading":
            last_heading = _runs_plain_text(blk.runs).strip()
        elif blk.kind == "table":
            rows_tbl: list[list[Any]] = [
                [_runs_plain_text(c).strip() for c in blk.headers]
            ]
            for r in blk.rows:
                rows_tbl.append([_runs_plain_text(c).strip() for c in r])
            s_name = last_heading or f"Таблица {len(md_tables) + 1}"
            last_heading = ""
            md_tables.append((s_name, rows_tbl))
    if md_tables:
        return md_tables

    # Fallback: detect CSV/TSV lines
    raw_lines = [ln for ln in str(content or "").replace("\r\n", "\n").split("\n") if ln.strip()]
    if len(raw_lines) >= 2:
        for delim in ("\t", ";", ","):
            counts = [ln.count(delim) for ln in raw_lines[:10]]
            if counts and min(counts) >= 1 and max(counts) == min(counts):
                reader = csv.reader(io.StringIO("\n".join(raw_lines)), delimiter=delim)
                return [("Лист 1", [row for row in reader])]

    # Fallback: plain lines into a single structured table
    if raw_lines:
        return [("Лист 1", [["Содержимое"], *[[ln] for ln in raw_lines]])]
    return [("Лист 1", [[""]])]


def render_xlsx_bytes(
    content: str = "",
    *,
    sheets: Optional[Any] = None,
    title: str = "",
) -> bytes:
    """Render structured `sheets` or Markdown/CSV `content` into a valid ECMA-376 `.xlsx` workbook."""
    raw_sheets = _coerce_sheets_input(content, sheets)
    total_cells = sum(sum(len(r) for r in rows) for _, rows in raw_sheets)
    if total_cells > MAX_XLSX_CELLS:
        raise ValueError(
            f"Количество ячеек ({total_cells}) превышает допустимый лимит {MAX_XLSX_CELLS}."
        )

    sst_list: list[str] = []
    sst_index: dict[str, int] = {}

    def _intern_str(val: str) -> int:
        clean = _xml_clean(val)
        idx = sst_index.get(clean)
        if idx is None:
            idx = len(sst_list)
            sst_list.append(clean)
            sst_index[clean] = idx
        return idx

    used_names_low: set[str] = set()
    sheet_entries: list[tuple[str, str]] = []  # (sanitized_name, sheet_xml)

    for s_idx, (raw_name, rows) in enumerate(raw_sheets, start=1):
        s_name = _sanitize_xlsx_sheet_name(raw_name, used_names_low, s_idx)
        max_cols = max((len(r) for r in rows), default=1)
        col_max_lens = [10] * max(1, max_cols)

        row_xmls: list[str] = []
        for r_idx, row in enumerate(rows, start=1):
            is_hdr = r_idx == 1
            cell_xmls: list[str] = []
            for c_idx, val in enumerate(row, start=1):
                if c_idx - 1 >= len(col_max_lens):
                    col_max_lens.append(10)
                ref = f"{_col_index_to_letter(c_idx)}{r_idx}"
                if val is None or val == "":
                    cell_xmls.append(f'<c r="{ref}" s="{1 if is_hdr else 2}"/>')
                    continue
                if isinstance(val, bool):
                    cell_xmls.append(
                        f'<c r="{ref}" t="b" s="{1 if is_hdr else 2}"><v>{1 if val else 0}</v></c>'
                    )
                    continue
                if isinstance(val, (int, float)) and not isinstance(val, bool):
                    if math.isfinite(val):
                        num_s = str(val)
                        col_max_lens[c_idx - 1] = max(col_max_lens[c_idx - 1], len(num_s) + 2)
                        cell_xmls.append(
                            f'<c r="{ref}" t="n" s="{1 if is_hdr else 3}"><v>{num_s}</v></c>'
                        )
                        continue
                s_val = str(val)
                stripped_s = s_val.strip()
                if not is_hdr and stripped_s.startswith("=") and len(stripped_s) > 1:
                    formula = _xml_esc(stripped_s[1:])
                    col_max_lens[c_idx - 1] = max(col_max_lens[c_idx - 1], 14)
                    cell_xmls.append(f'<c r="{ref}" s="3"><f>{formula}</f></c>')
                    continue
                if not is_hdr and _NUMERIC_STR_RE.match(stripped_s) and len(stripped_s) <= 15:
                    col_max_lens[c_idx - 1] = max(col_max_lens[c_idx - 1], len(stripped_s) + 2)
                    cell_xmls.append(f'<c r="{ref}" t="n" s="3"><v>{stripped_s}</v></c>')
                    continue
                vis_len = min(55, max((len(ln) for ln in s_val.split("\n")), default=len(s_val)) + 3)
                col_max_lens[c_idx - 1] = max(col_max_lens[c_idx - 1], vis_len)
                si = _intern_str(s_val)
                cell_xmls.append(
                    f'<c r="{ref}" t="s" s="{1 if is_hdr else 2}"><v>{si}</v></c>'
                )
            row_xmls.append(f'<row r="{r_idx}">{"".join(cell_xmls)}</row>')

        cols_xml = (
            "<cols>"
            + "".join(
                f'<col min="{ci}" max="{ci}" width="{min(55, max(10, w))}" customWidth="1"/>'
                for ci, w in enumerate(col_max_lens, start=1)
            )
            + "</cols>"
        )
        tab_sel = ' tabSelected="1"' if s_idx == 1 else ""
        freeze_pane = (
            '<pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/>'
            if len(rows) >= 1
            else ""
        )
        sheet_xml = (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
            f'<sheetViews><sheetView{tab_sel} workbookViewId="0">{freeze_pane}</sheetView></sheetViews>'
            '<sheetFormatPr defaultRowHeight="18"/>'
            f"{cols_xml}<sheetData>{''.join(row_xmls)}</sheetData>"
            "</worksheet>"
        )
        sheet_entries.append((s_name, sheet_xml))

    sst_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<sst xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" count="{len(sst_list)}" uniqueCount="{len(sst_list)}">'
        + "".join(f'<si><t xml:space="preserve">{_xml_esc(s)}</t></si>' for s in sst_list)
        + "</sst>"
    )

    styles_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        '<fonts count="2">'
        '<font><sz val="11"/><name val="Calibri"/></font>'
        '<font><b/><sz val="11"/><name val="Calibri"/></font>'
        '</fonts>'
        '<fills count="3">'
        '<fill><patternFill patternType="none"/></fill>'
        '<fill><patternFill patternType="gray125"/></fill>'
        '<fill><patternFill patternType="solid"><fgColor rgb="FFF3F4F6"/><bgColor indexed="64"/></patternFill></fill>'
        '</fills>'
        '<borders count="2">'
        '<border><left/><right/><top/><bottom/><diagonal/></border>'
        '<border>'
        '<left style="thin"><color rgb="FFCBD5E1"/></left>'
        '<right style="thin"><color rgb="FFCBD5E1"/></right>'
        '<top style="thin"><color rgb="FFCBD5E1"/></top>'
        '<bottom style="thin"><color rgb="FFCBD5E1"/></bottom>'
        '<diagonal/></border>'
        '</borders>'
        '<cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs>'
        '<cellXfs count="4">'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/>'
        '<xf numFmtId="0" fontId="1" fillId="2" borderId="1" xfId="0" applyFont="1" applyFill="1" applyBorder="1" applyAlignment="1">'
        '<alignment vertical="center" wrapText="1"/></xf>'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">'
        '<alignment vertical="top" wrapText="1"/></xf>'
        '<xf numFmtId="0" fontId="0" fillId="0" borderId="1" xfId="0" applyBorder="1" applyAlignment="1">'
        '<alignment horizontal="right" vertical="top"/></xf>'
        '</cellXfs>'
        '</styleSheet>'
    )

    wb_sheets_xml = "".join(
        f'<sheet name="{_xml_esc(name)}" sheetId="{idx}" r:id="rId{idx}"/>'
        for idx, (name, _) in enumerate(sheet_entries, start=1)
    )
    workbook_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        f"<sheets>{wb_sheets_xml}</sheets></workbook>"
    )

    wb_rels_items = [
        f'<Relationship Id="rId{idx}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet{idx}.xml"/>'
        for idx in range(1, len(sheet_entries) + 1)
    ]
    n_sheets = len(sheet_entries)
    wb_rels_items.append(
        f'<Relationship Id="rId{n_sheets + 1}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>'
    )
    wb_rels_items.append(
        f'<Relationship Id="rId{n_sheets + 2}" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/sharedStrings" Target="sharedStrings.xml"/>'
    )
    wb_rels_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        + "".join(wb_rels_items)
        + "</Relationships>"
    )

    ct_overrides = [
        '<Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>',
        '<Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/>',
        '<Override PartName="/xl/sharedStrings.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sharedStrings+xml"/>',
        '<Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>',
        '<Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>',
        *(
            f'<Override PartName="/xl/worksheets/sheet{idx}.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
            for idx in range(1, n_sheets + 1)
        ),
    ]
    ct_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        + "".join(ct_overrides)
        + "</Types>"
    )
    root_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/>'
        '<Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>'
        '<Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>'
        "</Relationships>"
    )
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    core_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties" '
        'xmlns:dc="http://purl.org/dc/elements/1.1/" xmlns:dcterms="http://purl.org/dc/terms/" '
        'xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">'
        f"<dc:title>{_xml_esc(title or 'Workbook')}</dc:title><dc:creator>ZeroHub</dc:creator>"
        f'<dcterms:created xsi:type="dcterms:W3CDTF">{now_iso}</dcterms:created>'
        f'<dcterms:modified xsi:type="dcterms:W3CDTF">{now_iso}</dcterms:modified>'
        "</cp:coreProperties>"
    )
    app_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">'
        "<Application>ZeroHub Document Generator</Application></Properties>"
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", ct_xml.encode("utf-8"))
        zf.writestr("_rels/.rels", root_rels.encode("utf-8"))
        zf.writestr("docProps/core.xml", core_xml.encode("utf-8"))
        zf.writestr("docProps/app.xml", app_xml.encode("utf-8"))
        zf.writestr("xl/workbook.xml", workbook_xml.encode("utf-8"))
        zf.writestr("xl/_rels/workbook.xml.rels", wb_rels_xml.encode("utf-8"))
        zf.writestr("xl/styles.xml", styles_xml.encode("utf-8"))
        zf.writestr("xl/sharedStrings.xml", sst_xml.encode("utf-8"))
        for idx, (_, sheet_xml) in enumerate(sheet_entries, start=1):
            zf.writestr(f"xl/worksheets/sheet{idx}.xml", sheet_xml.encode("utf-8"))
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 8. CSV / TSV / RTF / HTML / MD / TXT / JSON Generators
# ---------------------------------------------------------------------------


def render_csv_bytes(
    content: str = "",
    *,
    sheets: Optional[Any] = None,
    delimiter: str = ",",
    with_bom: bool = True,
) -> bytes:
    """Render tabular data to CSV/TSV; `.csv` uses `utf-8-sig` (UTF-8 BOM) for MS Excel Cyrillic compatibility."""
    s_io = io.StringIO()
    writer = csv.writer(s_io, delimiter=delimiter, lineterminator="\r\n")
    if sheets is not None:
        coerced = _coerce_sheets_input(content, sheets)
        for row in coerced[0][1]:
            writer.writerow(["" if v is None else str(v) for v in row])
        text_out = s_io.getvalue()
    else:
        blocks = parse_document_blocks(content)
        tables = [b for b in blocks if b.kind == "table"]
        if tables:
            for t_idx, tbl in enumerate(tables):
                if t_idx > 0:
                    writer.writerow([])
                writer.writerow([_runs_plain_text(c).strip() for c in tbl.headers])
                for r in tbl.rows:
                    writer.writerow([_runs_plain_text(c).strip() for c in r])
            text_out = s_io.getvalue()
        else:
            text_out = str(content or "").replace("\r\n", "\n").replace("\n", "\r\n")
    return text_out.encode("utf-8-sig" if with_bom else "utf-8")


def _rtf_escape(text: str) -> str:
    out: list[str] = []
    for ch in text:
        if ch == "\\":
            out.append("\\\\")
        elif ch == "{":
            out.append("\\{")
        elif ch == "}":
            out.append("\\}")
        elif ch == "\n":
            out.append("\\line ")
        elif ch == "\t":
            out.append("\\tab ")
        elif ord(ch) < 128:
            out.append(ch)
        else:
            u16 = ch.encode("utf-16-le")
            for idx in range(0, len(u16), 2):
                code = struct.unpack_from("<H", u16, idx)[0]
                signed = code if code < 32768 else code - 65536
                out.append(f"\\uc1\\u{signed}?")
    return "".join(out)


def _rtf_runs(runs: list[InlineRun], *, base_half_pt: int, force_bold: bool = False, force_italic: bool = False) -> str:
    parts: list[str] = []
    for run in runs:
        if run.line_break:
            parts.append("\\line ")
            continue
        tags: list[str] = [f"\\f1\\fs{max(16, base_half_pt - 2)}" if run.code else f"\\f0\\fs{base_half_pt}"]
        if force_bold or run.bold:
            tags.append("\\b")
        if force_italic or run.italic:
            tags.append("\\i")
        if run.underline or run.link_url:
            tags.append("\\ul")
        if run.strike:
            tags.append("\\strike")
        parts.append("{" + "".join(tags) + " " + _rtf_escape(run.text) + "}")
    return "".join(parts)


def render_rtf_bytes(
    content: str,
    *,
    title: str = "",
    style_preset: str = "standard",
    page_orientation: str = "portrait",
    page_numbers: bool = True,
    table_borders: str = "auto",
) -> bytes:
    """Render extended Markdown document into standards-compliant RTF with `\\uc1\\uN?` Unicode escapes."""
    preset = _get_style_preset(style_preset)
    landscape = str(page_orientation or "portrait").strip().lower() == "landscape"
    paper_w = 16838 if landscape else 11906
    paper_h = 11906 if landscape else 16838
    marg_l = _mm_to_twips(preset.margin_left_mm)
    marg_r = _mm_to_twips(preset.margin_right_mm)
    marg_t = _mm_to_twips(preset.margin_top_mm)
    marg_b = _mm_to_twips(preset.margin_bottom_mm)
    content_w = max(2000, paper_w - marg_l - marg_r)
    body_half_pt = int(round(preset.body_pt * 2))
    borders_mode = str(table_borders or "auto").strip().lower()

    jc_map = {"left": "\\ql", "center": "\\qc", "right": "\\qr", "justify": "\\qj"}
    lines: list[str] = [
        "{\\rtf1\\ansi\\ansicpg1251\\deff0\\uc1",
        f"{{\\fonttbl{{\\f0\\froman {_rtf_escape(preset.font_family)};}}{{\\f1\\fmodern {_rtf_escape(preset.mono_family)};}}}}",
        "{\\colortbl;\\red0\\green0\\blue0;\\red71\\green85\\blue105;\\red203\\green213\\blue225;}",
        f"\\paperw{paper_w}\\paperh{paper_h}" + ("\\lndscpsxn" if landscape else ""),
        f"\\margl{marg_l}\\margr{marg_r}\\margt{marg_t}\\margb{marg_b}",
    ]
    if page_numbers:
        lines.append("{\\footer \\pard\\qc\\fs20\\cf2 {\\field{\\*\\fldinst PAGE}}\\par}")

    blocks = parse_document_blocks(content)
    for blk in blocks:
        if blk.kind == "pagebreak":
            lines.append("\\page")
        elif blk.kind == "hr":
            lines.append("\\pard\\brdrb\\brdrs\\brdrw10\\brdrcf3\\sa120\\par")
        elif blk.kind == "heading":
            lvl = max(1, min(4, int(blk.level or 1)))
            h_half = int(round(preset.heading_pts[lvl - 1] * 2))
            al = jc_map.get(blk.align or ("center" if preset.name == "legal" and lvl == 1 else "left"), "\\ql")
            li = f"\\li{int(round(content_w * blk.indent_left_pct / 100.0))}" if blk.indent_left_pct else ""
            lines.append(
                f"\\pard{al}{li}\\keepn\\sb200\\sa100 "
                + _rtf_runs(blk.runs, base_half_pt=h_half, force_bold=True)
                + "\\par"
            )
        elif blk.kind == "paragraph":
            al = jc_map.get(blk.align or preset.body_align, "\\ql")
            li = f"\\li{int(round(content_w * blk.indent_left_pct / 100.0))}" if blk.indent_left_pct else ""
            sa = 40 if blk.tight else 120
            lines.append(
                f"\\pard{al}{li}\\sl276\\slmult1\\sa{sa} "
                + _rtf_runs(blk.runs, base_half_pt=body_half_pt)
                + "\\par"
            )
        elif blk.kind == "list_item":
            indent_tw = 420 * (blk.level + 1)
            al = jc_map.get(preset.body_align, "\\ql")
            mk = _rtf_escape((blk.marker or "•") + " ")
            lines.append(
                f"\\pard{al}\\li{indent_tw}\\fi-260\\sa80 {mk}"
                + _rtf_runs(blk.runs, base_half_pt=body_half_pt)
                + "\\par"
            )
        elif blk.kind == "blockquote":
            lines.append(
                "\\pard\\ql\\li480\\sa120\\cf2 "
                + _rtf_runs(blk.runs, base_half_pt=body_half_pt, force_italic=True)
                + "\\cf1\\par"
            )
        elif blk.kind == "code_block":
            c_half = max(16, body_half_pt - 4)
            lines.append(
                f"\\pard\\ql\\li240\\sa120{{\\f1\\fs{c_half} " + _rtf_escape(blk.code) + "}\\par"
            )
        elif blk.kind == "table":
            all_rows = [blk.headers] + list(blk.rows)
            col_count = max(1, len(blk.headers))
            is_borderless = (borders_mode == "none") or (borders_mode == "auto" and blk.borderless)
            col_w = content_w // col_count
            bdr = (
                ""
                if is_borderless
                else "\\clbrdrt\\brdrs\\brdrw10\\clbrdrl\\brdrs\\brdrw10\\clbrdrb\\brdrs\\brdrw10\\clbrdrr\\brdrs\\brdrw10"
            )
            for r_idx, row in enumerate(all_rows):
                is_hdr = (r_idx == 0) and (not is_borderless)
                row_def = ["\\trowd\\trgaph108\\trkeep"]
                if is_hdr:
                    row_def.append("\\trhdr")
                for ci in range(col_count):
                    row_def.append(f"{bdr}\\cellx{(ci + 1) * col_w}")
                cells_rtf: list[str] = []
                for ci in range(col_count):
                    runs = row[ci] if ci < len(row) else []
                    al = jc_map.get(blk.alignments[ci] if ci < len(blk.alignments) else "left", "\\ql")
                    cells_rtf.append(
                        f"\\pard\\intbl{al} "
                        + _rtf_runs(runs, base_half_pt=body_half_pt, force_bold=is_hdr)
                        + "\\cell"
                    )
                lines.append("".join(row_def) + "".join(cells_rtf) + "\\row")
            lines.append("\\pard\\sa80\\par")

    lines.append("}")
    return ("\n".join(lines) + "\n").encode("ascii")


def _html_render_runs(runs: list[InlineRun]) -> str:
    parts: list[str] = []
    for run in runs:
        if run.line_break:
            parts.append("<br>")
            continue
        txt = html_lib.escape(run.text)
        if run.code:
            txt = f"<code>{txt}</code>"
        if run.strike:
            txt = f"<del>{txt}</del>"
        if run.underline and not run.link_url:
            txt = f"<u>{txt}</u>"
        if run.italic:
            txt = f"<em>{txt}</em>"
        if run.bold:
            txt = f"<strong>{txt}</strong>"
        if run.link_url:
            safe_url = html_lib.escape(run.link_url, quote=True)
            if safe_url.lower().startswith(("http://", "https://", "mailto:")):
                txt = f'<a href="{safe_url}" rel="noopener noreferrer">{txt}</a>'
        parts.append(txt)
    return "".join(parts)


def render_html_bytes(
    content: str,
    *,
    title: str = "",
    style_preset: str = "standard",
    page_orientation: str = "portrait",
    page_numbers: bool = True,
    table_borders: str = "auto",
) -> bytes:
    """Render extended Markdown into a clean self-contained print-ready A4 HTML5 document (zero scripts)."""
    preset = _get_style_preset(style_preset)
    landscape = str(page_orientation or "portrait").strip().lower() == "landscape"
    orient_css = "A4 landscape" if landscape else "A4 portrait"
    borders_mode = str(table_borders or "auto").strip().lower()
    blocks = parse_document_blocks(content)
    body_html: list[str] = []

    i = 0
    while i < len(blocks):
        blk = blocks[i]
        if blk.kind == "pagebreak":
            body_html.append('<div class="page-break"></div>')
        elif blk.kind == "hr":
            body_html.append("<hr>")
        elif blk.kind == "heading":
            lvl = max(1, min(4, int(blk.level or 1)))
            cls_parts: list[str] = []
            if blk.indent_left_pct:
                cls_parts.append("right-header")
            if blk.align == "center" or (preset.name == "legal" and lvl == 1 and not blk.align):
                cls_parts.append("text-center")
            elif blk.align == "right":
                cls_parts.append("text-right")
            cls_attr = f' class="{" ".join(cls_parts)}"' if cls_parts else ""
            body_html.append(f"<h{lvl}{cls_attr}>{_html_render_runs(blk.runs)}</h{lvl}>")
        elif blk.kind == "paragraph":
            cls_parts = []
            if blk.indent_left_pct:
                cls_parts.append("right-header")
            if blk.align == "center":
                cls_parts.append("text-center")
            elif blk.align == "right":
                cls_parts.append("text-right")
            elif blk.align == "left":
                cls_parts.append("text-left")
            if blk.tight:
                cls_parts.append("tight")
            cls_attr = f' class="{" ".join(cls_parts)}"' if cls_parts else ""
            body_html.append(f"<p{cls_attr}>{_html_render_runs(blk.runs)}</p>")
        elif blk.kind == "list_item":
            tag = "ol" if blk.ordered else "ul"
            items_html: list[str] = []
            while i < len(blocks) and blocks[i].kind == "list_item" and blocks[i].ordered == blk.ordered:
                items_html.append(f"<li>{_html_render_runs(blocks[i].runs)}</li>")
                i += 1
            body_html.append(f"<{tag}>{''.join(items_html)}</{tag}>")
            continue
        elif blk.kind == "blockquote":
            body_html.append(f"<blockquote>{_html_render_runs(blk.runs)}</blockquote>")
        elif blk.kind == "code_block":
            body_html.append(f"<pre><code>{html_lib.escape(blk.code)}</code></pre>")
        elif blk.kind == "table":
            is_borderless = (borders_mode == "none") or (borders_mode == "auto" and blk.borderless)
            tbl_cls = ' class="borderless"' if is_borderless else ""
            cell_tag = "td" if is_borderless else "th"
            hdr_cells = "".join(
                f'<{cell_tag} style="text-align:{blk.alignments[ci] if ci < len(blk.alignments) else "left"}">'
                f"{_html_render_runs(c)}</{cell_tag}>"
                for ci, c in enumerate(blk.headers)
            )
            rows_html = []
            for r in blk.rows:
                tds = "".join(
                    f'<td style="text-align:{blk.alignments[ci] if ci < len(blk.alignments) else "left"}">'
                    f"{_html_render_runs(c)}</td>"
                    for ci, c in enumerate(r)
                )
                rows_html.append(f"<tr>{tds}</tr>")
            if is_borderless:
                body_html.append(f"<table{tbl_cls}><tbody><tr>{hdr_cells}</tr>{''.join(rows_html)}</tbody></table>")
            else:
                body_html.append(
                    f"<table{tbl_cls}><thead><tr>{hdr_cells}</tr></thead><tbody>{''.join(rows_html)}</tbody></table>"
                )
        i += 1

    font_stack = (
        '"Times New Roman", "Liberation Serif", Georgia, serif'
        if preset.name == "legal"
        else f'"{preset.font_family}", "Segoe UI", Arial, sans-serif'
    )
    page_counter_css = (
        "@bottom-center { content: counter(page); font-size: 9.5pt; color: #64748b; }"
        if page_numbers
        else ""
    )
    page_w_mm = "297mm" if landscape else "210mm"
    html_doc = (
        "<!DOCTYPE html>\n"
        '<html lang="ru">\n<head>\n<meta charset="utf-8">\n'
        f"<title>{html_lib.escape(title or 'Document')}</title>\n"
        "<style>\n"
        f"@page {{ size: {orient_css}; margin: {preset.margin_top_mm}mm {preset.margin_right_mm}mm "
        f"{preset.margin_bottom_mm}mm {preset.margin_left_mm}mm; {page_counter_css} }}\n"
        "body { margin: 0; padding: 24px; background: #f8fafc; color: #111827; "
        f"font-family: {font_stack}; font-size: {preset.body_pt}pt; line-height: {preset.line_spacing}; }}\n"
        f".page {{ max-width: {page_w_mm}; margin: 0 auto; background: #fff; "
        f"padding: {preset.margin_top_mm}mm {preset.margin_right_mm}mm {preset.margin_bottom_mm}mm {preset.margin_left_mm}mm; "
        "box-sizing: border-box; box-shadow: 0 2px 12px rgba(15,23,42,.08); }\n"
        f"p, li {{ text-align: {preset.body_align}; margin: 0 0 0.55em; }}\n"
        "p.tight { margin-bottom: 0.15em; }\n"
        ".right-header { margin-left: 45%; text-align: left; }\n"
        ".text-center { text-align: center; }\n"
        ".text-right { text-align: right; }\n"
        ".text-left { text-align: left; }\n"
        f"h1, h2, h3, h4 {{ color: #{preset.heading_color_hex}; page-break-after: avoid; break-after: avoid; margin: 0.9em 0 0.45em; }}\n"
        f"h1 {{ font-size: {preset.heading_pts[0]}pt; }} h2 {{ font-size: {preset.heading_pts[1]}pt; }} "
        f"h3 {{ font-size: {preset.heading_pts[2]}pt; }} h4 {{ font-size: {preset.heading_pts[3]}pt; }}\n"
        "table { width: 100%; border-collapse: collapse; margin: 0.7em 0; }\n"
        f"th, td {{ border: 1px solid #{preset.border_color_hex}; padding: 5px 8px; vertical-align: top; }}\n"
        f"th {{ background: #{preset.header_fill_hex}; font-weight: 700; }}\n"
        "table.borderless th, table.borderless td { border: none; background: transparent; padding: 3px 6px; }\n"
        "blockquote { border-left: 3px solid #94a3b8; margin: 0.6em 0; padding: 0.2em 0 0.2em 12px; color: #475569; font-style: italic; }\n"
        "pre { background: #f3f4f6; padding: 10px 12px; border-radius: 4px; overflow-x: auto; font-size: 9.5pt; }\n"
        "code { font-family: Consolas, 'Courier New', monospace; background: #f3f4f6; padding: 0 3px; border-radius: 3px; }\n"
        "pre code { background: transparent; padding: 0; }\n"
        ".page-break { page-break-before: always; break-before: page; }\n"
        "@media print { body { background: #fff; padding: 0; } .page { box-shadow: none; padding: 0; max-width: none; } }\n"
        "</style>\n</head>\n<body>\n<main class=\"page\">\n"
        + "\n".join(body_html)
        + "\n</main>\n</body>\n</html>\n"
    )
    return html_doc.encode("utf-8")


def render_document_bytes(
    fmt: str,
    *,
    content: str = "",
    title: str = "",
    style_preset: str = "standard",
    page_orientation: str = "portrait",
    page_numbers: bool = True,
    table_borders: str = "auto",
    sheets: Optional[Any] = None,
) -> bytes:
    """Dispatch document rendering to the appropriate pure-Python stdlib format generator."""
    norm_fmt = normalize_doc_format(fmt)
    raw_content = str(content or "")
    if len(raw_content) > MAX_DOC_CONTENT_CHARS:
        raise ValueError(
            f"Длина входного текста ({len(raw_content)} симв.) превышает лимит {MAX_DOC_CONTENT_CHARS} символов."
        )
    if norm_fmt == "docx":
        return render_docx_bytes(
            raw_content,
            title=title,
            style_preset=style_preset,
            page_orientation=page_orientation,
            page_numbers=page_numbers,
            table_borders=table_borders,
        )
    if norm_fmt == "pdf":
        return render_pdf_bytes(
            raw_content,
            title=title,
            style_preset=style_preset,
            page_orientation=page_orientation,
            page_numbers=page_numbers,
            table_borders=table_borders,
        )
    if norm_fmt == "xlsx":
        return render_xlsx_bytes(raw_content, sheets=sheets, title=title)
    if norm_fmt == "csv":
        return render_csv_bytes(raw_content, sheets=sheets, delimiter=",", with_bom=True)
    if norm_fmt == "tsv":
        return render_csv_bytes(raw_content, sheets=sheets, delimiter="\t", with_bom=False)
    if norm_fmt == "rtf":
        return render_rtf_bytes(
            raw_content,
            title=title,
            style_preset=style_preset,
            page_orientation=page_orientation,
            page_numbers=page_numbers,
            table_borders=table_borders,
        )
    if norm_fmt == "html":
        return render_html_bytes(
            raw_content,
            title=title,
            style_preset=style_preset,
            page_orientation=page_orientation,
            page_numbers=page_numbers,
            table_borders=table_borders,
        )
    if norm_fmt == "md":
        body = raw_content.replace("\r\n", "\n")
        if title and not body.lstrip().startswith("# "):
            body = f"# {title}\n\n{body}"
        return body.encode("utf-8")
    if norm_fmt == "txt":
        return raw_content.replace("\r\n", "\n").encode("utf-8")
    if norm_fmt == "json":
        if sheets is not None and not raw_content.strip():
            return (json.dumps(sheets, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        try:
            parsed = json.loads(raw_content)
            return (json.dumps(parsed, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
        except Exception:
            return raw_content.encode("utf-8")
    raise ValueError(f"Неподдерживаемый формат документа: {norm_fmt}")


def export_document_to_dir(
    exports_dir: Path,
    *,
    filename: str,
    fmt: str = "",
    content: str = "",
    title: str = "",
    style_preset: str = "standard",
    page_orientation: str = "portrait",
    page_numbers: bool = True,
    table_borders: str = "auto",
    sheets: Optional[Any] = None,
    caption: str = "",
) -> dict[str, Any]:
    """Generate and atomically save a document inside `exports_dir`, returning path, URI, size, and card markdown."""
    norm_fmt = normalize_doc_format(fmt, filename)
    safe_filename = sanitize_export_filename(filename, norm_fmt)
    if not str(content or "").strip() and sheets is None:
        raise ValueError("Необходимо передать содержимое документа (`content`) или структуру листов (`sheets`).")

    exports_res = exports_dir.resolve(strict=False)
    target = (exports_res / safe_filename).resolve(strict=False)
    if target.parent != exports_res:
        raise PermissionError("Целевой путь файла выходит за пределы каталога экспорта чата.")

    payload = render_document_bytes(
        norm_fmt,
        content=content,
        title=title or Path(safe_filename).stem,
        style_preset=style_preset,
        page_orientation=page_orientation,
        page_numbers=page_numbers,
        table_borders=table_borders,
        sheets=sheets,
    )
    _atomic_write_bytes(target, payload)

    file_uri = format_export_file_uri(target)
    clean_cap = str(caption or title or Path(safe_filename).stem).replace("[", "(").replace("]", ")").strip()
    if not clean_cap:
        clean_cap = safe_filename
    card_md = f"![{clean_cap}]({file_uri})"
    return {
        "filename": safe_filename,
        "format": norm_fmt,
        "path": str(target),
        "file_uri": file_uri,
        "size_bytes": len(payload),
        "card_markdown": card_md,
    }


# ---------------------------------------------------------------------------
# 9. HMAC-SHA256 Token, Active Run Resolution, CLI Sync & Loopback MCP HTTP
# ---------------------------------------------------------------------------


def _compute_docs_mcp_signature(user_id: str, session_version: int, chat_id: str) -> str:
    msg = f"docs-mcp:v1:{user_id}:{int(session_version)}:{chat_id}".encode("utf-8")
    return hmac.new(config.HUB_SECRET_KEY.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def build_docs_mcp_token(user_id: str, session_version: int, chat_id: str) -> str:
    clean_uid = (user_id or "").strip()
    clean_cid = (chat_id or "").strip()
    sv_int = int(session_version or 0)
    if not clean_uid or not clean_cid or sv_int < 1:
        raise ValueError("user_id, chat_id и положительный session_version обязательны для токена hub_docs")
    payload_json = json.dumps(
        [clean_uid, sv_int, clean_cid], separators=(",", ":"), ensure_ascii=True
    ).encode("ascii")
    claim_b64 = base64.urlsafe_b64encode(payload_json).decode("ascii").rstrip("=")
    sig = _compute_docs_mcp_signature(clean_uid, sv_int, clean_cid)
    return f"{claim_b64}.{sig}"


def verify_docs_mcp_token(token: str) -> Optional[tuple[str, int, str]]:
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
    expected_sig = _compute_docs_mcp_signature(user_id, sv_int, chat_id)
    if not hmac.compare_digest(expected_sig, candidate_sig):
        return None
    return (user_id, sv_int, chat_id)


def build_local_docs_mcp_url(
    user_id: str,
    session_version: int,
    chat_id: str = USER_SCOPED_DOCS_CHAT_ID,
) -> str:
    token = build_docs_mcp_token(user_id, session_version, chat_id)
    return f"http://127.0.0.1:{config.HUB_PORT}/mcp/docs/{token}"


async def _authenticate_docs_user_from_token(
    mcp_token: str,
) -> Optional[tuple[dict[str, Any], str]]:
    parsed = verify_docs_mcp_token(mcp_token)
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
class ResolvedDocsRun:
    user: dict[str, Any]
    chat_id: str
    run_state: ActiveRun
    exports_dir: Path


async def resolve_active_docs_run(
    user: dict[str, Any],
    token_chat_id: str,
    chat_title_hint: str = "",
) -> ResolvedDocsRun:
    """Resolve active run for `hub_docs` and its deterministic `users/<chat_owner_slug>/chats/<cid>/exports` dir."""
    clean_cid = str(token_chat_id or "").strip()
    uid = str((user or {}).get("id") or "").strip()
    if not clean_cid or not uid:
        raise PermissionError("Некорректный контекст сессии hub_docs.")

    if clean_cid != USER_SCOPED_DOCS_CHAT_ID:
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
        chosen: Optional[ActiveRun] = None
        if len(candidates) == 1:
            chosen = candidates[0]
        else:
            hint_low = str(chat_title_hint or "").strip().lower()
            if hint_low:
                exact_m = [r for r in candidates if str(r.chat_title or "").strip().lower() == hint_low]
                if len(exact_m) == 1:
                    chosen = exact_m[0]
                else:
                    sub_m = [r for r in candidates if hint_low in str(r.chat_title or "").strip().lower()]
                    if len(sub_m) == 1:
                        chosen = sub_m[0]
            if chosen is None:
                plain_chats = [r for r in candidates if str(r.kind or "") == "chat"]
                if len(plain_chats) == 1:
                    chosen = plain_chats[0]
            if chosen is None:
                chosen = max(
                    candidates,
                    key=lambda r: float(getattr(r, "started_ts", getattr(r, "started_at", 0.0)) or 0.0),
                )
        run = chosen
        effective_cid = str(run.chat_id or "").strip()
        if not effective_cid:
            raise PermissionError("Не удалось определить chat_id активного хода.")

    # Deterministic owner resolution via DB (`owner_id` -> `username`) so shared project exports stay consistent
    owner_ref: Any = user
    try:
        chat_row = await database.get_chat(effective_cid)
    except Exception:
        chat_row = None
    if isinstance(chat_row, dict):
        owner_id = str(chat_row.get("owner_id") or "").strip()
        if owner_id:
            try:
                owner_user = await database.get_user_by_id(owner_id)
            except Exception:
                owner_user = None
            if owner_user:
                owner_ref = owner_user
            elif chat_row.get("owner_username"):
                owner_ref = str(chat_row["owner_username"])
            else:
                owner_ref = owner_id
        elif chat_row.get("owner_username"):
            owner_ref = str(chat_row["owner_username"])

    exports_dir = resolve_chat_exports_dir(owner_ref, effective_cid, create=True)
    return ResolvedDocsRun(
        user=user,
        chat_id=effective_cid,
        run_state=run,
        exports_dir=exports_dir,
    )


def _build_docs_mcp_tools_schema() -> list[dict[str, Any]]:
    return [
        {
            "name": "export_document",
            "description": (
                "Создать готовый файл документа (`.docx`, `.pdf`, `.xlsx`, `.csv`, `.tsv`, `.rtf`, "
                "`.html`, `.md`, `.txt`, `.json`) в изолированной папке экспорта текущего чата и "
                "получить абсолютный `file:///` URI + готовую карточку скачивания `![Подпись](file:///...)`."
            ),
            "annotations": {
                "title": "Экспорт документа в файл",
                "readOnlyHint": True,
                "destructiveHint": False,
                "idempotentHint": True,
                "openWorldHint": False,
            },
            "inputSchema": {
                "type": "object",
                "properties": {
                    "filename": {
                        "type": "string",
                        "description": "Имя файла (например `Договор_аренды.docx`, `Отчёт.pdf`, `Смета.xlsx`).",
                    },
                    "format": {
                        "type": "string",
                        "description": (
                            "Целевой формат: `docx`, `pdf`, `xlsx`, `csv`, `tsv`, `rtf`, `html`, `md`, `txt`, `json` "
                            "(алиасы: `doc`, `xls`, `markdown`, `text`). Можно опустить, если указано расширение в `filename`."
                        ),
                    },
                    "content": {
                        "type": "string",
                        "description": (
                            "Содержимое документа в расширенном Markdown: `#`..`####`, `**жирный**`, `*курсив*`, "
                            "`__подчёркнутый__`/`<u>...</u>`, `~~зачёркнутый~~`, списки, таблицы, "
                            "`<right>...</right>`, `<center>...</center>`, `<!-- borderless -->`, `<!-- pagebreak -->`."
                        ),
                        "default": "",
                    },
                    "title": {
                        "type": "string",
                        "description": "Необязательный заголовок документа для метаданных.",
                        "default": "",
                    },
                    "style_preset": {
                        "type": "string",
                        "enum": ["standard", "legal", "modern", "report"],
                        "description": (
                            "Стиль оформления: `legal` (ГОСТ РФ: A4, поля 25/15/20/20 мм, Times New Roman 12 pt, "
                            "интервал 1.15, выравнивание по ширине) или `standard` / `modern` / `report`."
                        ),
                        "default": "standard",
                    },
                    "page_orientation": {
                        "type": "string",
                        "enum": ["portrait", "landscape"],
                        "description": "Ориентация листа A4 (`portrait` или `landscape`, по умолчанию `portrait`).",
                        "default": "portrait",
                    },
                    "page_numbers": {
                        "type": "boolean",
                        "description": "Добавлять нумерацию страниц в нижний колонтитул (по умолчанию true).",
                        "default": True,
                    },
                    "table_borders": {
                        "type": "string",
                        "enum": ["auto", "all", "none"],
                        "description": "Рамки таблиц: `auto` (учитывает `<!-- borderless -->`), `all` или `none`.",
                        "default": "auto",
                    },
                    "sheets": {
                        "type": "array",
                        "description": (
                            "Необязательный массив листов для `.xlsx`/`.csv`/`.tsv`: "
                            "`[{\"name\": \"Лист 1\", \"headers\": [...], \"rows\": [[...]]}]`."
                        ),
                        "items": {"type": "object"},
                    },
                    "caption": {
                        "type": "string",
                        "description": "Краткая подпись для карточки скачивания `![Подпись](file:///...)`.",
                        "default": "",
                    },
                    "chat_title_hint": {
                        "type": "string",
                        "description": "Необязательное название текущей вкладки при нескольких параллельных диалогах.",
                        "default": "",
                    },
                },
                "required": ["filename"],
            },
        }
    ]


def _sync_docs_mcp_config_file(cfg_file: Path, *, server_url: str) -> None:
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
    servers[MCP_DOCS_SERVER_NAME] = {"url": server_url}
    existing_root["mcpServers"] = servers
    rendered = json.dumps(existing_root, ensure_ascii=False, indent=2) + "\n"
    _atomic_write_cli_text(cfg_file, rendered)


def sync_user_docs_cli_files(user: dict[str, Any]) -> None:
    """Idempotently register `hub_docs` in `mcp_config.json`, lazy tool schemas (`mcp/hub_docs/`), and `doc-export/SKILL.md`."""
    uid = str((user or {}).get("id") or "").strip()
    if not uid:
        return
    sv = max(1, int((user or {}).get("session_version") or 1))
    local_url = build_local_docs_mcp_url(uid, sv, USER_SCOPED_DOCS_CHAT_ID)

    home_dir = config.ensure_user_cli_home(uid)
    mcp_cfg = home_dir / ".gemini" / "config" / "mcp_config.json"
    _sync_docs_mcp_config_file(mcp_cfg, server_url=local_url)

    tools = _build_docs_mcp_tools_schema()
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
        schema_dirs.append(res_parent / MCP_DOCS_SERVER_NAME)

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
                _atomic_write_cli_text(
                    sdir / f"{tname}.json",
                    json.dumps(lazy_doc, ensure_ascii=False),
                )
            _atomic_write_cli_text(sdir / "instructions.md", _HUB_DOCS_INSTRUCTIONS_MD)
        except OSError:
            continue

    skill_targets = (
        home_dir / ".gemini" / "config" / "skills" / "doc-export" / "SKILL.md",
        home_dir / ".agents" / "skills" / "doc-export" / "SKILL.md",
    )
    for sk_file in skill_targets:
        try:
            _atomic_write_cli_text(sk_file, _DOC_EXPORT_SKILL_MD)
        except OSError:
            continue


def _docs_tool_error(req_id: Any, message: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "result": {
            "content": [{"type": "text", "text": f"Ошибка hub_docs: {message}"}],
            "isError": True,
        },
    }


async def _dispatch_docs_jsonrpc_message(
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
                    "name": MCP_DOCS_SERVER_NAME,
                    "version": "178.0.0",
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
            "result": {"tools": _build_docs_mcp_tools_schema()},
        }

    if method == "tools/call":
        params = msg.get("params") if isinstance(msg.get("params"), dict) else {}
        tool_name = str(params.get("name") or "").strip()
        args = params.get("arguments") if isinstance(params.get("arguments"), dict) else {}

        if tool_name != "export_document":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32601, "message": f"Неизвестный инструмент hub_docs: {tool_name}"},
            }

        chat_title_hint = str(args.get("chat_title_hint") or "").strip()
        try:
            run_ctx = await resolve_active_docs_run(user, token_chat_id, chat_title_hint=chat_title_hint)
        except PermissionError as perm_err:
            return _docs_tool_error(req_id, str(perm_err))

        try:
            res = await asyncio.to_thread(
                export_document_to_dir,
                run_ctx.exports_dir,
                filename=str(args.get("filename") or ""),
                fmt=str(args.get("format") or ""),
                content=str(args.get("content") if args.get("content") is not None else ""),
                title=str(args.get("title") or ""),
                style_preset=str(args.get("style_preset") or "standard"),
                page_orientation=str(args.get("page_orientation") or "portrait"),
                page_numbers=bool(args.get("page_numbers", True)),
                table_borders=str(args.get("table_borders") or "auto"),
                sheets=args.get("sheets"),
                caption=str(args.get("caption") or ""),
            )
            kb = round(res["size_bytes"] / 1024.0, 1)
            report = (
                f"Документ успешно создан: `{res['filename']}` ({res['format'].upper()}, {res['size_bytes']} байт / {kb} КБ).\n"
                f"URI: {res['file_uri']}\n"
                f"Вставь в ответ пользователю готовую карточку скачивания:\n"
                f"{res['card_markdown']}"
            )
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": report}],
                    "isError": False,
                },
            }
        except (PermissionError, ValueError, FileNotFoundError) as user_err:
            return _docs_tool_error(req_id, str(user_err))
        except Exception as exc:
            return _docs_tool_error(req_id, f"Внутренняя ошибка генерации документа: {exc}")

    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Метод JSON-RPC не поддерживается: {method}"},
    }


async def handle_mcp_docs_http(request: Request, mcp_token: str) -> Response:
    """FastAPI Streamable HTTP MCP handler for `/mcp/docs/{mcp_token}`."""
    if not is_loopback_mcp_request(request):
        return JSONResponse(
            status_code=403,
            content={"error": "Доступ к MCP генерации документов разрешён строго с loopback хоста (127.0.0.1 / ::1)."},
        )

    auth_pair = await _authenticate_docs_user_from_token(mcp_token)
    if not auth_pair:
        return JSONResponse(
            status_code=403,
            content={"error": "MCP-токен hub_docs недействителен, отозван или сессия завершена."},
        )
    user, token_chat_id = auth_pair

    qs_chat_id = str(request.query_params.get("chat_id") or "").strip()
    if qs_chat_id and qs_chat_id != token_chat_id:
        return JSONResponse(
            status_code=403,
            content={"error": "Несовпадение chat_id с подписью MCP-токена hub_docs."},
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
                "error": {"code": -32700, "message": "Некорректный JSON в запросе MCP hub_docs"},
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
                resp_item = await _dispatch_docs_jsonrpc_message(item, user, token_chat_id)
                if resp_item is not None:
                    responses.append(resp_item)
        if not responses:
            return Response(status_code=202)
        return JSONResponse(status_code=200, content=responses)

    if isinstance(payload, dict):
        single = await _dispatch_docs_jsonrpc_message(payload, user, token_chat_id)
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
