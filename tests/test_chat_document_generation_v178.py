"""
Isolated automated test suite for ТЗ v=178 (Backend-Only):
In-process document generation & export (`hub_docs` / `export_document`) across all three
ZeroHub engines (`agy`, `claude`, `codex`), `/mcp/docs/{token}`, `/api/media` RBAC, and storage cleanup.

Runs 100% in `tmp_path` — NEVER touches live `data/hub.db` or restarts the server.
"""

from __future__ import annotations

import asyncio
import io
import json
import os
import re
import time
import xml.etree.ElementTree as ET
import zipfile
import zlib
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

import pytest
from fastapi.testclient import TestClient

from app import (
    agy_engine,
    auth,
    brain_reader,
    claude_engine,
    codex_engine,
    config,
    database,
    doc_generator,
    main,
    storage_maintenance,
)


def _isolate_hub_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    data_dir = tmp_path / "data"
    users_dir = tmp_path / "users"
    shared_dir = tmp_path / "shared_projects"
    projects_root = users_dir / "admin" / "projects"
    cli_homes = data_dir / "cli_homes"
    agy_cli = tmp_path / "agy_cli"
    agy_app = tmp_path / "agy_app"
    sandbox_dir = data_dir / "chat_sandbox"
    uploads_dir = data_dir / "uploads"
    db_path = data_dir / "hub.db"

    for d in (
        data_dir,
        users_dir,
        shared_dir,
        projects_root,
        cli_homes,
        agy_cli,
        agy_app,
        sandbox_dir,
        uploads_dir,
    ):
        d.mkdir(parents=True, exist_ok=True)

    for key, val in {
        "BASE_DIR": tmp_path,
        "DATA_DIR": data_dir,
        "DB_PATH": db_path,
        "USERS_DIR": users_dir,
        "USER_WORKSPACES_DIR": users_dir,
        "SHARED_PROJECTS_DIR": shared_dir,
        "PROJECTS_ROOT": projects_root,
        "CLI_HOMES_DIR": cli_homes,
        "AGY_CLI_DATA_DIR": agy_cli,
        "AGY_APP_DATA_DIR": agy_app,
        "CHAT_SANDBOX_DIR": sandbox_dir,
        "UPLOADS_DIR": uploads_dir,
        "CERTS_DIR": data_dir / "certs",
        "SESSIONS_DIR": data_dir / "sessions",
    }.items():
        monkeypatch.setattr(config, key, val)

    monkeypatch.setattr(database, "DB_PATH", db_path)
    monkeypatch.setattr(database, "USER_WORKSPACES_DIR", users_dir)
    monkeypatch.setattr(database, "SHARED_PROJECTS_DIR", shared_dir)
    monkeypatch.setattr(brain_reader, "USER_WORKSPACES_DIR", users_dir)
    monkeypatch.setattr(brain_reader, "SHARED_PROJECTS_DIR", shared_dir)
    monkeypatch.setattr(agy_engine, "AGY_CLI_DATA_DIR", agy_cli)
    monkeypatch.setattr(agy_engine, "CHAT_SANDBOX_DIR", sandbox_dir)
    monkeypatch.setattr(agy_engine, "UPLOADS_DIR", uploads_dir)
    monkeypatch.setattr(config, "get_effective_users_dir", lambda: users_dir.resolve())
    monkeypatch.setattr(config, "get_effective_legacy_uploads_dir", lambda: uploads_dir.resolve())

    return {
        "data_dir": data_dir,
        "users_dir": users_dir,
        "shared_dir": shared_dir,
        "cli_homes": cli_homes,
        "agy_cli": agy_cli,
        "db_path": db_path,
    }


LEGAL_SAMPLE_MD = """<right>
Директору ТОО «Алматы Инвест»
Сәтбаеву Қ.Ә.
От Иванова Ивана Ивановича
г. Иркутск, ул. Ленина, д. 10
</right>

<center># ЗАЯВЛЕНИЕ № 12</center>
<center>**о согласовании договора аренды**</center>

<!-- borderless -->
| г. Иркутск | «25» ноября 2026 г. |
| :--- | ---: |

Прошу рассмотреть проект договора между сторонами в городе **Алматы (Қазақстан)** и *Иркутске*, включая __подчёркнутые__ и <u>обязательные</u> условия, ~~устаревшие~~ пункты, код `REF-2026` и [сайт](https://example.org).

## 1. Основные положения

1. Арендодатель передает помещение в исправном состоянии.
2. Арендатор вносит оплату до 5-го числа каждого месяца.

- Проверка счетчиков;
- Подписание акта приема-передачи.

> Примечание: акт составляется в двух экземплярах, имеющих одинаковую юридическую силу.

```text
Итого к оплате: 125 000 тенге / руб.
```

| № | Позиция | Сумма |
| :---: | :--- | ---: |
| 1 | Аренда офиса (Қазақстан) | 100000 |
| 2 | Коммунальные услуги | 25000 |

<!-- pagebreak -->

## 2. Подписи сторон

<!-- borderless -->
| **Арендодатель:** | **Арендатор:** |
| :--- | :--- |
| ТОО «Алматы Инвест» | Иванов И.И. |
| ______________ / Сәтбаев Қ.Ә. | ______________ / Иванов И.И. |
"""


# ---------------------------------------------------------------------------
# 1. Formats & Typography Tests
# ---------------------------------------------------------------------------


def test_docx_legal_structure_kazakh_russian_tables_and_footer():
    docx_bytes = doc_generator.render_docx_bytes(
        LEGAL_SAMPLE_MD,
        title="Заявление №12",
        style_preset="legal",
        page_orientation="portrait",
        page_numbers=True,
    )
    assert docx_bytes[:2] == b"PK"

    with zipfile.ZipFile(io.BytesIO(docx_bytes), "r") as zf:
        names = set(zf.namelist())
        expected = {
            "[Content_Types].xml",
            "_rels/.rels",
            "docProps/core.xml",
            "docProps/app.xml",
            "word/document.xml",
            "word/styles.xml",
            "word/numbering.xml",
            "word/settings.xml",
            "word/_rels/document.xml.rels",
            "word/footer1.xml",
        }
        assert expected.issubset(names)

        # Every XML part must parse cleanly
        for member in names:
            if member.endswith(".xml") or member.endswith(".rels"):
                ET.fromstring(zf.read(member))

        doc_xml = zf.read("word/document.xml").decode("utf-8")
        styles_xml = zf.read("word/styles.xml").decode("utf-8")
        footer_xml = zf.read("word/footer1.xml").decode("utf-8")

        # Legal preset: A4 portrait, GOST margins (25/15/20/20 mm -> 1417/850/1134/1134 twips), Times New Roman 12pt
        assert 'w:w="11906" w:h="16838"' in doc_xml
        assert 'w:left="1417"' in doc_xml
        assert 'w:right="850"' in doc_xml
        assert 'w:top="1134"' in doc_xml
        assert 'w:bottom="1134"' in doc_xml
        assert "Times New Roman" in styles_xml
        assert 'w:sz w:val="24"' in styles_xml
        assert 'w:jc w:val="both"' in doc_xml
        assert "<w:keepNext/>" in doc_xml

        # Russian & Kazakh characters preserved cleanly
        assert "Қазақстан" in doc_xml
        assert "Сәтбаеву Қ.Ә." in doc_xml
        assert "ЗАЯВЛЕНИЕ № 12" in doc_xml

        # Inline styles: bold, italic, underline, strike
        assert "<w:b/>" in doc_xml
        assert "<w:i/>" in doc_xml
        assert '<w:u w:val="single"/>' in doc_xml
        assert "<w:strike/>" in doc_xml

        # Right-header 45% indent & center & page break
        assert 'w:ind w:left="4338"' in doc_xml
        assert 'w:jc w:val="center"' in doc_xml
        assert '<w:br w:type="page"/>' in doc_xml

        # Both framed table (with tblHeader + cantSplit) and borderless table (val="none")
        assert "<w:tblHeader/>" in doc_xml
        assert "<w:cantSplit/>" in doc_xml
        assert '<w:top w:val="none"' in doc_xml
        assert '<w:top w:val="single"' in doc_xml

        # Footer PAGE field
        assert "PAGE" in footer_xml

    # Landscape orientation check
    land_bytes = doc_generator.render_docx_bytes(
        "# Альбомная таблица\n\n| A | B |\n|---|---|\n| 1 | 2 |",
        style_preset="standard",
        page_orientation="landscape",
        page_numbers=False,
    )
    with zipfile.ZipFile(io.BytesIO(land_bytes), "r") as zf:
        assert "word/footer1.xml" not in zf.namelist()
        dxml = zf.read("word/document.xml").decode("utf-8")
        assert 'w:w="16838" w:h="11906" w:orient="landscape"' in dxml


def test_pdf_unicode_truetype_multipage_and_type1_fallback(monkeypatch: pytest.MonkeyPatch):
    # Generate a multi-page PDF with long table to test table header repeat + page break + Unicode
    big_rows = "\n".join(f"| {i} | Позиция №{i} (Қазақстан / Иркутск) | {i * 1500} |" for i in range(1, 55))
    long_md = LEGAL_SAMPLE_MD + "\n\n## 3. Ведомость\n\n| № | Наименование | Сумма |\n| :---: | :--- | ---: |\n" + big_rows

    pdf_bytes = doc_generator.render_pdf_bytes(
        long_md,
        title="Договор и ведомость",
        style_preset="legal",
        page_orientation="portrait",
        page_numbers=True,
    )
    assert pdf_bytes.startswith(b"%PDF-1.4\n")
    assert b"xref\n" in pdf_bytes
    assert b"%%EOF" in pdf_bytes
    # Multiple pages generated
    m_count = re.search(rb"/Type /Pages /Kids \[([^\]]+)\] /Count (\d+)", pdf_bytes)
    assert m_count is not None
    assert int(m_count.group(2)) >= 3

    # Verify Unicode TrueType embedding when system fonts exist (Windows / Linux with TTF)
    has_sys_fonts = doc_generator._discover_pdf_fonts("legal").get("R") is not None
    if has_sys_fonts:
        assert b"/Subtype /Type0" in pdf_bytes
        assert b"/Subtype /CIDFontType2" in pdf_bytes
        assert b"/Encoding /Identity-H" in pdf_bytes
        assert b"/ToUnicode " in pdf_bytes
        # Verify at least one decompressed ToUnicode stream contains Cyrillic/Kazakh UTF-16BE mappings
        # 'Қ' is U+049A, 'А' is U+0410
        found_tounicode_cyr = False
        for stream_m in re.finditer(rb"stream\n(.*?)\nendstream", pdf_bytes, re.DOTALL):
            try:
                decompressed = zlib.decompress(stream_m.group(1))
            except Exception:
                continue
            if b"begincmap" in decompressed and (b"<0410>" in decompressed or b"<049A>" in decompressed):
                found_tounicode_cyr = True
                break
        assert found_tounicode_cyr, "ToUnicode CMap must map Cyrillic/Kazakh codepoints for copy/search"

    # Verify clean Type1 fallback when NO system TTF fonts are available
    monkeypatch.setattr(doc_generator, "_candidate_font_search_dirs", lambda: [])
    fallback_pdf = doc_generator.render_pdf_bytes(
        LEGAL_SAMPLE_MD,
        title="Fallback Test",
        style_preset="standard",
        page_orientation="landscape",
        page_numbers=True,
    )
    assert fallback_pdf.startswith(b"%PDF-1.4\n")
    assert b"/Subtype /Type1" in fallback_pdf
    assert b"/MediaBox [0 0 841.89 595.28]" in fallback_pdf
    assert b"%%EOF" in fallback_pdf


def test_xlsx_sheets_numbers_formulas_shared_strings_and_limits():
    xlsx_bytes = doc_generator.render_xlsx_bytes(
        sheets=[
            {
                "name": "Смета: [2026]/Итого*?",
                "headers": ["Статья расходов", "Кол-во", "Цена", "Итого"],
                "rows": [
                    ["Аренда (Қазақстан)", 2, 50000.5, "=B2*C2"],
                    ["Интернет", 1, 4500, "=B3*C3"],
                    ["Всего", "", "", "=SUM(D2:D3)"],
                ],
            },
            {
                "name": "Смета: [2026]/Итого*?",  # Duplicate name after sanitization -> must deduplicate
                "headers": ["Код", "Значение"],
                "rows": [["00123", "Сохранить ведущие нули"]],
            },
        ],
        title="Финансовая смета",
    )
    assert xlsx_bytes[:2] == b"PK"

    with zipfile.ZipFile(io.BytesIO(xlsx_bytes), "r") as zf:
        names = set(zf.namelist())
        assert {
            "[Content_Types].xml",
            "xl/workbook.xml",
            "xl/styles.xml",
            "xl/sharedStrings.xml",
            "xl/worksheets/sheet1.xml",
            "xl/worksheets/sheet2.xml",
        }.issubset(names)
        for member in names:
            if member.endswith(".xml") or member.endswith(".rels"):
                ET.fromstring(zf.read(member))

        wb_xml = zf.read("xl/workbook.xml").decode("utf-8")
        sst_xml = zf.read("xl/sharedStrings.xml").decode("utf-8")
        s1_xml = zf.read("xl/worksheets/sheet1.xml").decode("utf-8")
        s2_xml = zf.read("xl/worksheets/sheet2.xml").decode("utf-8")

        assert "(2)" in wb_xml  # Deduplicated sanitized sheet name
        assert "Аренда (Қазақстан)" in sst_xml
        assert "00123" in sst_xml  # Leading-zero code kept as string, not corrupted to int 123
        assert 'ySplit="1"' in s1_xml  # Frozen header row
        assert 't="n"' in s1_xml  # Numbers written as numeric cells
        assert "<f>B2*C2</f>" in s1_xml
        assert "<f>SUM(D2:D3)</f>" in s1_xml
        assert 't="s"' in s2_xml

    # Markdown table auto-extraction when sheets=None
    md_xlsx = doc_generator.render_xlsx_bytes(
        content="## Продажи\n\n| Товар | Сумма |\n| --- | ---: |\n| Книга | 1200 |\n| Ручка | 150 |"
    )
    with zipfile.ZipFile(io.BytesIO(md_xlsx), "r") as zf:
        assert "Продажи" in zf.read("xl/workbook.xml").decode("utf-8")
        assert 't="n"' in zf.read("xl/worksheets/sheet1.xml").decode("utf-8")

    # MAX_XLSX_CELLS limit enforced
    with pytest.raises(ValueError, match="лимит"):
        doc_generator.render_xlsx_bytes(
            sheets=[{"name": "Huge", "rows": [[1] * 500 for _ in range(405)]}]
        )


def test_csv_tsv_rtf_html_md_txt_json_and_aliases():
    csv_bytes = doc_generator.render_document_bytes(
        "csv",
        content="| Имя | Город |\n|---|---|\n| Алия | Алматы |\n| Иван | Иркутск |",
    )
    assert csv_bytes.startswith(b"\xef\xbb\xbf")  # UTF-8 BOM for MS Excel
    assert "Алия,Алматы" in csv_bytes.decode("utf-8-sig")

    tsv_bytes = doc_generator.render_document_bytes(
        "tsv",
        sheets=[{"name": "S1", "headers": ["A", "B"], "rows": [["Привет", 42]]}],
    )
    assert "Привет\t42" in tsv_bytes.decode("utf-8")

    rtf_bytes = doc_generator.render_document_bytes("rtf", content=LEGAL_SAMPLE_MD, style_preset="legal")
    rtf_str = rtf_bytes.decode("ascii")
    assert rtf_str.startswith("{\\rtf1\\ansi")
    assert "\\uc1\\u" in rtf_str
    assert "\\trowd" in rtf_str and "\\row" in rtf_str
    assert "\\li4338" in rtf_str  # 45% left indent for <right> header

    html_bytes = doc_generator.render_document_bytes(
        "html",
        content=LEGAL_SAMPLE_MD + "\n\n<script>alert(1)</script>",
        title="Документ",
        style_preset="legal",
    )
    html_str = html_bytes.decode("utf-8")
    assert "<!DOCTYPE html>" in html_str
    assert "@page" in html_str and "@media print" in html_str
    assert 'class="right-header' in html_str
    assert 'class="borderless"' in html_str
    assert "______________ / Сәтбаев Қ.Ә." in html_str
    assert "<u>подчёркнутые</u>" in html_str
    assert "<script>alert(1)</script>" not in html_str
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_str

    md_bytes = doc_generator.render_document_bytes("markdown", content="Текст", title="Заголовок")
    assert md_bytes.decode("utf-8").startswith("# Заголовок\n\nТекст")

    txt_bytes = doc_generator.render_document_bytes("text", content="Простой текст")
    assert txt_bytes.decode("utf-8") == "Простой текст"

    json_bytes = doc_generator.render_document_bytes("json", content='{"ok":true,"city":"Алматы"}')
    assert json.loads(json_bytes.decode("utf-8")) == {"ok": True, "city": "Алматы"}

    # Alias `.doc -> .docx` and `.xls -> .xlsx`
    assert doc_generator.normalize_doc_format("doc") == "docx"
    assert doc_generator.normalize_doc_format("xls") == "xlsx"
    doc_alias_bytes = doc_generator.render_document_bytes("doc", content="# Привет")
    assert doc_alias_bytes[:2] == b"PK"


# ---------------------------------------------------------------------------
# 2. Sanitization & Security Limits Tests
# ---------------------------------------------------------------------------


def test_filename_sanitization_and_content_limits(tmp_path: Path):
    # Path traversal & dotfiles blocked
    for bad_name in ("../../.env", "..\\..\\.env.production", ".env", ".secret_key", ".hidden.docx", ".."):
        safe = doc_generator.sanitize_export_filename(bad_name, "txt")
        assert safe == "Document.txt"
        assert not safe.startswith(".")
        assert ".." not in safe and "/" not in safe and "\\" not in safe

    # Drive prefix & Windows path stripped strictly to safe basename inside exports/
    win_abs = doc_generator.sanitize_export_filename(r"C:\Windows\win.ini", "docx")
    assert win_abs == "win.ini.docx"
    assert ":" not in win_abs and "\\" not in win_abs and "/" not in win_abs

    # Reserved Windows device names guarded
    for reserved in ("CON.docx", "con", "PRN.pdf", "AUX.txt", "NUL.docx", "COM1.xlsx", "LPT9.rtf"):
        safe = doc_generator.sanitize_export_filename(reserved, "docx")
        assert safe.startswith("Document_") and safe.endswith(".docx")

    # Readable Russian + Kazakh + № + () preserved, alias `.doc` normalized to `.docx`, max len <= 120
    kz_name = doc_generator.sanitize_export_filename("Қазақстан — Договор №12 (2026).doc", "docx")
    assert kz_name == "Қазақстан — Договор №12 (2026).docx"

    long_name = doc_generator.sanitize_export_filename("Очень_длинное_имя_" * 15, "pdf")
    assert len(long_name) <= 120 and long_name.endswith(".pdf")

    # Content length guard
    with pytest.raises(ValueError, match="превышает лимит"):
        doc_generator.render_document_bytes("txt", content="A" * (doc_generator.MAX_DOC_CONTENT_CHARS + 1))

    # Empty content guard
    with pytest.raises(ValueError):
        doc_generator.export_document_to_dir(tmp_path, filename="empty.docx", content="   ")


# ---------------------------------------------------------------------------
# 3. MCP JSON-RPC `/mcp/docs/{token}` & CLI Sync Tests
# ---------------------------------------------------------------------------


def test_mcp_docs_jsonrpc_and_cli_sync(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _isolate_hub_env(tmp_path, monkeypatch)
    asyncio.run(database.close_db_pool())
    asyncio.run(database.init_db())

    async def _seed():
        alice = await database.create_user(
            username="alice",
            password="pw_alice_123",
            display_name="Alice",
            max_access_mode="write_files",
        )
        bob = await database.create_user(
            username="bob",
            password="pw_bob_123",
            display_name="Bob",
            max_access_mode="write_files",
        )
        chat = await database.create_chat(
            title="Юридический чат",
            kind="chat",
            owner_id=alice["id"],
        )
        return alice, bob, chat

    alice, bob, chat = asyncio.run(_seed())
    cid = chat["id"]

    # Register active run for Alice in `ACTIVE_RUNS`
    orig_runs = dict(agy_engine.ACTIVE_RUNS)
    agy_engine.ACTIVE_RUNS.clear()
    try:
        agy_engine.ACTIVE_RUNS[cid] = agy_engine.ActiveRun(
            chat_id=cid,
            user_id=alice["id"],
            kind="chat",
            chat_title="Юридический чат",
            engine="agy",
        )

        # CLI sync test
        doc_generator.sync_user_docs_cli_files(alice)
        home_dir = config.ensure_user_cli_home(alice["id"])
        mcp_cfg_path = home_dir / ".gemini" / "config" / "mcp_config.json"
        # Add a sibling server and re-sync -> must preserve sibling server
        cfg_data = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
        assert "hub_docs" in cfg_data["mcpServers"]
        cfg_data["mcpServers"]["hub_openrouter"] = {"url": "http://127.0.0.1:8765/mcp/openrouter/test"}
        mcp_cfg_path.write_text(json.dumps(cfg_data), encoding="utf-8")
        doc_generator.sync_user_docs_cli_files(alice)
        cfg_after = json.loads(mcp_cfg_path.read_text(encoding="utf-8"))
        assert "hub_openrouter" in cfg_after["mcpServers"]
        assert "hub_docs" in cfg_after["mcpServers"]
        assert (env["agy_cli"] / "mcp" / "hub_docs" / "export_document.json").is_file()
        assert (env["agy_cli"] / "mcp" / "hub_docs" / "instructions.md").is_file()
        assert (home_dir / ".gemini" / "config" / "skills" / "doc-export" / "SKILL.md").is_file()
        assert (home_dir / ".agents" / "skills" / "doc-export" / "SKILL.md").is_file()

        user_tok = doc_generator.build_docs_mcp_token(
            alice["id"], int(alice["session_version"]), doc_generator.USER_SCOPED_DOCS_CHAT_ID
        )
        chat_tok = doc_generator.build_docs_mcp_token(
            alice["id"], int(alice["session_version"]), cid
        )
        bob_tok = doc_generator.build_docs_mcp_token(
            bob["id"], int(bob["session_version"]), cid
        )

        client = TestClient(main.app, client=("127.0.0.1", 51234))

        # 1. initialize
        r_init = client.post(
            f"/mcp/docs/{user_tok}",
            json={"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-03-26"}},
        )
        assert r_init.status_code == 200
        assert r_init.json()["result"]["serverInfo"]["name"] == "hub_docs"

        # 2. notifications/initialized -> 202
        r_notif = client.post(
            f"/mcp/docs/{user_tok}",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        assert r_notif.status_code == 202

        # 3. tools/list -> readOnlyHint is True
        r_list = client.post(
            f"/mcp/docs/{user_tok}",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert r_list.status_code == 200
        tools = r_list.json()["result"]["tools"]
        assert len(tools) == 1
        assert tools[0]["name"] == "export_document"
        assert tools[0]["annotations"]["readOnlyHint"] is True
        assert tools[0]["annotations"]["destructiveHint"] is False
        assert tools[0]["annotations"]["idempotentHint"] is True
        assert tools[0]["annotations"]["openWorldHint"] is False

        # 4. tools/call (`export_document`) via user-scoped `_user` token
        r_call = client.post(
            f"/mcp/docs/{user_tok}",
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "export_document",
                    "arguments": {
                        "filename": "Договор аренды (2026).docx",
                        "format": "docx",
                        "style_preset": "legal",
                        "content": LEGAL_SAMPLE_MD,
                        "caption": "Договор аренды (2026)",
                    },
                },
            },
        )
        assert r_call.status_code == 200
        call_res = r_call.json()["result"]
        assert call_res["isError"] is False
        text_out = call_res["content"][0]["text"]
        assert "![Договор аренды (2026)](file:///" in text_out
        assert "/exports/" in text_out

        expected_file = env["users_dir"] / "alice" / "chats" / cid / "exports" / "Договор аренды (2026).docx"
        assert expected_file.is_file()
        assert expected_file.read_bytes()[:2] == b"PK"

        # 5. Chat-scoped token works too (Claude / Codex)
        r_pdf = client.post(
            f"/mcp/docs/{chat_tok}",
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "export_document",
                    "arguments": {
                        "filename": "Договор.pdf",
                        "style_preset": "legal",
                        "content": LEGAL_SAMPLE_MD,
                    },
                },
            },
        )
        assert r_pdf.status_code == 200
        assert r_pdf.json()["result"]["isError"] is False
        assert (env["users_dir"] / "alice" / "chats" / cid / "exports" / "Договор.pdf").read_bytes().startswith(b"%PDF-1.4")

        # 6. Foreign user token cannot write into Alice's active chat
        r_foreign = client.post(
            f"/mcp/docs/{bob_tok}",
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "export_document",
                    "arguments": {"filename": "hack.txt", "content": "nope"},
                },
            },
        )
        assert r_foreign.status_code == 200
        assert r_foreign.json()["result"]["isError"] is True

        # 7. Invalid / tampered token -> 403
        r_bad_tok = client.post(
            "/mcp/docs/tampered.0000000000000000000000000000000000000000000000000000000000000000",
            json={"jsonrpc": "2.0", "id": 6, "method": "ping"},
        )
        assert r_bad_tok.status_code == 403

        # 8. External non-loopback client IP -> 403
        ext_client = TestClient(main.app, client=("203.0.113.55", 51234))
        r_ext = ext_client.post(
            f"/mcp/docs/{user_tok}",
            json={"jsonrpc": "2.0", "id": 7, "method": "ping"},
        )
        assert r_ext.status_code == 403

        # 9. Parallel active runs disambiguation (`chat_title_hint` + unique plain chat + latest `started_ts`)
        agy_engine.ACTIVE_RUNS["proj_tab_99"] = agy_engine.ActiveRun(
            chat_id="proj_tab_99",
            user_id=alice["id"],
            kind="project",
            chat_title="Разработка ядра",
            engine="agy",
            started_ts=999999.0,
        )
        # Unique plain chat wins when no hint is provided
        resolved_plain = asyncio.run(
            doc_generator.resolve_active_docs_run(alice, doc_generator.USER_SCOPED_DOCS_CHAT_ID)
        )
        assert resolved_plain.chat_id == cid
        # Explicit chat_title_hint targets the project tab cleanly
        resolved_hint = asyncio.run(
            doc_generator.resolve_active_docs_run(
                alice, doc_generator.USER_SCOPED_DOCS_CHAT_ID, chat_title_hint="Разработка ядра"
            )
        )
        assert resolved_hint.chat_id == "proj_tab_99"
    finally:
        agy_engine.ACTIVE_RUNS.clear()
        agy_engine.ACTIVE_RUNS.update(orig_runs)
        asyncio.run(database.close_db_pool())


# ---------------------------------------------------------------------------
# 4. Three-Engine Permission Matrices (`agy`, `claude`, `codex`)
# ---------------------------------------------------------------------------


def test_engine_permission_matrices_for_hub_docs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    _isolate_hub_env(tmp_path, monkeypatch)
    asyncio.run(database.close_db_pool())
    asyncio.run(database.init_db())

    # --- A. Antigravity CLI (`agy_engine`) ---
    # Default `allow_hub_docs=False` keeps legacy behavior (denies hub_docs)
    flags_default = agy_engine._build_permission_args("chat", "read_only", is_admin=True)
    settings_default = json.loads(flags_default[flags_default.index("--settings") + 1])
    assert "export_document" in settings_default["permissions"]["deny"]
    assert "mcp(hub_docs/*)" in settings_default["permissions"]["deny"]

    # With `allow_hub_docs=True` in plain chat: hub_docs allowed, write/shell strictly denied!
    flags_chat_docs = agy_engine._build_permission_args(
        "chat",
        "read_only",
        is_admin=True,
        allow_hub_openrouter=False,
        allow_hub_docs=True,
    )
    s_chat = json.loads(flags_chat_docs[flags_chat_docs.index("--settings") + 1])
    assert s_chat["allowNonWorkspaceAccess"] is False
    allow_set = set(s_chat["permissions"]["allow"])
    deny_set = set(s_chat["permissions"]["deny"])
    assert "mcp(hub_docs/export_document)" in allow_set
    assert "call_mcp_tool(*hub_docs*)" in allow_set
    assert "write_file(*)" in deny_set
    assert "edit_file(*)" in deny_set
    assert "run_command" in deny_set
    assert "run_command(*)" in deny_set
    assert "command(*)" in deny_set
    assert "invoke_subagent(*)" in deny_set

    # Prompt augmentation in plain chat: first turn mentions hub_docs, next turn untouched, live_voice untouched
    p_first = agy_engine._augment_prompt_for_mode(
        kind="chat", prompt="Сделай договор", attachments=[], is_first_turn=True, live_voice=False
    )
    assert "hub_docs" in p_first and "export_document" in p_first
    p_next = agy_engine._augment_prompt_for_mode(
        kind="chat", prompt="Спасибо", attachments=[], is_first_turn=False, live_voice=False
    )
    assert p_next == "Спасибо"
    p_voice = agy_engine._augment_prompt_for_mode(
        kind="chat", prompt="Привет", attachments=[], is_first_turn=True, live_voice=True
    )
    assert "hub_docs" not in p_voice

    # Verify `stream_agy_turn` in `kind="chat"` with `allow_hub_openrouter=False` adds `--add-dir` for mcp/ and skills/
    user_cli_home = config.ensure_user_cli_home("u_chat_docs")
    (user_cli_home / ".gemini" / "antigravity-cli" / "mcp" / "hub_docs").mkdir(parents=True, exist_ok=True)
    (user_cli_home / ".gemini" / "config" / "skills" / "doc-export").mkdir(parents=True, exist_ok=True)
    fake_agy_bin = tmp_path / "agy.exe"
    fake_agy_bin.write_text("stub", encoding="utf-8")

    captured_cmds: list[list[str]] = []

    class _FakeStdout:
        def __init__(self, lines: list[bytes]):
            self._lines = list(lines)

        async def readline(self) -> bytes:
            return self._lines.pop(0) if self._lines else b""

        async def read(self, _n: int = -1) -> bytes:
            data = b"".join(self._lines)
            self._lines.clear()
            return data

    class _FakeProc:
        def __init__(self) -> None:
            self.returncode = 0
            self.pid = 42424
            self.stdout = _FakeStdout(
                [
                    json.dumps({"event": "result", "result": {"status": "DONE", "usage": {}}}).encode("utf-8") + b"\n"
                ]
            )
            self.stderr = _FakeStdout([])

        async def wait(self) -> int:
            return 0

    async def _fake_exec(*cmd: Any, **kwargs: Any) -> _FakeProc:
        captured_cmds.append([str(c) for c in cmd])
        return _FakeProc()

    async def _run_fake_chat_turn() -> None:
        with (
            patch.object(agy_engine, "resolve_agy_bin", return_value=str(fake_agy_bin)),
            patch.object(agy_engine, "create_agy_subprocess_exec", side_effect=_fake_exec),
            patch.object(agy_engine.proxy_router, "ensure_proxy_for_context", AsyncMock(return_value=None)),
        ):
            async for _evt in agy_engine.stream_agy_turn(
                chat_id="c_chat_docs_1",
                kind="chat",
                project_name="",
                model="claude-sonnet-4-6",
                access_mode="read_only",
                prompt="Сделай акт в docx",
                attachments=[],
                agy_conversation_id="",
                history_messages=[],
                user={"id": "u_chat_docs", "username": "alice", "role": "developer"},
                allow_hub_openrouter=False,
                live_voice=False,
            ):
                pass

    asyncio.run(_run_fake_chat_turn())
    assert len(captured_cmds) == 1
    cmd0 = captured_cmds[0]
    add_dirs = [cmd0[i + 1].replace("\\", "/").lower() for i in range(len(cmd0) - 1) if cmd0[i] == "--add-dir"]
    assert any(d.endswith("/mcp") for d in add_dirs), f"Expected mcp/ in --add-dir, got: {add_dirs}"
    assert any(d.endswith("/skills") for d in add_dirs), f"Expected skills/ in --add-dir, got: {add_dirs}"
    turn_settings = json.loads(cmd0[cmd0.index("--settings") + 1])
    assert "mcp(hub_docs/export_document)" in turn_settings["permissions"]["allow"]
    assert "write_file(*)" in turn_settings["permissions"]["deny"]
    assert "run_command" in turn_settings["permissions"]["deny"]

    # --- B. Claude Code CLI (`claude_engine`) ---
    cl_legacy = claude_engine.resolve_claude_security_matrix(
        kind="chat", access_mode="full_access", is_admin=True
    )
    assert "allow_hub_docs" not in cl_legacy
    assert "mcp__hub_docs__*" not in cl_legacy["allowed_tools"]

    cl_docs = claude_engine.resolve_claude_security_matrix(
        kind="chat", access_mode="full_access", is_admin=True, allow_hub_docs=True
    )
    assert cl_docs["permission_mode"] == "plan"
    assert cl_docs["allow_hub_docs"] is True
    assert "mcp__hub_docs__*" in cl_docs["allowed_tools"]
    assert "Bash" in cl_docs["disallowed_tools"]
    assert "Write" in cl_docs["disallowed_tools"]
    assert "Edit" in cl_docs["disallowed_tools"]

    mcp_json_path = claude_engine.write_claude_mcp_config(
        tmp_path / "claude_acc",
        docs_url="http://127.0.0.1:8765/mcp/docs/tok_c",
    )
    mcp_conf = json.loads(mcp_json_path.read_text(encoding="utf-8"))
    assert mcp_conf["mcpServers"]["hub_docs"] == {"type": "http", "url": "http://127.0.0.1:8765/mcp/docs/tok_c"}

    # --- C. OpenAI Codex CLI (`codex_engine`) ---
    cx_docs = codex_engine.resolve_codex_security_matrix(
        kind="chat", access_mode="full_access", is_admin=True, allow_hub_docs=True
    )
    assert cx_docs["sandbox_mode"] == "read-only"
    assert cx_docs["shell_tool"] is False
    assert cx_docs["allow_hub_docs"] is True

    ap = codex_engine.resolve_codex_approval_policy(
        sandbox_mode="read-only",
        docs_mcp_url="http://127.0.0.1:8765/mcp/docs/tok_x",
    )
    assert ap == "on-request"

    toml_txt = codex_engine.render_codex_config_toml(
        sandbox_mode="read-only",
        shell_tool=False,
        docs_mcp_url="http://127.0.0.1:8765/mcp/docs/tok_x",
    )
    assert toml_txt.startswith('cli_auth_credentials_store = "file"')
    assert 'approval_policy = "on-request"' in toml_txt
    assert "shell_tool = false" in toml_txt
    assert "[mcp_servers.hub_docs]" in toml_txt
    assert 'default_tools_approval_mode = "approve"' in toml_txt
    assert "tool_timeout_sec = 60" in toml_txt
    assert "[mcp_servers.hub_docs.tools.export_document]" in toml_txt

    # Zero-Trust JSON-RPC approver accepts hub_docs and declines shell/fileChange in plain chat
    req_approve_docs = codex_engine.evaluate_codex_server_request(
        {"id": 11, "method": "item/tool/requestApproval", "params": {"serverName": "hub_docs"}},
        trusted_mcp_servers={"hub_docs"},
        shell_tool=False,
        effective_access_mode="read_only",
        kind="chat",
        workspace_dir=tmp_path,
    )
    assert req_approve_docs["result"]["decision"] == "accept"

    req_deny_shell = codex_engine.evaluate_codex_server_request(
        {"id": 12, "method": "item/commandExecution/requestApproval", "params": {}},
        trusted_mcp_servers={"hub_docs"},
        shell_tool=False,
        effective_access_mode="read_only",
        kind="chat",
        workspace_dir=tmp_path,
    )
    assert req_deny_shell["result"]["decision"] == "decline"
    asyncio.run(database.close_db_pool())


# ---------------------------------------------------------------------------
# 5. `/api/media` Delivery RBAC & Storage Maintenance Cleanup Tests
# ---------------------------------------------------------------------------


def test_media_delivery_rbac_and_storage_cleanup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    env = _isolate_hub_env(tmp_path, monkeypatch)
    asyncio.run(database.close_db_pool())
    asyncio.run(database.init_db())

    async def _setup_users_and_chats():
        alice = await database.create_user(
            username="alice", password="pw_alice_123", display_name="Alice", max_access_mode="write_files"
        )
        bob = await database.create_user(
            username="bob", password="pw_bob_123", display_name="Bob", max_access_mode="write_files"
        )
        charlie = await database.create_user(
            username="charlie", password="pw_charlie_123", display_name="Charlie", max_access_mode="write_files"
        )
        sp_dir = env["shared_dir"] / "F-Test"
        sp_dir.mkdir(parents=True, exist_ok=True)
        sp = await database.create_shared_project(
            name="F-Test",
            description="Shared project for v178 doc export RBAC",
            member_ids=[alice["id"], bob["id"]],
            execution_mode="docker",
        )
        personal_chat = await database.create_chat(
            title="Личный чат Алисы", kind="chat", owner_id=alice["id"]
        )
        shared_chat = await database.create_chat(
            title="Общий чат F-Test", kind="project", project_name=sp["name"], owner_id=alice["id"]
        )
        return alice, bob, charlie, personal_chat, shared_chat

    alice, bob, charlie, personal_chat, shared_chat = asyncio.run(_setup_users_and_chats())

    # Export DOCX, PDF, XLSX, RTF into personal chat and DOCX into shared project chat
    p_exp_dir = doc_generator.resolve_chat_exports_dir(alice, personal_chat["id"], create=True)
    p_docx = Path(
        doc_generator.export_document_to_dir(
            p_exp_dir, filename="Договор.docx", style_preset="legal", content=LEGAL_SAMPLE_MD
        )["path"]
    )
    p_pdf = Path(
        doc_generator.export_document_to_dir(
            p_exp_dir, filename="Договор.pdf", style_preset="legal", content=LEGAL_SAMPLE_MD
        )["path"]
    )
    p_xlsx = Path(
        doc_generator.export_document_to_dir(
            p_exp_dir, filename="Смета.xlsx", sheets=[{"name": "S1", "headers": ["A"], "rows": [[1]]}]
        )["path"]
    )
    p_rtf = Path(
        doc_generator.export_document_to_dir(
            p_exp_dir, filename="Письмо.rtf", content="# Привет\n\nТекст"
        )["path"]
    )

    s_exp_dir = doc_generator.resolve_chat_exports_dir(alice, shared_chat["id"], create=True)
    s_docx = Path(
        doc_generator.export_document_to_dir(
            s_exp_dir, filename="ТЗ_общее.docx", content="# Общий документ"
        )["path"]
    )

    tok_alice = auth.create_user_session_token(alice["id"], int(alice["session_version"]))
    tok_bob = auth.create_user_session_token(bob["id"], int(bob["session_version"]))
    tok_charlie = auth.create_user_session_token(charlie["id"], int(charlie["session_version"]))

    client = TestClient(main.app)

    def _get(file_path: Path, token: str, download: int = 0):
        return client.get(
            "/api/media",
            params={"path": str(file_path), "download": download, "token": token},
        )

    # 1. Owner downloads DOCX, PDF (inline & attachment), XLSX, RTF -> 200 OK + accurate headers
    r_docx = _get(p_docx, tok_alice)
    assert r_docx.status_code == 200
    assert r_docx.headers["content-type"] == "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
    assert r_docx.headers["content-disposition"].startswith("attachment;")

    r_pdf_inline = _get(p_pdf, tok_alice, download=0)
    assert r_pdf_inline.status_code == 200
    assert r_pdf_inline.headers["content-type"] == "application/pdf"
    assert r_pdf_inline.headers["content-disposition"].startswith("inline;")

    r_pdf_dl = _get(p_pdf, tok_alice, download=1)
    assert r_pdf_dl.status_code == 200
    assert r_pdf_dl.headers["content-disposition"].startswith("attachment;")

    r_xlsx = _get(p_xlsx, tok_alice)
    assert r_xlsx.status_code == 200
    assert r_xlsx.headers["content-type"] == "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    assert r_xlsx.headers["content-disposition"].startswith("attachment;")

    r_rtf = _get(p_rtf, tok_alice)
    assert r_rtf.status_code == 200
    assert r_rtf.headers["content-type"] == "application/rtf"
    assert r_rtf.headers["content-disposition"].startswith("attachment;")

    # 2. Shared project member Bob can download Alice's export from shared project chat -> 200 OK
    assert _get(s_docx, tok_bob).status_code == 200

    # 3. Bob cannot download Alice's PERSONAL chat export -> 403; Outsider Charlie gets 403 on BOTH!
    assert _get(p_docx, tok_bob).status_code == 403
    assert _get(p_docx, tok_charlie).status_code == 403
    assert _get(s_docx, tok_charlie).status_code == 403

    # 4. Deleting chat cleans up `exports/` and empty chat sandbox dir; `/api/media` returns 404
    asyncio.run(database.delete_chat(personal_chat["id"]))
    assert _get(p_docx, tok_alice).status_code == 404
    asyncio.run(storage_maintenance.cleanup_deleted_chat(personal_chat, shared=False))
    assert not p_exp_dir.exists()
    assert not p_exp_dir.parent.exists()

    # 5. Orphan exports accounting in `storage_health()` and cleanup in `run_maintenance()`
    orphan_dir = doc_generator.resolve_chat_exports_dir(alice, "ghost_deleted_chat_999", create=True)
    orphan_file = orphan_dir / "old_report.pdf"
    orphan_file.write_bytes(b"%PDF-1.4 orphan content" * 50)
    old_ts = time.time() - 3600.0
    os.utime(orphan_file, (old_ts, old_ts))
    os.utime(orphan_dir, (old_ts, old_ts))

    health_before = asyncio.run(storage_maintenance.storage_health())
    assert health_before["orphan_exports_bytes"] >= orphan_file.stat().st_size

    maint_res = asyncio.run(storage_maintenance.run_maintenance(can_vacuum=lambda: False))
    assert maint_res["removed_orphan_exports"] == 1
    assert not orphan_dir.exists()

    health_after = asyncio.run(storage_maintenance.storage_health())
    assert health_after["orphan_exports_bytes"] == 0
    asyncio.run(database.close_db_pool())
