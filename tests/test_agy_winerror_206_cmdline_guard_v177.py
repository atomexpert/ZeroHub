# -*- coding: utf-8 -*-
"""Isolated regression suite for v=177:
Full protection of Windows CLI subprocess launches from `[WinError 206]`
(`CreateProcessW` 32,767 UTF-16LE WCHAR command-line limit).

Covers:
1. Exact `windows_cmdline_wchar_len` (UTF-16LE WCHAR counting where non-BMP emojis
   count as 2 WCHAR and quote escaping is accounted for) and `is_cli_cmdline_too_long`.
2. Exact CryptoRait post-compaction regression:
   - Post-build spill (`len(effective_prompt) <= 16_000`, quote/emoji-heavy prompt
     pushing `CreateProcessW` > 24,000 / > 32,767 WCHAR) when `<CONTEXT_SUMMARY>`
     already mentions an old `_large_prompt_input_deadbeef.md` path.
   - Eager spill (`len(effective_prompt) > 16_000`) with old `_large_prompt_input_deadbeef.md`
     in `<CONTEXT_SUMMARY>`.
   - Guaranteed cleanup of temporary `_large_prompt_input_*.md` files after `stream_agy_turn`.
3. Anti-re-spill guard: once a stub prompt is in `spilled_stub_prompts`,
   `_spill_prompt_to_upload_file` is never invoked a second time on the same stub.
4. Clean `_format_recovery_assistant_tool_facts` filtering of ephemeral prompt-spill
   buffers (`_large_prompt_input_*.md`, `large_prompt_input.md`,
   `_compact_context_source.md`, `_passport_prompt_*.md`) while keeping real project paths.
5. Auxiliary CLI guards in `compact_chat_context` (16k threshold, `_posix_path_variants`,
   guaranteed `finally:` cleanup) and `generate_project_passport_via_cli` (spilling large
   passport prompts to `CHAT_SANDBOX_DIR/_passport_prompt_*.md` with least-privilege
   single-file `read_file(...)` allow and guaranteed `finally:` cleanup).
6. Native Windows `claude.exe` (`is_win_cmd == False`) and POSIX ceiling guards in
   `claude_engine.prepare_claude_turn_argv_and_stdin` without text loss.

Strict invariants:
- `0% GPU / 0 MB VRAM` (`CUDA_VISIBLE_DEVICES=""`, `ORT_DISABLE_ALL_GPU="1"`).
- Fully isolated on pytest `tmp_path`, zero touches to live `data/hub.db` or real CLIs.
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import sys
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

os.environ["CUDA_VISIBLE_DEVICES"] = ""
os.environ["ORT_DISABLE_ALL_GPU"] = "1"

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from app import agy_engine, brain_reader, claude_engine, config, database  # noqa: E402


LIVE_DB_PATH = (ROOT_DIR / "data" / "hub.db").resolve()


def _snapshot_live_db() -> tuple[int, int] | None:
    try:
        st = LIVE_DB_PATH.stat()
        return st.st_size, st.st_mtime_ns
    except FileNotFoundError:
        return None


def _make_fake_proc(
    events: list[dict[str, Any]],
    *,
    returncode: int = 0,
    stderr_text: str = "",
) -> MagicMock:
    proc = MagicMock(returncode=returncode)
    proc.pid = 79177
    proc.stdout = asyncio.StreamReader()
    for ev in events:
        proc.stdout.feed_data((json.dumps(ev, ensure_ascii=False) + "\n").encode("utf-8"))
    proc.stdout.feed_eof()
    proc.stderr = asyncio.StreamReader()
    if stderr_text:
        proc.stderr.feed_data(stderr_text.encode("utf-8"))
    proc.stderr.feed_eof()
    proc.wait = AsyncMock(return_value=returncode)
    proc.aclose_lease = AsyncMock()
    return proc


def _setup_isolated_agy_env(tmp_path: Path, monkeypatch) -> dict[str, Path]:
    tmp_users = tmp_path / "users"
    tmp_cli = tmp_path / "cli_homes"
    tmp_agy = tmp_cli / "admin" / ".gemini" / "antigravity-cli"
    tmp_proj_root = tmp_path / "projects_root"
    tmp_proj = tmp_proj_root / "CryptoRait"
    tmp_ws = tmp_path / "workspaces"
    tmp_sh = tmp_path / "shared_projects"
    tmp_up = tmp_path / "uploads"
    tmp_sbx = tmp_path / "chat_sandbox"
    for d in (
        tmp_users,
        tmp_agy / "conversations",
        tmp_agy / "brain",
        tmp_proj,
        tmp_ws,
        tmp_sh,
        tmp_up,
        tmp_sbx,
    ):
        d.mkdir(parents=True, exist_ok=True)

    fake_agy_bin = tmp_path / "fake_agy_v177.exe"
    fake_agy_bin.write_bytes(b"MZ")
    tmp_db = tmp_path / "hub_v177_isolated.db"

    monkeypatch.setattr(config, "DB_PATH", tmp_db)
    monkeypatch.setattr(database, "DB_PATH", tmp_db)
    monkeypatch.setattr(config, "USERS_DIR", tmp_users)
    monkeypatch.setattr(config, "CLI_HOMES_DIR", tmp_cli)
    monkeypatch.setattr(config, "AGY_CLI_DATA_DIR", tmp_agy)
    monkeypatch.setattr(agy_engine, "AGY_CLI_DATA_DIR", tmp_agy)
    monkeypatch.setattr(config, "PROJECTS_ROOT", tmp_proj_root)
    monkeypatch.setattr(database, "PROJECTS_ROOT", tmp_proj_root)
    monkeypatch.setattr(brain_reader, "PROJECTS_ROOT", tmp_proj_root)
    monkeypatch.setattr(config, "USER_WORKSPACES_DIR", tmp_ws)
    monkeypatch.setattr(database, "USER_WORKSPACES_DIR", tmp_ws)
    monkeypatch.setattr(brain_reader, "USER_WORKSPACES_DIR", tmp_ws)
    monkeypatch.setattr(config, "SHARED_PROJECTS_DIR", tmp_sh)
    monkeypatch.setattr(database, "SHARED_PROJECTS_DIR", tmp_sh)
    monkeypatch.setattr(brain_reader, "SHARED_PROJECTS_DIR", tmp_sh)
    monkeypatch.setattr(config, "UPLOADS_DIR", tmp_up)
    monkeypatch.setattr(agy_engine, "UPLOADS_DIR", tmp_up)
    monkeypatch.setattr(config, "CHAT_SANDBOX_DIR", tmp_sbx)
    monkeypatch.setattr(agy_engine, "CHAT_SANDBOX_DIR", tmp_sbx)
    monkeypatch.setattr(config, "get_effective_users_dir", lambda: tmp_users)
    monkeypatch.setattr(agy_engine, "resolve_agy_bin", lambda: str(fake_agy_bin))
    monkeypatch.setattr(agy_engine, "IS_WINDOWS", True)
    monkeypatch.setattr(agy_engine, "CAPACITY_RETRY_BACKOFF_SECS", (0.01, 0.01))
    monkeypatch.setattr(agy_engine, "AUTO_CONTINUE_PAUSE_SEC", 0.01)
    monkeypatch.setattr(agy_engine, "sync_user_cli_rules", lambda *a, **kw: None)
    monkeypatch.setattr(agy_engine, "ensure_user_cli_home", lambda *a, **kw: tmp_cli / "admin")
    monkeypatch.setattr(
        agy_engine,
        "resolve_agy_account_for_chat_turn",
        AsyncMock(
            return_value={
                "account": None,
                "target_pool": "gemini",
                "switched_from": None,
                "emit_failover": False,
            }
        ),
    )
    monkeypatch.setattr(
        agy_engine,
        "materialize_agy_account_home",
        AsyncMock(return_value=tmp_cli / "admin"),
    )
    monkeypatch.setattr(
        agy_engine,
        "sync_refreshed_agy_credentials_back",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        agy_engine.proxy_router,
        "ensure_proxy_for_context",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        database,
        "get_active_account_profile",
        AsyncMock(return_value=None),
    )
    monkeypatch.setattr(
        agy_engine,
        "extract_latest_turn_thinking",
        lambda *a, **kw: "",
    )
    agy_engine.ACTIVE_RUNS.clear()

    return {
        "users": tmp_users,
        "cli": tmp_cli,
        "proj": tmp_proj,
        "uploads": tmp_up,
        "sandbox": tmp_sbx,
        "fake_bin": fake_agy_bin,
    }


def test_windows_cmdline_wchar_len_counts_non_bmp_emojis_as_two_wchars() -> None:
    assert agy_engine.AGY_EAGER_PROMPT_SPILL_CHARS == 16_000
    assert agy_engine.AGY_WINDOWS_MAX_CMDLINE_WCHARS == 24_000
    assert agy_engine.AGY_POSIX_MAX_CMDLINE_BYTES == 100_000

    ascii_len = agy_engine.windows_cmdline_wchar_len(["agy.exe", "-p", "AAA"])
    emoji_len = agy_engine.windows_cmdline_wchar_len(["agy.exe", "-p", "🚀📋🌿"])
    assert emoji_len - ascii_len == 3, (
        f"Expected 3 extra UTF-16 WCHARs for 3 non-BMP emojis, got {emoji_len - ascii_len}"
    )

    single_a = agy_engine.windows_cmdline_wchar_len(["agy.exe", "-p", "A"])
    for emoji in ("🚀", "📋", "🌿"):
        assert agy_engine.windows_cmdline_wchar_len(["agy.exe", "-p", emoji]) == single_a + 1

    # Escaped quotes expand in list2cmdline
    plain_100 = agy_engine.windows_cmdline_wchar_len(["agy.exe", "-p", "a" * 100])
    quoted_100 = agy_engine.windows_cmdline_wchar_len(["agy.exe", "-p", '"' * 100])
    assert quoted_100 >= plain_100 + 100

    # 12,500 non-BMP emojis have Python len == 12,500 (< 24,000) but UTF-16LE WCHAR == 25,000+ (> 24,000)
    emoji_heavy = ["agy.exe", "-p", "🚀" * 12_500]
    assert len(emoji_heavy[2]) == 12_500
    assert agy_engine.windows_cmdline_wchar_len(emoji_heavy) > agy_engine.AGY_WINDOWS_MAX_CMDLINE_WCHARS
    assert agy_engine.is_cli_cmdline_too_long(emoji_heavy, is_windows=True) is True
    assert agy_engine.is_cli_cmdline_too_long(emoji_heavy, is_windows=False) is False

    # POSIX checks UTF-8 byte sum (> 100,000 bytes)
    posix_huge = ["agy", "-p", "я" * 55_000]  # 110,000 UTF-8 bytes
    assert agy_engine.is_cli_cmdline_too_long(posix_huge, is_windows=False) is True
    assert agy_engine.is_cli_cmdline_too_long(["agy", "-p", "ok"], is_windows=True) is False


def test_cryptorait_post_compaction_bug_spills_even_with_old_spill_mention(
    tmp_path: Path, monkeypatch
) -> None:
    db_before = _snapshot_live_db()
    env = _setup_isolated_agy_env(tmp_path, monkeypatch)

    # Extra dirs add realistic --add-dir / --settings weight, mirroring CryptoRait workspace.
    extra_dirs = [tmp_path / f"extra_workspace_dir_{i:02d}_cryptorait" for i in range(6)]
    for d in extra_dirs:
        d.mkdir(exist_ok=True)

    old_spill_ref = r"D:\Internet\Antigravity\Antigravity_Hub\users\admin\uploads\old\_large_prompt_input_deadbeef.md"

    # Case A: effective_prompt stays <= 16_000 chars (bypassing Step 1 eager spill),
    # contains `_large_prompt_input_deadbeef.md` inside `<CONTEXT_SUMMARY>`,
    # yet quotes + non-BMP emojis + --settings push raw CreateProcessW cmdline > 32_767 WCHAR!
    quote_emoji_body = ('"🚀📋🌿" ' * 1_650)  # ~11,550 Python chars, expands to >24,000 WCHAR alone
    summary_case_a = (
        f"### 1. Цель\nCryptoRait после сжатия. Старый буфер: `{old_spill_ref}`.\n"
        f"### 2. Данные\n{quote_emoji_body}\n"
        "TAIL_MARKER_CASE_A"
    )

    # Case B: effective_prompt ~ 25_000 chars (> 16_000 eager spill threshold),
    # also referencing `_large_prompt_input_deadbeef.md` inside `<CONTEXT_SUMMARY>`.
    summary_case_b = (
        f"### 1. Цель\nCryptoRait 25k после сжатия. Старый буфер: `{old_spill_ref}`.\n"
        + ("Строка контекста \"🚀📋🌿\" с техническими деталями.\n" * 480)
        + "TAIL_MARKER_CASE_B"
    )

    for case_name, summary_txt, tail_marker, expect_under_eager in (
        ("post_build_under_16k_quote_emoji", summary_case_a, "TAIL_MARKER_CASE_A", True),
        ("eager_over_16k_25k_prompt", summary_case_b, "TAIL_MARKER_CASE_B", False),
    ):
        captured: list[dict[str, Any]] = []

        async def _fake_exec(*cmd: Any, **kwargs: Any) -> MagicMock:
            cmd_list = [str(c) for c in cmd]
            p_arg = cmd_list[cmd_list.index("-p") + 1]
            wchar_len = agy_engine.windows_cmdline_wchar_len(cmd_list)
            m_path = re.search(r"([^\s`]+_large_prompt_input_[0-9a-f]+\.md)", p_arg)
            spilled_path = Path(m_path.group(1)) if m_path else None
            spilled_content = (
                spilled_path.read_text(encoding="utf-8")
                if (spilled_path is not None and spilled_path.is_file())
                else ""
            )
            captured.append(
                {
                    "cmd": cmd_list,
                    "p_arg": p_arg,
                    "wchar_len": wchar_len,
                    "spilled_path": spilled_path,
                    "spilled_content": spilled_content,
                }
            )
            return _make_fake_proc(
                [
                    {"event": "init", "conversation_id": f"conv-{case_name}"},
                    {
                        "event": "step_update",
                        "step_update": {
                            "step_type": "agent_response",
                            "state": "DONE",
                            "text_delta": f"Готово ({case_name})",
                        },
                    },
                    {"event": "result", "result": {"status": "DONE", "usage": {}}},
                ]
            )

        monkeypatch.setattr(agy_engine, "create_agy_subprocess_exec", _fake_exec)

        async def _run() -> list[dict[str, Any]]:
            return [
                ev
                async for ev in agy_engine.stream_agy_turn(
                    chat_id=f"chat-{case_name}",
                    kind="project",
                    project_name="CryptoRait",
                    model="gemini-4-neon-high",
                    access_mode="write_files",
                    prompt=f"Реализуй задачу ({case_name}) с учётом сводки.",
                    attachments=[],
                    agy_conversation_id="",
                    history_messages=[{"id": 10, "role": "user", "content": "Go"}],
                    compacted_summary=summary_txt,
                    compacted_up_to_msg_id=9,
                    resolved_project_dir=env["proj"],
                    extra_dirs=extra_dirs,
                )
            ]

        events = asyncio.run(_run())
        assert any(e.get("type") == "done" for e in events), f"{case_name}: expected done event, got {events}"
        assert len(captured) == 1
        rec = captured[0]

        if expect_under_eager:
            assert len(rec["spilled_content"]) <= agy_engine.AGY_EAGER_PROMPT_SPILL_CHARS, (
                f"Expected Case A prompt to trigger Step 2 post-build spill (len={len(rec['spilled_content'])})"
            )
            raw_unspilled_cmd = list(rec["cmd"])
            raw_unspilled_cmd[raw_unspilled_cmd.index("-p") + 1] = rec["spilled_content"]
            assert agy_engine.windows_cmdline_wchar_len(raw_unspilled_cmd) > agy_engine.AGY_WINDOWS_MAX_CMDLINE_WCHARS
        else:
            assert len(rec["spilled_content"]) > agy_engine.AGY_EAGER_PROMPT_SPILL_CHARS

        assert rec["wchar_len"] < agy_engine.AGY_WINDOWS_MAX_CMDLINE_WCHARS, (
            f"{case_name}: final cmdline must be < 24,000 WCHAR, got {rec['wchar_len']}"
        )
        assert rec["spilled_path"] is not None, f"{case_name}: prompt was not spilled to upload file"
        assert rec["spilled_path"].name != "_large_prompt_input_deadbeef.md"
        assert old_spill_ref in rec["spilled_content"]
        assert tail_marker in rec["spilled_content"]
        assert str(rec["spilled_path"].parent) in rec["cmd"]
        # Temporary prompt spill file MUST be deleted in `finally:` after stream_agy_turn completes.
        assert not rec["spilled_path"].exists(), (
            f"{case_name}: spilled temp file was not cleaned up: {rec['spilled_path']}"
        )

    assert _snapshot_live_db() == db_before


def test_spilled_stub_prompts_prevents_duplicate_spill(tmp_path: Path, monkeypatch) -> None:
    db_before = _snapshot_live_db()
    env = _setup_isolated_agy_env(tmp_path, monkeypatch)

    orig_spill = agy_engine._spill_prompt_to_upload_file
    spill_calls: list[Path] = []

    def _spy_spill(prompt_text: str, upload_dir: Path) -> tuple[Path, str]:
        f_path, stub = orig_spill(prompt_text, upload_dir)
        spill_calls.append(f_path)
        return f_path, stub

    monkeypatch.setattr(agy_engine, "_spill_prompt_to_upload_file", _spy_spill)
    # Force cmdline length check to ALWAYS report True, even for the short stub.
    monkeypatch.setattr(agy_engine, "is_cli_cmdline_too_long", lambda *a, **kw: True)

    exec_attempt = 0

    async def _fake_exec_retry(*cmd: Any, **kwargs: Any) -> MagicMock:
        nonlocal exec_attempt
        exec_attempt += 1
        if exec_attempt == 1:
            return _make_fake_proc(
                [
                    {
                        "event": "result",
                        "result": {
                            "status": "ERROR",
                            "error": "There was a network issue connecting to the server",
                            "usage": {},
                        },
                    }
                ],
                returncode=1,
            )
        return _make_fake_proc(
            [
                {"event": "init", "conversation_id": "conv-nospill-dup"},
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": "Ответ после ретрая",
                    },
                },
                {"event": "result", "result": {"status": "DONE", "usage": {}}},
            ]
        )

    monkeypatch.setattr(agy_engine, "create_agy_subprocess_exec", _fake_exec_retry)

    # Sub-case 1: prompt <= 16_000 spilled at Step 2, then retried once on capacity error
    events_1 = asyncio.run(
        _collect_stream(
            agy_engine.stream_agy_turn(
                chat_id="chat-dup-guard-1",
                kind="project",
                project_name="CryptoRait",
                model="gemini-4-neon-high",
                access_mode="read_only",
                prompt="Короткий запрос с проверкой повторного ретрая.",
                attachments=[],
                agy_conversation_id="",
                history_messages=[],
                resolved_project_dir=env["proj"],
            )
        )
    )
    assert any(e.get("type") == "done" for e in events_1)
    assert exec_attempt == 2
    assert len(spill_calls) == 1, f"Stub must not be re-spilled on retry, got {len(spill_calls)} calls"
    assert not spill_calls[0].exists()

    # Sub-case 2: prompt > 16_000 spilled at Step 1; Step 2 sees `cmd_too_long == True`
    # yet MUST NOT call `_spill_prompt_to_upload_file` a second time.
    spill_calls.clear()
    exec_attempt = 0
    events_2 = asyncio.run(
        _collect_stream(
            agy_engine.stream_agy_turn(
                chat_id="chat-dup-guard-2",
                kind="project",
                project_name="CryptoRait",
                model="gemini-4-neon-high",
                access_mode="read_only",
                prompt="Большой запрос " + ("X" * 17_500),
                attachments=[],
                agy_conversation_id="",
                history_messages=[],
                resolved_project_dir=env["proj"],
            )
        )
    )
    assert any(e.get("type") == "done" for e in events_2)
    assert exec_attempt == 2
    assert len(spill_calls) == 1, f"Eagerly spilled stub must not be re-spilled at Step 2, got {len(spill_calls)} calls"
    assert not spill_calls[0].exists()
    assert _snapshot_live_db() == db_before


async def _collect_stream(agen) -> list[dict[str, Any]]:
    return [ev async for ev in agen]


def test_format_recovery_assistant_tool_facts_filters_ephemeral_spill_files() -> None:
    ephemeral_paths = [
        r"D:\Internet\Antigravity\Antigravity_Hub\users\admin\uploads\c1\_large_prompt_input_1234abcd.md",
        r"C:\tmp\large_prompt_input.md",
        "/var/uploads/chat/_compact_context_source.md",
        r"D:\sandbox\_passport_prompt_abcd1234.md",
    ]
    for ep in ephemeral_paths:
        assert agy_engine._is_ephemeral_prompt_spill_path(ep) is True

    for real_p in ("strategy_lab.py", "app/main.py", "docs/prompt_notes.md"):
        assert agy_engine._is_ephemeral_prompt_spill_path(real_p) is False

    tool_calls = [
        {"name": "read_file", "state": "DONE", "parameters": {"Path": ephemeral_paths[0]}},
        {"name": "read_file", "state": "DONE", "parameters": {"Path": ephemeral_paths[1]}},
        {"name": "read_file", "state": "DONE", "parameters": {"file_path": ephemeral_paths[2]}},
        {"name": "read_file", "state": "DONE", "parameters": {"path": ephemeral_paths[3]}},
        {"name": "edit_file", "state": "DONE", "parameters": {"Path": "strategy_lab.py"}},
        {"name": "read_file", "state": "DONE", "parameters": {"Path": "app/main.py"}},
    ]
    facts = agy_engine._format_recovery_assistant_tool_facts(tool_calls)
    assert "strategy_lab.py" in facts
    assert "app/main.py" in facts
    for forbidden in (
        "_large_prompt_input_",
        "large_prompt_input.md",
        "_compact_context_source.md",
        "_passport_prompt_",
    ):
        assert forbidden not in facts

    # Only ephemeral files -> empty facts string
    only_ephemeral = [
        {"name": "read_file", "state": "DONE", "parameters": {"Path": ep}}
        for ep in ephemeral_paths
    ]
    assert agy_engine._format_recovery_assistant_tool_facts(only_ephemeral) == ""


def test_compact_chat_context_spills_at_16k_and_cleans_temp_file(
    tmp_path: Path, monkeypatch
) -> None:
    db_before = _snapshot_live_db()
    _setup_isolated_agy_env(tmp_path, monkeypatch)

    captured_cmds: list[list[str]] = []
    seen_file_during_exec: list[bool] = []

    async def _fake_compact_exec(*cmd: Any, **kwargs: Any) -> MagicMock:
        cmd_list = [str(c) for c in cmd]
        captured_cmds.append(cmd_list)
        add_dir = Path(cmd_list[cmd_list.index("--add-dir") + 1])
        seen_file_during_exec.append((add_dir / "_compact_context_source.md").is_file())
        return _make_fake_proc(
            [
                {"event": "init", "conversation_id": "tmp-compact-v177"},
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": "### 1. Цель\nСводка OK.",
                    },
                },
                {"event": "result", "result": {"status": "DONE", "usage": {}}},
            ]
        )

    monkeypatch.setattr(agy_engine, "create_agy_subprocess_exec", _fake_compact_exec)

    # ~18,000 chars: above new 16,000 threshold, below old 22,000 threshold
    messages = [
        {"id": i, "role": "user" if i % 2 else "assistant", "content": f"Шаг {i}: " + ("абвгд " * 300)}
        for i in range(1, 11)
    ]
    chat = {"id": "cmp-v177", "kind": "project", "project_name": "CryptoRait", "user_id": "admin"}
    res = asyncio.run(
        agy_engine.compact_chat_context(
            chat=chat,
            messages=messages,
            model="gemini-4-argon-low",
            user_id="admin",
        )
    )
    assert "Сводка OK." in res["summary"]
    assert len(captured_cmds) == 1
    assert seen_file_during_exec == [True]
    cmd = captured_cmds[0]
    assert agy_engine.windows_cmdline_wchar_len(cmd) < agy_engine.AGY_WINDOWS_MAX_CMDLINE_WCHARS
    assert "--add-dir" in cmd
    up_dir = Path(cmd[cmd.index("--add-dir") + 1])
    settings = json.loads(cmd[cmd.index("--settings") + 1])
    expected_allow = [f"read_file({p}/*)" for p in agy_engine._posix_path_variants(up_dir)]
    assert settings["permissions"]["allow"] == expected_allow
    assert "read_file(*)" not in settings["permissions"]["deny"]
    assert not (up_dir / "_compact_context_source.md").exists()

    # Even if proxy setup fails BEFORE subprocess launch, `_compact_context_source.md` MUST be removed!
    monkeypatch.setattr(
        agy_engine.proxy_router,
        "ensure_proxy_for_context",
        AsyncMock(side_effect=RuntimeError("simulated proxy failure")),
    )
    try:
        asyncio.run(
            agy_engine.compact_chat_context(
                chat=chat,
                messages=messages,
                model="gemini-4-argon-low",
                user_id="admin",
            )
        )
        assert False, "Expected RuntimeError from simulated proxy failure"
    except RuntimeError as exc:
        assert "simulated proxy failure" in str(exc)
    assert not (up_dir / "_compact_context_source.md").exists()
    assert _snapshot_live_db() == db_before


def test_generate_project_passport_via_cli_spills_large_prompt_and_cleans_up(
    tmp_path: Path, monkeypatch
) -> None:
    db_before = _snapshot_live_db()
    env = _setup_isolated_agy_env(tmp_path, monkeypatch)

    huge_snapshot = (
        "PASSPORT_SNAPSHOT_HEAD\n"
        + ('"module_🚀📋🌿": "описание модуля и правил проекта"\n' * 600)
        + "PASSPORT_SNAPSHOT_TAIL"
    )
    assert len(huge_snapshot) > 26_000
    monkeypatch.setattr(agy_engine, "_collect_project_disk_snapshot", lambda _p: huge_snapshot)

    captured: list[dict[str, Any]] = []

    async def _fake_passport_exec(*cmd: Any, **kwargs: Any) -> MagicMock:
        cmd_list = [str(c) for c in cmd]
        p_arg = cmd_list[cmd_list.index("-p") + 1]
        m = re.search(r"([^\s`]+_passport_prompt_[0-9a-f]+\.md)", p_arg)
        tmp_f = Path(m.group(1)) if m else None
        captured.append(
            {
                "cmd": cmd_list,
                "p_arg": p_arg,
                "wchar_len": agy_engine.windows_cmdline_wchar_len(cmd_list),
                "settings": json.loads(cmd_list[cmd_list.index("--settings") + 1]),
                "tmp_file": tmp_f,
                "file_text": tmp_f.read_text(encoding="utf-8") if (tmp_f and tmp_f.is_file()) else "",
            }
        )
        payload = json.dumps(
            {
                "passport_overview": "- CryptoRait обзор",
                "passport_rules": "- Строгие правила",
                "passport_file_map": "- strategy_lab.py",
                "starter_changelog": [],
            },
            ensure_ascii=False,
        )
        return _make_fake_proc(
            [
                {"event": "init", "conversation_id": "tmp-pass-v177"},
                {
                    "event": "step_update",
                    "step_update": {
                        "step_type": "agent_response",
                        "state": "DONE",
                        "text_delta": payload,
                    },
                },
                {"event": "result", "result": {"status": "DONE", "usage": {}}},
            ]
        )

    monkeypatch.setattr(agy_engine, "create_agy_subprocess_exec", _fake_passport_exec)

    res = asyncio.run(
        agy_engine.generate_project_passport_via_cli(
            project_name="CryptoRait",
            project_dir=env["proj"],
            recent_chats=[],
            preferred_model="gemini-4-argon-low",
        )
    )
    assert "CryptoRait обзор" in res["passport_overview"]
    assert len(captured) == 1
    rec = captured[0]
    assert rec["wchar_len"] < 25_000
    assert rec["wchar_len"] <= agy_engine.AGY_WINDOWS_MAX_CMDLINE_WCHARS
    assert rec["tmp_file"] is not None
    assert rec["tmp_file"].parent.resolve() == env["sandbox"].resolve()
    assert "PASSPORT_SNAPSHOT_HEAD" in rec["file_text"]
    assert "PASSPORT_SNAPSHOT_TAIL" in rec["file_text"]

    # Security & least-privilege verification
    assert rec["cmd"][rec["cmd"].index("--add-dir") + 1] == str(env["sandbox"])
    assert rec["settings"]["allowNonWorkspaceAccess"] is False
    expected_allow = [f"read_file({p})" for p in agy_engine._posix_path_variants(rec["tmp_file"])]
    assert rec["settings"]["permissions"]["allow"] == expected_allow
    deny_set = set(rec["settings"]["permissions"]["deny"])
    assert "read_file(*)" not in deny_set
    assert "write_file(*)" in deny_set
    assert "command(*)" in deny_set
    assert set(agy_engine.HEADLESS_ASYNC_DENY_PATTERNS).issubset(deny_set)

    # Temp file MUST be deleted in `finally:`
    assert not rec["tmp_file"].exists()
    assert list(env["sandbox"].glob("_passport_prompt_*.md")) == []

    # Also verify cleanup if an error happens before launch
    monkeypatch.setattr(
        agy_engine.proxy_router,
        "ensure_proxy_for_context",
        AsyncMock(side_effect=RuntimeError("passport proxy fail")),
    )
    try:
        asyncio.run(
            agy_engine.generate_project_passport_via_cli(
                project_name="CryptoRait",
                project_dir=env["proj"],
                recent_chats=[],
                preferred_model="gemini-4-argon-low",
            )
        )
        assert False, "Expected RuntimeError"
    except RuntimeError as exc:
        assert "passport proxy fail" in str(exc)
    assert list(env["sandbox"].glob("_passport_prompt_*.md")) == []
    assert _snapshot_live_db() == db_before


def test_prepare_claude_turn_argv_and_stdin_native_exe_and_posix(
    tmp_path: Path, monkeypatch
) -> None:
    sec = {
        "permission_mode": "acceptEdits",
        "disallowed_tools": ["Bash", "Agent"],
        "allowed_tools": ["Read", "Edit"],
    }
    mcp_cfg = tmp_path / "mcp.json"
    mcp_cfg.write_text("{}", encoding="utf-8")

    # Build >26,000-char system_prompt with quotes, emojis, and Markdown table lines
    lines = ["SYS_START_MARKER: Правила проекта \"CryptoRait\" 🚀📋🌿"]
    for i in range(420):
        lines.append(f"| row_{i:03d} | \"value_{i}\" | 🚀📋🌿 длинный текст правила безопасности |")
    lines.append("SYS_END_MARKER: Конец системных правил")
    huge_sys = "\n".join(lines)
    assert len(huge_sys) > 26_000
    user_prompt = "USER_TASK_MARKER: Проверь расчёты стратегии."

    # 1) Native Windows `.exe` (`IS_WINDOWS=True`, `is_win_cmd=False`)
    monkeypatch.setattr(claude_engine, "IS_WINDOWS", True)
    monkeypatch.setattr(config, "IS_WINDOWS", True)
    native_exe = r"D:\ZeroHub\tools\claude\bin\claude.exe"
    argv_win, stdin_win = claude_engine.prepare_claude_turn_argv_and_stdin(
        native_exe,
        prompt_text=user_prompt,
        model_slug="claude-sonnet-4-6",
        effort="high",
        sec=sec,
        mcp_config_path=mcp_cfg,
        system_prompt=huge_sys,
    )
    win_wchars = agy_engine.windows_cmdline_wchar_len(argv_win)
    assert win_wchars <= 24_000
    assert win_wchars < 25_000
    assert argv_win[0] == native_exe
    assert "--append-system-prompt" in argv_win
    head_in_argv = argv_win[argv_win.index("--append-system-prompt") + 1]
    assert "SYS_START_MARKER" in head_in_argv
    assert "SYS_END_MARKER" in stdin_win
    assert user_prompt in stdin_win
    assert stdin_win.index("SYS_END_MARKER") < stdin_win.index(user_prompt)

    # Zero text loss: every single row from 000..419 appears in head_in_argv or stdin_win!
    combined_sys = head_in_argv + "\n" + stdin_win
    for i in range(420):
        assert f"| row_{i:03d} | \"value_{i}\" |" in combined_sys, f"Lost row_{i:03d} during spill"

    # Moderate system_prompt (e.g. 12,000 chars) stays inline on native `.exe` (limit 24,000 WCHAR)
    mid_sys = "MID_SYS_RULE\n" + ("a" * 12_000)
    argv_mid, stdin_mid = claude_engine.prepare_claude_turn_argv_and_stdin(
        native_exe,
        prompt_text=user_prompt,
        model_slug="claude-sonnet-4-6",
        effort="high",
        sec=sec,
        mcp_config_path=mcp_cfg,
        system_prompt=mid_sys,
    )
    assert stdin_mid == user_prompt
    assert argv_mid[argv_mid.index("--append-system-prompt") + 1] == mid_sys

    # 2) Windows `.cmd` shim still enforces 7,200 WCHAR ceiling
    cmd_shim = r"C:\Users\admin\AppData\Roaming\npm\claude.cmd"
    argv_cmd, stdin_cmd = claude_engine.prepare_claude_turn_argv_and_stdin(
        cmd_shim,
        prompt_text=user_prompt,
        model_slug="claude-sonnet-4-6",
        effort="high",
        sec=sec,
        mcp_config_path=mcp_cfg,
        system_prompt=huge_sys,
    )
    assert agy_engine.windows_cmdline_wchar_len(argv_cmd) <= 7200
    assert "SYS_END_MARKER" in stdin_cmd
    assert user_prompt in stdin_cmd

    # 3) POSIX (`IS_WINDOWS=False`): 90,000 UTF-8 byte ceiling
    monkeypatch.setattr(claude_engine, "IS_WINDOWS", False)
    monkeypatch.setattr(config, "IS_WINDOWS", False)
    posix_bin = "/usr/local/bin/claude"
    # 26k stays inline on POSIX (< 90,000 UTF-8 bytes)
    argv_p_ok, stdin_p_ok = claude_engine.prepare_claude_turn_argv_and_stdin(
        posix_bin,
        prompt_text=user_prompt,
        model_slug="claude-sonnet-4-6",
        effort="high",
        sec=sec,
        mcp_config_path=mcp_cfg,
        system_prompt=huge_sys,
    )
    assert stdin_p_ok == user_prompt
    assert sum(len(a.encode("utf-8")) for a in argv_p_ok) <= 90_000

    # > 90,000 UTF-8 bytes spills cleanly on POSIX
    posix_huge = "POSIX_HEAD\n" + ("Кириллица_строка_правил_0123456789\n" * 2_000) + "POSIX_TAIL"
    assert len(posix_huge.encode("utf-8")) > 95_000
    argv_p_big, stdin_p_big = claude_engine.prepare_claude_turn_argv_and_stdin(
        posix_bin,
        prompt_text=user_prompt,
        model_slug="claude-sonnet-4-6",
        effort="high",
        sec=sec,
        mcp_config_path=mcp_cfg,
        system_prompt=posix_huge,
    )
    assert sum(len(a.encode("utf-8")) for a in argv_p_big) <= 90_000
    assert "POSIX_HEAD" in argv_p_big[argv_p_big.index("--append-system-prompt") + 1]
    assert "POSIX_TAIL" in stdin_p_big
    assert user_prompt in stdin_p_big
