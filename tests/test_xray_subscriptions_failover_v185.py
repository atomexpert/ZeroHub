import asyncio
import base64
import json
import os
import socket
import sys
import tempfile
import unittest
import urllib.error
import urllib.parse
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, patch

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

LIVE_HUB_DB = ROOT_DIR / "data" / "hub.db"


def _stat_snapshot(p: Path) -> tuple[bool, int, int]:
    if not p.exists():
        return (False, 0, 0)
    st = p.stat()
    return (True, st.st_mtime_ns, st.st_size)


class _MiniAsgiResponse:
    def __init__(self, status_code: int, headers: dict[str, str], body: bytes) -> None:
        self.status_code = status_code
        self.headers = headers
        self.content = body

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self) -> dict[str, Any]:
        return json.loads(self.text)


class _MiniAsgiClient:
    def __init__(self, app: Any, *, client: tuple[str, int] = ("127.0.0.1", 53850)) -> None:
        self._app = app
        self._client = client

    async def request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        headers: dict[str, str] | None = None,
    ) -> _MiniAsgiResponse:
        parsed_url = urllib.parse.urlsplit(path)
        raw_path = parsed_url.path or "/"
        qs = parsed_url.query

        payload = b""
        req_headers: list[tuple[bytes, bytes]] = [(b"host", b"127.0.0.1:8080")]
        if json_body is not None:
            payload = json.dumps(json_body).encode("utf-8")
            req_headers.append((b"content-type", b"application/json"))
            req_headers.append((b"content-length", str(len(payload)).encode("ascii")))
        if headers:
            for k, v in headers.items():
                req_headers.append((k.lower().encode("latin-1"), v.encode("latin-1")))

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": method.upper(),
            "scheme": "http",
            "path": urllib.parse.unquote(raw_path),
            "raw_path": raw_path.encode("ascii", errors="ignore"),
            "query_string": qs.encode("ascii", errors="ignore"),
            "headers": req_headers,
            "client": self._client,
            "server": ("127.0.0.1", 8080),
        }

        sent_body = False
        resp_status = 500
        resp_headers: dict[str, str] = {}
        resp_chunks: list[bytes] = []

        async def _receive() -> dict[str, Any]:
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": payload, "more_body": False}
            await asyncio.sleep(3600)
            return {"type": "http.disconnect"}

        async def _send(message: dict[str, Any]) -> None:
            nonlocal resp_status, resp_headers
            mtype = message.get("type")
            if mtype == "http.response.start":
                resp_status = int(message.get("status", 200))
                resp_headers = {
                    k.decode("latin-1").lower(): v.decode("latin-1")
                    for k, v in (message.get("headers") or [])
                }
            elif mtype == "http.response.body":
                chunk = message.get("body") or b""
                if chunk:
                    resp_chunks.append(chunk)

        await self._app(scope, _receive, _send)
        return _MiniAsgiResponse(resp_status, resp_headers, b"".join(resp_chunks))


# Mock Xray supporting both `version`, single inbound and multi-inbound batch probe configs.
MOCK_XRAY_MULTI_PY = r'''import json
import signal
import socket
import sys
import threading

if len(sys.argv) >= 2 and sys.argv[1] == "version":
    print("Xray 26.2.1 (MockXraySub) Custom")
    sys.exit(0)

assert sys.argv[1:] == ["run", "-c", "stdin:"], f"Unexpected argv: {sys.argv}"
cfg = json.loads(sys.stdin.read())
inbounds = cfg.get("inbounds") or []
assert inbounds, "Expected at least one inbound"

stop_evt = threading.Event()
servers = []


def _handle_client(conn):
    try:
        conn.settimeout(2.0)
        data = conn.recv(4096)
        if data.startswith(b"CONNECT "):
            conn.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
        else:
            conn.sendall(b"HTTP/1.1 204 No Content\r\nContent-Length: 0\r\nConnection: close\r\n\r\n")
    except Exception:
        pass
    finally:
        try:
            conn.close()
        except Exception:
            pass


def _accept_loop(srv):
    srv.settimeout(0.15)
    while not stop_evt.is_set():
        try:
            c, _ = srv.accept()
            threading.Thread(target=_handle_client, args=(c,), daemon=True).start()
        except socket.timeout:
            continue
        except OSError:
            break


for inb in inbounds:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    srv.bind((inb.get("listen", "127.0.0.1"), int(inb["port"])))
    srv.listen(32)
    servers.append(srv)
    threading.Thread(target=_accept_loop, args=(srv,), daemon=True).start()


def _sig_stop(*_a):
    stop_evt.set()
    for s in servers:
        try:
            s.close()
        except Exception:
            pass


signal.signal(signal.SIGTERM, _sig_stop)
signal.signal(signal.SIGINT, _sig_stop)

try:
    while not stop_evt.is_set():
        stop_evt.wait(0.15)
finally:
    for s in servers:
        try:
            s.close()
        except Exception:
            pass
'''


def _make_vmess_uri(host: str, port: int, uid: str, ps: str, net: str = "ws") -> str:
    payload = {
        "v": "2",
        "ps": ps,
        "add": host,
        "port": str(port),
        "id": uid,
        "aid": "0",
        "scy": "auto",
        "net": net,
        "type": "none",
        "host": host,
        "path": "/vm",
        "tls": "tls",
        "sni": host,
    }
    raw = json.dumps(payload, separators=(",", ":")).encode("utf-8")
    return "vmess://" + base64.b64encode(raw).decode("ascii")


def _build_sibnet_b64_payload(
    *,
    raw_host: str = "203.0.113.10",
    raw_port: int = 443,
    raw_uuid: str = "11111111-2222-3333-4444-555555555555",
    xhttp_host: str = "203.0.113.20",
    xhttp_port: int = 8443,
    xhttp_uuid: str = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
    pbk: str = "SUPER_SECRET_PBK_VALUE_123456",
    include_duplicate: bool = False,
) -> str:
    extra_json = urllib.parse.quote(json.dumps({"scMaxEachPostBytes": 1000000, "xPaddingBytes": "100-500"}))
    lines = [
        (
            f"vless://{raw_uuid}@{raw_host}:{raw_port}"
            f"?type=raw&security=reality&pbk={pbk}&fp=chrome&sni=www.google.com&sid=ab12&flow=xtls-rprx-vision"
            f"#%F0%9F%87%A9%F0%9F%87%AA%20DE%20Raw%20Main"
        ),
        (
            f"vless://{xhttp_uuid}@{xhttp_host}:{xhttp_port}"
            f"?type=xhttp&security=reality&pbk={pbk}&fp=chrome&sni=cdn.example.com&path=%2Fxh&mode=auto&extra={extra_json}"
            f"#%F0%9F%87%B3%F0%9F%87%B1%20NL%20XHTTP"
        ),
        _make_vmess_uri("203.0.113.30", 2053, "22222222-3333-4444-5555-666666666666", "🇫🇮 FI VMess"),
        "hy2://secretpass@203.0.113.40:443?sni=hy.example.com#Hy2Node1",
        "hysteria2://secretpass@203.0.113.41:443?sni=hy2.example.com#Hy2Node2",
        "tuic://uuid:pass@203.0.113.42:443#TuicNode1",
    ]
    if include_duplicate:
        lines.append(
            f"vless://{raw_uuid}@203.0.113.11:444"
            f"?type=raw&security=reality&pbk={pbk}&fp=chrome&sni=www.google.com"
            f"#%F0%9F%87%A9%F0%9F%87%AA%20DE%20Raw%20Main"
        )
    return base64.b64encode("\n".join(lines).encode("utf-8")).decode("ascii")


class XraySubscriptionsFailoverV185Tests(unittest.IsolatedAsyncioTestCase):
    _live_db_before: tuple[bool, int, int] = (False, 0, 0)

    @classmethod
    def setUpClass(cls) -> None:
        cls._live_db_before = _stat_snapshot(LIVE_HUB_DB)

    @classmethod
    def tearDownClass(cls) -> None:
        cls._assert_live_db_untouched()

    @classmethod
    def _assert_live_db_untouched(cls) -> None:
        if os.environ.get("HUB_ALLOW_EXTERNAL_LIVE_DB_ACTIVITY") == "1":
            return
        after = _stat_snapshot(LIVE_HUB_DB)
        assert after == cls._live_db_before, (
            f"CRITICAL: Live data/hub.db was touched! before={cls._live_db_before}, after={after}"
        )

    async def asyncSetUp(self) -> None:
        from app import auth, config, database, main, proxy_router, xray_subscriptions

        self.config = config
        self.database = database
        self.auth = auth
        self.proxy_router = proxy_router
        self.xray_subscriptions = xray_subscriptions
        self.main = main

        self._tmp = tempfile.TemporaryDirectory(prefix="agy_hub_xsub_v185_")
        self.tmp_path = Path(self._tmp.name)

        self._orig_paths = {
            "DATA_DIR": config.DATA_DIR,
            "DB_PATH": config.DB_PATH,
            "USERS_DIR": config.USERS_DIR,
            "CLI_HOMES_DIR": config.CLI_HOMES_DIR,
            "XRAY_TOOLS_DIR": config.XRAY_TOOLS_DIR,
            "DB_MOD_PATH": database.DB_PATH,
            "HUB_XRAY_BIN": os.environ.get("HUB_XRAY_BIN"),
        }

        config.DATA_DIR = self.tmp_path / "data"
        config.DB_PATH = config.DATA_DIR / "hub_isolated_v185.db"
        config.USERS_DIR = self.tmp_path / "users"
        config.CLI_HOMES_DIR = config.DATA_DIR / "cli_homes"
        config.XRAY_TOOLS_DIR = config.DATA_DIR / "tools" / "xray"
        config.DATA_DIR.mkdir(parents=True, exist_ok=True)
        config.USERS_DIR.mkdir(parents=True, exist_ok=True)
        config.XRAY_TOOLS_DIR.mkdir(parents=True, exist_ok=True)
        database.DB_PATH = config.DB_PATH

        self.mock_xray = self.tmp_path / "mock_xray_v185.py"
        self.mock_xray.write_text(MOCK_XRAY_MULTI_PY, encoding="utf-8")
        os.environ["HUB_XRAY_BIN"] = str(self.mock_xray)

        await database.close_db_pool()
        await proxy_router.shutdown_all_tunnels()
        xray_subscriptions.clear_node_telemetry()
        xray_subscriptions._SUPERVISOR = None
        await database.init_db()
        await proxy_router.initialize_from_db()

        self._refresh_patch = patch.object(
            main, "_refresh_agy_after_route_change", new=AsyncMock(return_value=None)
        )
        self._refresh_patch.start()

        self.client = _MiniAsgiClient(main.app)
        admin_user = await database.get_user_by_username("admin")
        assert admin_user is not None
        self.admin_token = auth.create_user_session_token(
            admin_user["id"], int(admin_user.get("session_version") or 1)
        )
        self.admin_headers = {"Authorization": f"Bearer {self.admin_token}"}

        dev_user = await database.create_user(
            username="dev_v185",
            password="DevPass123!v185",
            display_name="Dev V185",
            role="user",
            max_access_mode="write_files",
        )
        self.dev_token = auth.create_user_session_token(
            dev_user["id"], int(dev_user.get("session_version") or 1)
        )
        self.dev_headers = {"Authorization": f"Bearer {self.dev_token}"}

    async def asyncTearDown(self) -> None:
        try:
            self._refresh_patch.stop()
        except Exception:
            pass
        for t in list(getattr(self.main, "_TELEMETRY_BG_TASKS", ())):
            if not t.done():
                t.cancel()
        if getattr(self.main, "_TELEMETRY_BG_TASKS", None):
            await asyncio.gather(*list(self.main._TELEMETRY_BG_TASKS), return_exceptions=True)
        try:
            await self.xray_subscriptions.stop_supervisor()
        except Exception:
            pass
        self.xray_subscriptions._SUPERVISOR = None
        self.xray_subscriptions.clear_node_telemetry()
        try:
            await self.proxy_router.shutdown_all_tunnels()
        except Exception:
            pass
        try:
            await self.database.close_db_pool()
        except Exception:
            pass

        self.config.DATA_DIR = self._orig_paths["DATA_DIR"]
        self.config.DB_PATH = self._orig_paths["DB_PATH"]
        self.config.USERS_DIR = self._orig_paths["USERS_DIR"]
        self.config.CLI_HOMES_DIR = self._orig_paths["CLI_HOMES_DIR"]
        self.config.XRAY_TOOLS_DIR = self._orig_paths["XRAY_TOOLS_DIR"]
        self.database.DB_PATH = self._orig_paths["DB_MOD_PATH"]
        if self._orig_paths["HUB_XRAY_BIN"] is None:
            os.environ.pop("HUB_XRAY_BIN", None)
        else:
            os.environ["HUB_XRAY_BIN"] = self._orig_paths["HUB_XRAY_BIN"]

        self._tmp.cleanup()
        self._assert_live_db_untouched()

    async def test_01_sibnet_parser_raw_xhttp_extra_headers_and_skips(self) -> None:
        b64_body = _build_sibnet_b64_payload(include_duplicate=True)
        title_b64 = "base64:" + base64.b64encode("Sibnet Премиум".encode("utf-8")).decode("ascii")
        headers = {
            "Profile-Title": title_b64,
            "Subscription-Userinfo": "upload=1048576; download=2097152; total=107374182400; expire=1893456000",
        }
        parsed = self.xray_subscriptions.parse_subscription_content(
            b64_body, sub_id="sub_sib01", headers=headers
        )

        self.assertEqual(parsed["supported_count"], 4)
        self.assertEqual(parsed["skipped_count"], 3)
        self.assertIn("Hysteria2: 2", parsed["skipped_summary"])
        self.assertIn("TUIC: 1", parsed["skipped_summary"])
        self.assertEqual(parsed["profile_title"], "Sibnet Премиум")
        self.assertEqual(
            parsed["userinfo"],
            {"upload": 1048576, "download": 2097152, "total": 107374182400, "expire": 1893456000},
        )

        # Verify Xray v26 raw -> tcp and xhttp extra JSON dict
        raw_node = parsed["nodes"][0]
        xhttp_node = parsed["nodes"][1]
        dup_node = parsed["nodes"][3]

        self.assertEqual(raw_node["transport"], "tcp")
        self.assertEqual(xhttp_node["transport"], "xhttp")
        self.assertTrue(raw_node["node_key"].startswith("sub_sib01::"))
        self.assertEqual(dup_node["node_key"], f"{raw_node['node_key']}#2")

        p_raw = self.proxy_router.parse_proxy_spec(raw_node["raw_spec"])
        self.assertEqual(p_raw.xray_outbound["streamSettings"]["network"], "tcp")
        self.assertEqual(p_raw.xray_outbound["streamSettings"]["security"], "reality")

        p_xh = self.proxy_router.parse_proxy_spec(xhttp_node["raw_spec"])
        self.assertEqual(p_xh.xray_outbound["streamSettings"]["network"], "xhttp")
        self.assertEqual(
            p_xh.xray_outbound["streamSettings"]["xhttpSettings"]["extra"],
            {"scMaxEachPostBytes": 1000000, "xPaddingBytes": "100-500"},
        )

    async def test_02_priority_keys_survive_provider_ip_port_uuid_rotation(self) -> None:
        v1_body = _build_sibnet_b64_payload(
            raw_host="203.0.113.10",
            raw_port=443,
            raw_uuid="11111111-2222-3333-4444-555555555555",
            xhttp_host="203.0.113.20",
            xhttp_port=8443,
            xhttp_uuid="aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee",
        )
        v2_body = _build_sibnet_b64_payload(
            raw_host="198.51.100.77",
            raw_port=2096,
            raw_uuid="99999999-8888-7777-6666-555555555555",
            xhttp_host="198.51.100.88",
            xhttp_port=9443,
            xhttp_uuid="ffffffff-eeee-dddd-cccc-bbbbbbbbbbbb",
        )
        with patch.object(
            self.xray_subscriptions,
            "fetch_subscription_payload",
            new=AsyncMock(return_value={"body": v1_body, "headers": {}, "via": "direct"}),
        ):
            sub = await self.xray_subscriptions.add_subscription_from_url(
                "https://sibnet.example/sub/token1", title="Sibnet"
            )

        sub_id = sub["id"]
        before = await self.database.get_xray_subscription(sub_id, include_decrypted_nodes=True)
        assert before is not None
        nk_de = before["nodes"][0]["node_key"]
        nk_nl = before["nodes"][1]["node_key"]
        old_hash_nl = before["nodes"][1]["config_hash"]

        await self.database.save_xray_subscription_policy(priority_keys=[nk_nl, nk_de])

        with patch.object(
            self.xray_subscriptions,
            "fetch_subscription_payload",
            new=AsyncMock(return_value={"body": v2_body, "headers": {}, "via": "active_xray"}),
        ):
            sync_res = await self.xray_subscriptions.sync_single_subscription(sub_id)
        self.assertTrue(sync_res["ok"])

        after = await self.database.get_xray_subscription(sub_id, include_decrypted_nodes=True)
        assert after is not None
        after_keys = [n["node_key"] for n in after["nodes"]]
        self.assertEqual(after_keys[0], nk_de)
        self.assertEqual(after_keys[1], nk_nl)
        self.assertNotEqual(after["nodes"][1]["config_hash"], old_hash_nl)

        pol = await self.database.get_xray_subscription_policy()
        self.assertEqual(pol["priority_keys"], [nk_nl, nk_de])

    async def test_03_two_contour_download_fallback_and_cache_preservation(self) -> None:
        calls: list[tuple[Optional[str], float]] = []
        good_body = _build_sibnet_b64_payload()

        def fake_dl(url: str, *, proxy_url: Any, timeout_sec: float):
            calls.append((proxy_url, timeout_sec))
            if proxy_url is not None:
                raise urllib.error.URLError("active xray tunnel timeout")
            return good_body, {"profile-title": "DirectFallback"}

        with (
            patch.object(self.xray_subscriptions, "_download_subscription_once_sync", side_effect=fake_dl),
            patch.object(self.config, "detect_system_proxy", return_value=None),
        ):
            res = await self.xray_subscriptions.fetch_subscription_payload(
                "https://sibnet.example/sub/secret123",
                active_proxy_url="http://127.0.0.1:10808",
            )
        self.assertEqual(res["via"], "direct")
        self.assertEqual(len(calls), 2)
        self.assertEqual(calls[0][0], "http://127.0.0.1:10808")
        self.assertIsNone(calls[1][0])

        # Non-HTTP redirect must be rejected
        redir = self.xray_subscriptions._SafeHttpRedirectHandler()
        dummy_req = type("R", (), {"full_url": "https://sibnet.example/sub"})()
        with self.assertRaises(urllib.error.URLError):
            redir.redirect_request(dummy_req, None, 302, "Found", {}, "file:///etc/passwd")

        # Cache preservation on HTTP 502 and on 0-supported response
        with patch.object(
            self.xray_subscriptions,
            "fetch_subscription_payload",
            new=AsyncMock(return_value={"body": good_body, "headers": {}, "via": "direct"}),
        ):
            sub = await self.xray_subscriptions.add_subscription_from_url(
                "https://sibnet.example/sub/cache_guard", title="CacheGuard"
            )
        sid = sub["id"]
        self.assertEqual(sub["supported_count"], 3)

        # Case A: 502 error
        with patch.object(
            self.xray_subscriptions,
            "fetch_subscription_payload",
            new=AsyncMock(side_effect=RuntimeError("HTTP 502 Bad Gateway")),
        ):
            r502 = await self.xray_subscriptions.sync_single_subscription(sid)
        self.assertFalse(r502["ok"])
        self.assertTrue(r502["preserved_cache"])
        cached_a = await self.database.get_xray_subscription(sid, include_decrypted_nodes=True)
        assert cached_a is not None
        self.assertEqual(cached_a["supported_count"], 3)
        self.assertEqual(len(cached_a["nodes"]), 3)
        self.assertIn("502", cached_a["last_error"])

        # Case B: 0 supported nodes (only Hysteria2)
        only_hy2 = base64.b64encode(b"hy2://pw@203.0.113.50:443#OnlyHy2").decode("ascii")
        with patch.object(
            self.xray_subscriptions,
            "fetch_subscription_payload",
            new=AsyncMock(return_value={"body": only_hy2, "headers": {}, "via": "direct"}),
        ):
            r0 = await self.xray_subscriptions.sync_single_subscription(sid)
        self.assertFalse(r0["ok"])
        self.assertTrue(r0["preserved_cache"])
        cached_b = await self.database.get_xray_subscription(sid, include_decrypted_nodes=True)
        assert cached_b is not None
        self.assertEqual(cached_b["supported_count"], 3)
        self.assertEqual(len(cached_b["nodes"]), 3)
        self.assertIn("0 поддерживаемых", cached_b["last_error"])

    async def test_04_cold_start_from_last_good_spec_without_wan_and_stable_port(self) -> None:
        good_body = _build_sibnet_b64_payload()
        with patch.object(
            self.xray_subscriptions,
            "fetch_subscription_payload",
            new=AsyncMock(return_value={"body": good_body, "headers": {}, "via": "direct"}),
        ):
            sub = await self.xray_subscriptions.add_subscription_from_url(
                "https://sibnet.example/sub/cold", title="ColdStart"
            )
        full_sub = await self.database.get_xray_subscription(sub["id"], include_decrypted_nodes=True)
        assert full_sub is not None
        node0 = full_sub["nodes"][0]
        node1 = full_sub["nodes"][1]

        # Priority is [node0, node1], but last_good_node is node1 (last working before power cut)
        await self.database.save_xray_subscription_policy(
            priority_keys=[node0["node_key"], node1["node_key"]],
            last_good_node_key=node1["node_key"],
            last_good_label=node1["safe_label"],
            last_good_raw_spec=node1["raw_spec"],
        )
        await self.database.save_global_proxy_settings(mode="subscription")
        await self.proxy_router.shutdown_all_tunnels()

        # Simulate router offline: DNS resolution fails completely
        with patch.object(socket, "getaddrinfo", side_effect=socket.gaierror("WAN offline")):
            await self.proxy_router.initialize_from_db()

        rt = self.proxy_router.get_global_subscription_runtime_state()
        self.assertEqual(rt["mode"], "subscription")
        self.assertTrue(rt["tunnel_alive"])
        self.assertEqual(rt["active_node_key"], node1["node_key"])
        first_port = int(rt["local_port"])
        self.assertGreater(first_port, 0)
        self.assertEqual(self.proxy_router.resolve_global_proxy_sync(), f"http://127.0.0.1:{first_port}")

        # Atomic switch to node0 must keep the EXACT SAME stable loopback port
        sw = await self.proxy_router.switch_global_subscription_tunnel(
            node0["raw_spec"],
            node_key=node0["node_key"],
            safe_label=node0["safe_label"],
        )
        self.assertEqual(int(sw["local_port"]), first_port)
        self.assertEqual(sw["proxy_url"], f"http://127.0.0.1:{first_port}")

    async def test_05_supervisor_wan_gate_failover_failback_and_all_down(self) -> None:
        good_body = _build_sibnet_b64_payload()
        with patch.object(
            self.xray_subscriptions,
            "fetch_subscription_payload",
            new=AsyncMock(return_value={"body": good_body, "headers": {}, "via": "direct"}),
        ):
            sub = await self.xray_subscriptions.add_subscription_from_url(
                "https://sibnet.example/sub/sup", title="SupTest"
            )
        full_sub = await self.database.get_xray_subscription(sub["id"], include_decrypted_nodes=True)
        assert full_sub is not None
        n1, n2, n3 = full_sub["nodes"][0], full_sub["nodes"][1], full_sub["nodes"][2]
        nk1, nk2, nk3 = n1["node_key"], n2["node_key"], n3["node_key"]

        # Priority order: #1 = nk1, #2 = nk2; nk3 is non-priority
        await self.database.save_xray_subscription_policy(
            priority_keys=[nk1, nk2],
            auto_failback=True,
            check_interval_sec=60,
            sync_interval_hours=0,
            all_down_retry_sec=180,
            last_good_node_key=nk1,
            last_good_label=n1["safe_label"],
            last_good_raw_spec=n1["raw_spec"],
        )
        await self.database.save_global_proxy_settings(mode="subscription")
        await self.proxy_router.reload_routes_from_db(warm_active_tunnels=True)
        self.assertEqual(self.proxy_router.get_global_subscription_runtime_state()["active_node_key"], nk1)

        gen_active = False
        route_changes = 0

        async def _on_changed() -> None:
            nonlocal route_changes
            route_changes += 1

        sup = self.xray_subscriptions.SubscriptionSupervisor(
            has_active_generations=lambda: gen_active,
            on_route_changed=_on_changed,
            retry_delay_sec=0.0,
            failback_interval_sec=0.0,
        )

        # (A) WAN offline -> waiting_wan, zero switches, zero syncs, tunnel stays untouched on nk1
        sync_spy = AsyncMock()
        with (
            patch.object(self.xray_subscriptions, "check_direct_wan_async", new=AsyncMock(return_value=False)),
            patch.object(self.xray_subscriptions, "sync_single_subscription", new=sync_spy),
        ):
            r_wan = await sup.run_health_check_cycle()
        self.assertEqual(r_wan["action"], "waiting_wan")
        self.assertEqual(sup.state, "waiting_wan")
        self.assertIn("Ожидание интернета", sup.status_text)
        self.assertEqual(self.proxy_router.get_global_subscription_runtime_state()["active_node_key"], nk1)
        self.assertTrue(self.proxy_router.get_global_subscription_runtime_state()["tunnel_alive"])
        sync_spy.assert_not_awaited()

        # (B) Active node nk1 fails 3 checks with WAN online -> batch probe -> failover to priority #2 (nk2)
        ping_calls = 0

        async def _fail_single(_url: str, **_kw):
            nonlocal ping_calls
            ping_calls += 1
            return {"ok": False, "latency_ms": None, "checked_at": "2026-11-28T00:00:00Z", "error": "timeout"}

        batch_prio_res = {
            nk1: {"ok": False, "latency_ms": None, "checked_at": "2026-11-28T00:00:00Z", "error": "down"},
            nk2: {"ok": True, "latency_ms": 180, "checked_at": "2026-11-28T00:00:00Z", "error": ""},
            nk3: {"ok": True, "latency_ms": 40, "checked_at": "2026-11-28T00:00:00Z", "error": ""},
        }
        with (
            patch.object(self.xray_subscriptions, "check_direct_wan_async", new=AsyncMock(return_value=True)),
            patch.object(self.xray_subscriptions, "probe_single_proxy_url_async", side_effect=_fail_single),
            patch.object(
                self.xray_subscriptions,
                "probe_subscription_nodes_batch",
                new=AsyncMock(return_value=batch_prio_res),
            ),
        ):
            r_fo = await sup.run_health_check_cycle()
        self.assertEqual(ping_calls, 3)  # 1 initial + 2 retries
        self.assertEqual(r_fo["action"], "switched")
        self.assertEqual(r_fo["node_key"], nk2)  # priority #2 beats faster non-priority nk3
        self.assertEqual(self.proxy_router.get_global_subscription_runtime_state()["active_node_key"], nk2)
        pol_after = await self.database.get_xray_subscription_policy()
        self.assertEqual(pol_after["last_good_node_key"], nk2)

        # (C) Auto-failback to #1 (nk1): blocked while generation is active, succeeds once idle
        gen_active = True
        fb_batch_alive = {
            nk1: {"ok": True, "latency_ms": 65, "checked_at": "2026-11-28T00:15:00Z", "error": ""},
        }
        with patch.object(
            self.xray_subscriptions,
            "probe_subscription_nodes_batch",
            new=AsyncMock(return_value=fb_batch_alive),
        ) as m_fb_probe:
            r_blk = await sup.run_failback_check_cycle(force=True)
        self.assertEqual(r_blk["action"], "blocked_active_generation")
        m_fb_probe.assert_not_awaited()
        self.assertEqual(self.proxy_router.get_global_subscription_runtime_state()["active_node_key"], nk2)

        gen_active = False
        with patch.object(
            self.xray_subscriptions,
            "probe_subscription_nodes_batch",
            new=AsyncMock(return_value=fb_batch_alive),
        ) as m_fb_probe2:
            r_fb = await sup.run_failback_check_cycle(force=True)
        self.assertEqual(r_fb["action"], "failed_back")
        self.assertEqual(r_fb["node_key"], nk1)
        # Must probe ONLY higher-priority candidates (nk1)
        probed_nodes = m_fb_probe2.call_args.args[0]
        self.assertEqual([n["node_key"] for n in probed_nodes], [nk1])
        self.assertEqual(self.proxy_router.get_global_subscription_runtime_state()["active_node_key"], nk1)

        # (D) When all priority nodes (nk1, nk2) are dead -> pick non-priority live node with min latency (nk3)
        batch_min_lat = {
            nk1: {"ok": False, "latency_ms": None, "checked_at": "2026-11-28T00:20:00Z", "error": "down"},
            nk2: {"ok": False, "latency_ms": None, "checked_at": "2026-11-28T00:20:00Z", "error": "down"},
            nk3: {"ok": True, "latency_ms": 52, "checked_at": "2026-11-28T00:20:00Z", "error": ""},
        }
        with (
            patch.object(self.xray_subscriptions, "check_direct_wan_async", new=AsyncMock(return_value=True)),
            patch.object(
                self.xray_subscriptions,
                "probe_single_proxy_url_async",
                new=AsyncMock(return_value={"ok": False, "latency_ms": None, "checked_at": "", "error": "down"}),
            ),
            patch.object(
                self.xray_subscriptions,
                "probe_subscription_nodes_batch",
                new=AsyncMock(return_value=batch_min_lat),
            ),
        ):
            r_min = await sup.run_health_check_cycle()
        self.assertEqual(r_min["node_key"], nk3)
        self.assertEqual(self.proxy_router.get_global_subscription_runtime_state()["active_node_key"], nk3)

        # (E) All-down emergency cycle: 0 live -> force-refresh subscriptions (skip_active_tunnel=True) -> recover or stay all_down
        all_dead = {
            nk1: {"ok": False, "latency_ms": None, "checked_at": "", "error": "down"},
            nk2: {"ok": False, "latency_ms": None, "checked_at": "", "error": "down"},
            nk3: {"ok": False, "latency_ms": None, "checked_at": "", "error": "down"},
        }
        after_sync_live = {
            nk1: {"ok": True, "latency_ms": 77, "checked_at": "", "error": ""},
            nk2: {"ok": False, "latency_ms": None, "checked_at": "", "error": "down"},
            nk3: {"ok": False, "latency_ms": None, "checked_at": "", "error": "down"},
        }
        sync_all_mock = AsyncMock(return_value=[{"ok": True}])
        with (
            patch.object(self.xray_subscriptions, "check_direct_wan_async", new=AsyncMock(return_value=True)),
            patch.object(
                self.xray_subscriptions,
                "probe_single_proxy_url_async",
                new=AsyncMock(return_value={"ok": False, "latency_ms": None, "checked_at": "", "error": "down"}),
            ),
            patch.object(
                self.xray_subscriptions,
                "probe_subscription_nodes_batch",
                new=AsyncMock(side_effect=[all_dead, after_sync_live]),
            ),
            patch.object(self.xray_subscriptions, "sync_enabled_subscriptions", new=sync_all_mock),
        ):
            r_rec = await sup.run_health_check_cycle()
        sync_all_mock.assert_awaited_once_with(skip_active_tunnel=True)
        self.assertTrue(r_rec["recovered"])
        self.assertEqual(sup.state, "ok")
        self.assertEqual(self.proxy_router.get_global_subscription_runtime_state()["active_node_key"], nk1)

        # Still 0 live after emergency sync -> stays in all_down
        sync_all_mock2 = AsyncMock(return_value=[{"ok": False}])
        with (
            patch.object(self.xray_subscriptions, "check_direct_wan_async", new=AsyncMock(return_value=True)),
            patch.object(
                self.xray_subscriptions,
                "probe_single_proxy_url_async",
                new=AsyncMock(return_value={"ok": False, "latency_ms": None, "checked_at": "", "error": "down"}),
            ),
            patch.object(
                self.xray_subscriptions,
                "probe_subscription_nodes_batch",
                new=AsyncMock(side_effect=[all_dead, all_dead]),
            ),
            patch.object(self.xray_subscriptions, "sync_enabled_subscriptions", new=sync_all_mock2),
        ):
            r_down = await sup.run_health_check_cycle()
        self.assertFalse(r_down["recovered"])
        self.assertEqual(sup.state, "all_down")
        self.assertGreater(route_changes, 0)

    async def test_06_api_rbac_zero_secret_leak_single_proxy_preserve_and_batch_xray(self) -> None:
        secret_url = "https://sub.sibnet.test/api/v1/SECRET_TOKEN_XYZ987?key=TOPSECRET"
        secret_uuid = "11111111-2222-3333-4444-555555555555"
        secret_pbk = "SUPER_SECRET_PBK_VALUE_123456"
        good_body = _build_sibnet_b64_payload(raw_uuid=secret_uuid, pbk=secret_pbk)

        # 1) Save single custom proxy, switch to subscription, verify single custom proxy is preserved
        single_uri = "socks5://user1:pass1@203.0.113.99:1080#MySingle"
        r_save_custom = await self.client.request(
            "PUT",
            "/api/admin/proxy",
            json_body={"mode": "custom", "proxy_spec": single_uri},
            headers=self.admin_headers,
        )
        self.assertEqual(r_save_custom.status_code, 200)
        self.assertTrue(r_save_custom.json()["proxy_settings"]["has_custom_spec"])

        r_save_sub_mode = await self.client.request(
            "PUT",
            "/api/admin/proxy",
            json_body={"mode": "subscription", "proxy_spec": ""},
            headers=self.admin_headers,
        )
        self.assertEqual(r_save_sub_mode.status_code, 200)
        self.assertEqual(r_save_sub_mode.json()["proxy_settings"]["mode"], "subscription")
        self.assertTrue(r_save_sub_mode.json()["proxy_settings"]["has_custom_spec"])

        # Switch back to custom with blank proxy_spec -> succeeds without re-entering single URI!
        r_back_custom = await self.client.request(
            "PUT",
            "/api/admin/proxy",
            json_body={"mode": "custom", "proxy_spec": ""},
            headers=self.admin_headers,
        )
        self.assertEqual(r_back_custom.status_code, 200)
        self.assertEqual(r_back_custom.json()["proxy_settings"]["mode"], "custom")

        # 2) Creating subscription with only Hysteria2 returns 400 mentioning Hysteria2
        hy2_only = base64.b64encode(b"hy2://pw@203.0.113.50:443#OnlyHy2").decode("ascii")
        with patch.object(
            self.xray_subscriptions,
            "fetch_subscription_payload",
            new=AsyncMock(return_value={"body": hy2_only, "headers": {}, "via": "direct"}),
        ):
            r_hy2 = await self.client.request(
                "POST",
                "/api/admin/proxy/subscriptions",
                json_body={"url": "https://hy2.example/sub", "title": "Hy2Only"},
                headers=self.admin_headers,
            )
        self.assertEqual(r_hy2.status_code, 400)
        self.assertIn("Hysteria2", r_hy2.text)

        # 3) Create real subscription via API + switch mode back to subscription
        with patch.object(
            self.xray_subscriptions,
            "fetch_subscription_payload",
            new=AsyncMock(return_value={"body": good_body, "headers": {}, "via": "direct"}),
        ):
            r_add = await self.client.request(
                "POST",
                "/api/admin/proxy/subscriptions",
                json_body={"url": secret_url, "title": "Sibnet Main"},
                headers=self.admin_headers,
            )
        self.assertEqual(r_add.status_code, 200)
        sub_id = r_add.json()["subscription"]["id"]

        r_sub_on = await self.client.request(
            "PUT",
            "/api/admin/proxy",
            json_body={"mode": "subscription"},
            headers=self.admin_headers,
        )
        self.assertEqual(r_sub_on.status_code, 200)

        # 4) Run real multi-inbound batch Xray ping against mock_xray_v185.py (mocking only HTTP endpoint URL to plain HTTP)
        with patch.object(
            self.xray_subscriptions,
            "_PROXY_PING_ENDPOINTS",
            ("http://probe.invalid/generate_204",),
        ):
            r_ping = await self.client.request(
                "POST",
                "/api/admin/proxy/subscriptions/ping",
                headers=self.admin_headers,
            )
        self.assertEqual(r_ping.status_code, 200)
        self.assertEqual(r_ping.json()["ping_count"], 3)
        self.assertEqual(r_ping.json()["alive_count"], 3)

        # 5) Check admin /api/proxy/status: has subscriptions_data & ZERO secret leaks
        r_status_adm = await self.client.request("GET", "/api/proxy/status", headers=self.admin_headers)
        self.assertEqual(r_status_adm.status_code, 200)
        raw_adm_txt = r_status_adm.text
        adm_json = r_status_adm.json()
        self.assertIn("subscriptions_data", adm_json)
        sdata = adm_json["subscriptions_data"]
        self.assertEqual(len(sdata["subscriptions"]), 1)
        self.assertEqual(sdata["subscriptions"][0]["url_masked"], "https://sub.sibnet.test/•••")
        self.assertEqual(len(sdata["nodes"]), 3)
        self.assertTrue(any(n["is_active"] for n in sdata["nodes"]))
        self.assertEqual(sdata["nodes"][0]["priority_rank"], 1)

        for forbidden in (
            "SECRET_TOKEN_XYZ987",
            "TOPSECRET",
            secret_uuid,
            secret_pbk,
            "vless://",
            "vmess://",
            '"raw_spec"',
            '"url_encrypted"',
            '"nodes_encrypted"',
            '"last_good_spec"',
            '"last_good_spec_encrypted"',
        ):
            self.assertNotIn(forbidden, raw_adm_txt, f"Secret/internal field leaked: {forbidden}")

        # 6) Check policy update with activate_node_key
        second_nk = sdata["nodes"][1]["node_key"]
        r_pol = await self.client.request(
            "PUT",
            "/api/admin/proxy/subscriptions/policy",
            json_body={
                "priority_keys": [second_nk, sdata["nodes"][0]["node_key"]],
                "auto_failback": False,
                "check_interval_sec": 45,
                "sync_interval_hours": 12,
                "all_down_retry_sec": 120,
                "activate_node_key": second_nk,
            },
            headers=self.admin_headers,
        )
        self.assertEqual(r_pol.status_code, 200)
        self.assertEqual(r_pol.json()["activated"]["node_key"], second_nk)
        self.assertEqual(r_pol.json()["policy"]["check_interval_sec"], 45)
        self.assertFalse(r_pol.json()["policy"]["auto_failback"])

        # 7) Non-admin RBAC checks
        r_status_dev = await self.client.request("GET", "/api/proxy/status", headers=self.dev_headers)
        self.assertEqual(r_status_dev.status_code, 200)
        self.assertNotIn("subscriptions_data", r_status_dev.json())

        for method, path, body in (
            ("POST", "/api/admin/proxy/subscriptions", {"url": "https://x.test/sub"}),
            ("PATCH", f"/api/admin/proxy/subscriptions/{sub_id}", {"enabled": False}),
            ("DELETE", f"/api/admin/proxy/subscriptions/{sub_id}", None),
            ("POST", "/api/admin/proxy/subscriptions/sync", {}),
            ("POST", "/api/admin/proxy/subscriptions/ping", None),
            ("PUT", "/api/admin/proxy/subscriptions/policy", {"auto_failback": True}),
        ):
            r_forb = await self.client.request(method, path, json_body=body, headers=self.dev_headers)
            self.assertEqual(r_forb.status_code, 403, f"Expected 403 for developer on {method} {path}")

        # 8) Delete subscription cleans priority_keys
        r_del = await self.client.request(
            "DELETE",
            f"/api/admin/proxy/subscriptions/{sub_id}",
            headers=self.admin_headers,
        )
        self.assertEqual(r_del.status_code, 200)
        pol_clean = await self.database.get_xray_subscription_policy()
        self.assertEqual(pol_clean["priority_keys"], [])


if __name__ == "__main__":
    unittest.main()
