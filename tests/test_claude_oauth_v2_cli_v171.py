"""
Isolated regression tests for ZeroHub v=171: Claude Code CLI v2.1.327+ OAuth & native binary compatibility.

Covers:
1. `extract_oauth_url()` for long (~550-char) `https://claude.com/cai/oauth/authorize?...` URLs with all
   v2.1.327 scopes (`user:profile`, `user:inference`, `user:sessions:claude_code`, `user:mcp_servers`,
   `user:file_upload`, `user:plugins`, `user:privacy_consents:write`, `code_challenge`, `state`) and
   `Paste code here if prompted >`:
   - single-line output;
   - 80-column hard-wrapped across 7 lines (including continuation lines without `=` or `&`);
   - Ink TUI CSI cursor movement codes (`\x1b[2B`) with no whitespace before `Paste code here`;
   - OSC-8 terminal hyperlinks (`\x1b]8;;...\x07` and `\x1b]8;;...\x1b\\`);
   - official subdomains (`platform.claude.com`, `console.anthropic.com`, `auth.anthropic.com`, `claude.ai`)
     and rejection of lookalike domains.
2. Chunked streaming in `start_claude_oauth_flow()`: 550-char URL emitted across 3 separate `stdout.flush()`
   chunks (both mid-URL and line-wrapped) returns the full untrimmed URL with `state=...`.
3. `normalize_claude_oauth_code_input()` and `POST /api/claude/auth/flow/{flow_id}/code` accepting
   `GOODCODE#state`, whitespace-padded codes, query-only strings, and full redirect URLs
   (`https://platform.claude.com/oauth/code/callback?...` and `http://localhost:54545/callback?...`),
   plus snake_case `claudeAiOauth.access_token` and `credentials.json` fallback.
4. Direct resolution of native binary `bin/claude.exe` (`bin/claude` on POSIX) and `package.json` version
   detection in `_resolve_claude_details()` / `get_claude_cli_info()` without spawning `--version`, plus
   platform-package and legacy `cli.js` fallbacks.

Runs 100% inside `tempfile.TemporaryDirectory()` — never touches live `data/hub.db` or the running server.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from tests.test_chatgpt_codex_integration import _MiniAsgiClient, _unlink_test_junctions  # noqa: E402


V2_LONG_OAUTH_URL = (
    "https://claude.com/cai/oauth/authorize"
    "?code=true"
    "&client_id=9d1c250a-e61b-44d9-8860-d356afed0360"
    "&response_type=code"
    "&redirect_uri=https%3A%2F%2Fplatform.claude.com%2Foauth%2Fcode%2Fcallback"
    "&scope=org%3Acreate_api_key+user%3Aprofile+user%3Ainference"
    "+user%3Asessions%3Aclaude_code+user%3Amcp_servers+user%3Afile_upload"
    "+user%3Aplugins+user%3Aprivacy_consents%3Awrite"
    "&code_challenge=E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM_0123456789abcdef"
    "&code_challenge_method=S256"
    "&state=st_v21327_full_untrimmed_state_token_9876543210abcdef_end"
)

MOCK_CHUNKED_CLAUDE_CLI = textwrap.dedent(
    r'''
    import json, os, sys, time
    from pathlib import Path

    def cfg_dir():
        return Path(os.environ.get("CLAUDE_CONFIG_DIR", "."))

    def main():
        args = sys.argv[1:]
        if "--version" in args:
            print("2.1.327 (Claude Code)")
            return 0
        if args[:2] == ["auth", "login"]:
            url = os.environ["MOCK_V2_OAUTH_URL"]
            mode = os.environ.get("MOCK_CHUNK_MODE", "mid_url")
            cred_name = os.environ.get("MOCK_CRED_FILENAME", ".credentials.json")
            snake_case = os.environ.get("MOCK_SNAKE_CREDS", "0") == "1"

            sys.stdout.write("Browser didn't open? Use the url below to sign in:\n\n")
            sys.stdout.flush()

            if mode == "wrapped_lines":
                wrapped = [url[i:i + 80] for i in range(0, len(url), 80)]
                c1 = "\n".join(wrapped[:2]) + "\n"
                c2 = "\n".join(wrapped[2:5]) + "\n"
                c3 = "\n".join(wrapped[5:]) + "\x1b[2BPaste code here if prompted > "
            else:
                p1 = len(url) // 3
                p2 = (2 * len(url)) // 3
                c1 = url[:p1]
                c2 = url[p1:p2]
                c3 = url[p2:] + "\n\nPaste code here if prompted > "

            for idx, part in enumerate((c1, c2, c3)):
                if idx > 0:
                    time.sleep(0.06)
                sys.stdout.write(part)
                sys.stdout.flush()

            code = sys.stdin.readline().strip()
            expected = os.environ.get("MOCK_EXPECTED_CODE", "GOODCODE#state")
            if code != expected:
                sys.stdout.write(f"OAuth error: expected {expected!r}, got {code!r}\n")
                sys.stdout.flush()
                return 1

            if snake_case:
                payload = {
                    "claudeAiOauth": {
                        "access_token": "at_v21327_snake@example.com",
                        "refresh_token": "rt_v21327_snake",
                        "expires_at": 1999999999000,
                        "subscription_type": "max",
                    }
                }
            else:
                payload = {
                    "claudeAiOauth": {
                        "accessToken": "at_v21327_user@example.com",
                        "refreshToken": "rt_v21327",
                        "expiresAt": 1999999999000,
                        "scopes": ["user:inference", "user:profile"],
                        "subscriptionType": "max",
                    }
                }
            (cfg_dir() / cred_name).write_text(json.dumps(payload), encoding="utf-8")
            print("Login successful.")
            return 0

        if args[:2] == ["auth", "status"]:
            print(json.dumps({
                "loggedIn": True,
                "email": "v21327@example.com",
                "subscriptionType": "max",
                "authMethod": "claude.ai",
                "accountUuid": "uuid-v21327",
            }))
            return 0
        return 2

    sys.exit(main())
    '''
)


class TestClaudeOAuthV2CliV171(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        import app.agy_engine as agy_engine
        import app.claude_engine as claude_engine
        import app.config as config
        import app.database as database

        self._live_db = ROOT_DIR / "data" / "hub.db"
        self._live_stat = (
            (self._live_db.stat().st_mtime_ns, self._live_db.stat().st_size)
            if self._live_db.exists()
            else None
        )
        self._tmp = tempfile.TemporaryDirectory(prefix="agy_test_claude_v171_", ignore_cleanup_errors=True)
        self.tmp = Path(self._tmp.name).resolve()
        self._orig = {
            "cfg_db": config.DB_PATH,
            "db_db": database.DB_PATH,
            "cfg_cli": config.CLI_HOMES_DIR,
            "cfg_tools": config.CLAUDE_TOOLS_DIR,
            "cl_tools": claude_engine.CLAUDE_TOOLS_DIR,
            "cfg_agy": config.AGY_CLI_DATA_DIR,
            "eng_agy": agy_engine.AGY_CLI_DATA_DIR,
            "env_bin": os.environ.get("HUB_CLAUDE_BIN"),
            "env_real_home": os.environ.get("HUB_REAL_HOME"),
            "env_appdata": os.environ.get("APPDATA"),
            "env_url": os.environ.get("MOCK_V2_OAUTH_URL"),
            "env_mode": os.environ.get("MOCK_CHUNK_MODE"),
            "env_exp": os.environ.get("MOCK_EXPECTED_CODE"),
            "env_cred": os.environ.get("MOCK_CRED_FILENAME"),
            "env_snake": os.environ.get("MOCK_SNAKE_CREDS"),
        }
        for d in ("cli_homes", "tools", "agy"):
            (self.tmp / d).mkdir(parents=True, exist_ok=True)
        self.mock_py = self.tmp / "mock_claude_v2.py"
        self.mock_py.write_text(MOCK_CHUNKED_CLAUDE_CLI, encoding="utf-8")

        config.DB_PATH = self.tmp / "test_v171.db"
        database.DB_PATH = config.DB_PATH
        config.CLI_HOMES_DIR = self.tmp / "cli_homes"
        config.CLAUDE_TOOLS_DIR = self.tmp / "tools"
        claude_engine.CLAUDE_TOOLS_DIR = self.tmp / "tools"
        config.AGY_CLI_DATA_DIR = self.tmp / "agy"
        agy_engine.AGY_CLI_DATA_DIR = self.tmp / "agy"
        os.environ["HUB_CLAUDE_BIN"] = str(self.mock_py)
        os.environ["MOCK_V2_OAUTH_URL"] = V2_LONG_OAUTH_URL
        os.environ["MOCK_CHUNK_MODE"] = "mid_url"
        os.environ["MOCK_EXPECTED_CODE"] = "GOODCODE#state"
        os.environ["MOCK_CRED_FILENAME"] = ".credentials.json"
        os.environ["MOCK_SNAKE_CREDS"] = "0"
        config._CLAUDE_INFO_CACHE.clear()

        self._usage_patch = patch.object(
            claude_engine,
            "_http_get_usage_sync",
            return_value=(200, {"five_hour": {"utilization": 10.0, "resets_at": "2026-11-22T12:00:00+00:00"}}),
        )
        self._usage_patch.start()
        await database.init_db()

    async def asyncTearDown(self) -> None:
        import app.agy_engine as agy_engine
        import app.claude_engine as claude_engine
        import app.config as config
        import app.database as database

        self._usage_patch.stop()
        for fid, fl in list(claude_engine._OAUTH_FLOWS.items()):
            await claude_engine.cancel_claude_oauth_flow(fl.user_id, fid)

        config.DB_PATH = self._orig["cfg_db"]
        database.DB_PATH = self._orig["db_db"]
        config.CLI_HOMES_DIR = self._orig["cfg_cli"]
        config.CLAUDE_TOOLS_DIR = self._orig["cfg_tools"]
        claude_engine.CLAUDE_TOOLS_DIR = self._orig["cl_tools"]
        config.AGY_CLI_DATA_DIR = self._orig["cfg_agy"]
        agy_engine.AGY_CLI_DATA_DIR = self._orig["eng_agy"]
        config._CLAUDE_INFO_CACHE.clear()

        env_map = (
            ("HUB_CLAUDE_BIN", "env_bin"),
            ("HUB_REAL_HOME", "env_real_home"),
            ("APPDATA", "env_appdata"),
            ("MOCK_V2_OAUTH_URL", "env_url"),
            ("MOCK_CHUNK_MODE", "env_mode"),
            ("MOCK_EXPECTED_CODE", "env_exp"),
            ("MOCK_CRED_FILENAME", "env_cred"),
            ("MOCK_SNAKE_CREDS", "env_snake"),
        )
        for env_key, orig_key in env_map:
            if self._orig[orig_key] is None:
                os.environ.pop(env_key, None)
            else:
                os.environ[env_key] = self._orig[orig_key]

        _unlink_test_junctions(self.tmp)
        self._tmp.cleanup()
        if self._live_stat is not None:
            self.assertEqual(
                self._live_stat,
                (self._live_db.stat().st_mtime_ns, self._live_db.stat().st_size),
            )

    def _headers(self, user_id: str) -> dict[str, str]:
        import app.auth as auth

        return {"Authorization": f"Bearer {auth.create_user_session_token(user_id=user_id, session_version=1)}"}

    # ------------------------------------------------------------------
    def test_01_extract_oauth_url_v21327_formats(self) -> None:
        import app.claude_engine as ce

        self.assertGreaterEqual(len(V2_LONG_OAUTH_URL), 500)

        # 1. Single-line claude.com URL + prompt
        single = (
            "Browser didn't open? Use the url below to sign in:\n\n"
            f"{V2_LONG_OAUTH_URL}\n\n"
            "Paste code here if prompted > "
        )
        self.assertEqual(ce.extract_oauth_url(single), V2_LONG_OAUTH_URL)

        # 2. Wrapped at 80 columns across 7 lines (with lines lacking '=' and '&')
        chunks_80 = [V2_LONG_OAUTH_URL[i:i + 80] for i in range(0, len(V2_LONG_OAUTH_URL), 80)]
        self.assertGreaterEqual(len(chunks_80), 7)
        self.assertTrue(
            any(("=" not in seg and "&" not in seg) for seg in chunks_80[1:]),
            f"Expected at least one wrapped continuation line without '=' or '&': {chunks_80}",
        )
        wrapped_7 = (
            "Browser didn't open? Use the url below to sign in:\n\n"
            + "\n".join(chunks_80)
            + "\n\nPaste code here if prompted > "
        )
        self.assertEqual(ce.extract_oauth_url(wrapped_7), V2_LONG_OAUTH_URL)

        # 3. Ink TUI CSI cursor moves (\x1b[2B, \x1b[3C, \x1b[10;1H) with NO space before Paste code
        csi_glued = (
            "\x1b[1mBrowser didn't open?\x1b[0m\x1b[2B"
            + "\x1b[36m"
            + "\x1b[0m\n\x1b[36m".join(chunks_80)
            + "\x1b[0m\x1b[2BPaste code here if prompted >"
        )
        self.assertEqual(ce.extract_oauth_url(csi_glued), V2_LONG_OAUTH_URL)

        # Even if raw text had no ANSI and no space before Paste code
        no_space_paste = f"{V2_LONG_OAUTH_URL}Paste code here if prompted >"
        self.assertEqual(ce.extract_oauth_url(no_space_paste), V2_LONG_OAUTH_URL)

        # Horizontal CSI move (\x1b[2C) separates trailing text cleanly
        csi_horiz = f"{V2_LONG_OAUTH_URL}\x1b[2CPaste code here if prompted >"
        self.assertEqual(ce.extract_oauth_url(csi_horiz), V2_LONG_OAUTH_URL)

        # 4. OSC-8 terminal hyperlinks (both BEL \x07 and ST \x1b\\ terminators)
        osc8_bel = (
            f"\x1b]8;;{V2_LONG_OAUTH_URL}\x07Open Claude Login\x1b]8;;\x07\n"
            "Paste code here if prompted > "
        )
        self.assertEqual(ce.extract_oauth_url(osc8_bel), V2_LONG_OAUTH_URL)

        osc8_st = (
            f"\x1b]8;id=auth1;{V2_LONG_OAUTH_URL}\x1b\\Sign in\x1b]8;;\x1b\\\n"
            "Paste code here if prompted > "
        )
        self.assertEqual(ce.extract_oauth_url(osc8_st), V2_LONG_OAUTH_URL)

        # 5. Official subdomains allowed, lookalike domains rejected
        for domain in ("claude.ai", "claude.com", "platform.claude.com", "console.anthropic.com", "auth.anthropic.com"):
            u = f"https://{domain}/oauth/authorize?code=true&state=s1"
            self.assertEqual(ce.extract_oauth_url(f"Login: {u}\n"), u)
        self.assertEqual(ce.extract_oauth_url("https://evil-claude.com/oauth/authorize?state=x"), "")
        self.assertEqual(ce.extract_oauth_url("https://claude.com.evil.org/oauth/authorize?state=x"), "")

    # ------------------------------------------------------------------
    async def test_02_chunked_streaming_oauth_flow_preserves_full_url(self) -> None:
        import app.claude_engine as ce
        import app.database as database

        u = await database.create_user(username="chunk_u", password="pw_1234", display_name="Chunk", max_access_mode="write_files")

        for mode in ("mid_url", "wrapped_lines"):
            with self.subTest(mode=mode):
                os.environ["MOCK_CHUNK_MODE"] = mode
                flow = await ce.start_claude_oauth_flow(u["id"], label=f"Mode {mode}")
                try:
                    self.assertEqual(flow["status"], "waiting_code")
                    self.assertEqual(flow["verification_url"], V2_LONG_OAUTH_URL)
                    self.assertIn("state=st_v21327_full_untrimmed_state_token_9876543210abcdef_end", flow["verification_url"])
                finally:
                    await ce.cancel_claude_oauth_flow(u["id"], flow["flow_id"])

    # ------------------------------------------------------------------
    async def test_03_normalize_code_input_http_endpoint_and_fallback_creds(self) -> None:
        import app.claude_engine as ce
        import app.database as database
        import app.main as main

        # Pure unit checks for normalize_claude_oauth_code_input()
        self.assertEqual(ce.normalize_claude_oauth_code_input("GOODCODE#state"), "GOODCODE#state")
        self.assertEqual(ce.normalize_claude_oauth_code_input("  GOODCODE#state \r\n "), "GOODCODE#state")
        self.assertEqual(
            ce.normalize_claude_oauth_code_input(
                "https://platform.claude.com/oauth/code/callback?code=GOODCODE&state=state"
            ),
            "GOODCODE#state",
        )
        self.assertEqual(
            ce.normalize_claude_oauth_code_input(
                "http://localhost:54545/callback?code=GOODCODE&state=state"
            ),
            "GOODCODE#state",
        )
        self.assertEqual(
            ce.normalize_claude_oauth_code_input("code=GOODCODE&state=state"),
            "GOODCODE#state",
        )
        self.assertEqual(
            ce.normalize_claude_oauth_code_input(
                "https://platform.claude.com/oauth/code/callback?code=ONLYCODE"
            ),
            "ONLYCODE",
        )
        self.assertEqual(
            ce.normalize_claude_oauth_code_input(
                "https://platform.claude.com/oauth/code/callback?code=GOODCODE#fragstate"
            ),
            "GOODCODE#fragstate",
        )

        # Snake_case claudeAiOauth parsing + credentials.json fallback
        parsed_snake = ce.parse_claude_credentials_payload(
            json.dumps({
                "claudeAiOauth": {
                    "access_token": "at_snake",
                    "refresh_token": "rt_snake",
                    "expires_at": 123456,
                    "subscription_type": "max",
                }
            })
        )
        self.assertEqual(parsed_snake["kind"], "oauth")
        self.assertEqual(parsed_snake["token"], "at_snake")
        self.assertEqual(parsed_snake["oauth"]["accessToken"], "at_snake")
        self.assertEqual(parsed_snake["oauth"]["refreshToken"], "rt_snake")

        # HTTP endpoint POST /api/claude/auth/flow/{flow_id}/code for all 4 input formats
        u = await database.create_user(username="oauth_u", password="pw_1234", display_name="OAuth", max_access_mode="write_files")
        client = _MiniAsgiClient(main.app)
        hdrs = self._headers(u["id"])

        cases = [
            ("plain", "GOODCODE#state", ".credentials.json", "0"),
            ("spaced", "  GOODCODE#state \n", ".credentials.json", "0"),
            (
                "platform_url",
                "https://platform.claude.com/oauth/code/callback?code=GOODCODE&state=state",
                "credentials.json",
                "1",
            ),
            (
                "localhost_url",
                "http://localhost:54545/callback?code=GOODCODE&state=state",
                ".credentials.json",
                "0",
            ),
        ]
        for label, submitted, cred_fname, snake_flag in cases:
            with self.subTest(case=label):
                os.environ["MOCK_CRED_FILENAME"] = cred_fname
                os.environ["MOCK_SNAKE_CREDS"] = snake_flag
                r_start = await client.request(
                    "POST",
                    "/api/claude/auth/flow/start",
                    headers=hdrs,
                    json_body={"label": f"Case {label}"},
                )
                self.assertEqual(r_start.status_code, 200, r_start.text)
                flow = r_start.json()
                self.assertEqual(flow["verification_url"], V2_LONG_OAUTH_URL)

                r_code = await client.request(
                    "POST",
                    f"/api/claude/auth/flow/{flow['flow_id']}/code",
                    headers=hdrs,
                    json_body={"code": submitted},
                )
                self.assertEqual(r_code.status_code, 200, r_code.text)
                body = r_code.json()
                self.assertEqual(body["status"], "completed")
                self.assertEqual(body["account"]["email"], "v21327@example.com")

    # ------------------------------------------------------------------
    def test_04_resolve_native_binary_and_pkg_version_without_subprocess(self) -> None:
        import app.config as config

        exe_name = "claude.exe" if config.IS_WINDOWS else "claude"
        fake_node = self.tmp / "fake_node" / ("node.exe" if config.IS_WINDOWS else "node")
        fake_node.parent.mkdir(parents=True, exist_ok=True)
        fake_node.write_text("node", encoding="utf-8")

        os.environ.pop("HUB_CLAUDE_BIN", None)
        os.environ["HUB_REAL_HOME"] = str(self.tmp / "empty_home")
        os.environ["APPDATA"] = str(self.tmp / "empty_appdata")

        # 1. Native v2.1.330 layout: bin/claude.exe + package.json (NO cli.js!)
        pkg_root = config.CLAUDE_TOOLS_DIR / "node_modules" / "@anthropic-ai" / "claude-code"
        native_bin = pkg_root / "bin" / exe_name
        native_bin.parent.mkdir(parents=True, exist_ok=True)
        native_bin.write_bytes(b"MZ_FAKE_NATIVE_CLAUDE_BINARY")
        (pkg_root / "package.json").write_text(
            json.dumps({"name": "@anthropic-ai/claude-code", "version": "2.1.330"}),
            encoding="utf-8",
        )
        shim = config.CLAUDE_TOOLS_DIR / "node_modules" / ".bin" / ("claude.cmd" if config.IS_WINDOWS else "claude")
        shim.parent.mkdir(parents=True, exist_ok=True)
        shim.write_text("@ECHO OFF\r\n", encoding="utf-8")

        with (
            patch.object(config, "_find_node_bin", return_value=str(fake_node)),
            patch.object(subprocess, "run", side_effect=AssertionError("Must not spawn --version when package.json exists")),
        ):
            path, cli_js, source = config._resolve_claude_details()
            self.assertEqual(Path(path).resolve(), native_bin.resolve())
            self.assertEqual(cli_js, "")
            self.assertEqual(source, "local")
            self.assertEqual(config.build_claude_exec_argv(path, "--version"), [path, "--version"])

            config._CLAUDE_INFO_CACHE.clear()
            info = config.get_claude_cli_info(force_refresh=True)
            self.assertTrue(info["installed"])
            self.assertEqual(Path(info["path"]).resolve(), native_bin.resolve())
            self.assertEqual(info["cli_js"], "")
            self.assertEqual(info["version"], "2.1.330")

        # 2. Shim unwrapping also resolves native bin/claude.exe directly
        unwrapped_entry, unwrapped_js = config._unwrap_npm_shim_to_claude_entry(shim)
        self.assertEqual(Path(unwrapped_entry).resolve(), native_bin.resolve())
        self.assertEqual(unwrapped_js, "")

        # 3. Platform-specific package fallback when bin/claude.exe is absent
        native_bin.unlink()
        mach = (platform.machine() or "").strip().lower()
        arch = "arm64" if mach in ("arm64", "aarch64") else "x64"
        os_tag = "win32" if config.IS_WINDOWS else ("darwin" if sys.platform == "darwin" else "linux")
        plat_pkg_name = f"claude-code-{os_tag}-{arch}"
        plat_bin = config.CLAUDE_TOOLS_DIR / "node_modules" / "@anthropic-ai" / plat_pkg_name / exe_name
        plat_bin.parent.mkdir(parents=True, exist_ok=True)
        plat_bin.write_bytes(b"MZ_FAKE_PLATFORM_CLAUDE_BINARY")

        with (
            patch.object(config, "_find_node_bin", return_value=str(fake_node)),
            patch.object(subprocess, "run", side_effect=AssertionError("Must not spawn --version for platform pkg")),
        ):
            path_p, cli_js_p, source_p = config._resolve_claude_details()
            self.assertEqual(Path(path_p).resolve(), plat_bin.resolve())
            self.assertEqual(cli_js_p, "")
            self.assertEqual(source_p, "local")
            config._CLAUDE_INFO_CACHE.clear()
            info_p = config.get_claude_cli_info(force_refresh=True)
            self.assertEqual(info_p["version"], "2.1.330")

        # 4. Legacy cli.js fallback when neither native nor platform binary exists
        shutil.rmtree(plat_bin.parent, ignore_errors=True)
        cli_js_file = pkg_root / "cli.js"
        cli_js_file.write_text("// legacy cli.js\n", encoding="utf-8")
        (pkg_root / "package.json").write_text(
            json.dumps({"name": "@anthropic-ai/claude-code", "version": "2.0.75"}),
            encoding="utf-8",
        )
        with (
            patch.object(config, "_find_node_bin", return_value=str(fake_node)),
            patch.object(subprocess, "run", side_effect=AssertionError("Must not spawn --version for cli.js")),
        ):
            path_j, cli_js_j, source_j = config._resolve_claude_details()
            self.assertEqual(Path(path_j).resolve(), cli_js_file.resolve())
            self.assertEqual(Path(cli_js_j).resolve(), cli_js_file.resolve())
            self.assertEqual(source_j, "local")
            config._CLAUDE_INFO_CACHE.clear()
            info_j = config.get_claude_cli_info(force_refresh=True)
            self.assertEqual(info_j["version"], "2.0.75")

        # 5. Unrelated package.json (wrong name) must be ignored by _read_claude_pkg_version
        unrelated_dir = self.tmp / "unrelated_app"
        (unrelated_dir / "bin").mkdir(parents=True, exist_ok=True)
        unrelated_bin = unrelated_dir / "bin" / exe_name
        unrelated_bin.write_bytes(b"FAKE")
        (unrelated_dir / "package.json").write_text(
            json.dumps({"name": "not-claude-code", "version": "9.9.9"}),
            encoding="utf-8",
        )
        self.assertEqual(config._read_claude_pkg_version(str(unrelated_bin)), "")

        # 6. HUB_CLAUDE_BIN (.py mock) still has top priority
        os.environ["HUB_CLAUDE_BIN"] = str(self.mock_py)
        p_env, js_env, src_env = config._resolve_claude_details()
        self.assertEqual(Path(p_env).resolve(), self.mock_py.resolve())
        self.assertEqual(js_env, "")
        self.assertEqual(src_env, "env")


if __name__ == "__main__":
    unittest.main()
