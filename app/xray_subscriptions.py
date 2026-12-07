from __future__ import annotations

import asyncio
import base64
import copy
import json
import logging
import os
import re
import secrets
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Awaitable, Callable, Optional

from . import config, database, proxy_router

logger = logging.getLogger("agy_hub.xray_subscriptions")

# ---------------------------------------------------------------------------
# Constants & Protocol Maps
# ---------------------------------------------------------------------------

SUPPORTED_SCHEMES = frozenset(
    {"vless", "vmess", "trojan", "ss", "socks5", "socks5h", "socks", "http", "https"}
)

UNSUPPORTED_PROTOCOL_LABELS: dict[str, str] = {
    "hy2": "Hysteria2",
    "hysteria2": "Hysteria2",
    "hysteria": "Hysteria2",
    "tuic": "TUIC",
    "wireguard": "WireGuard",
    "wg": "WireGuard",
    "ssr": "SSR",
    "anytls": "AnyTLS",
    "mieru": "Mieru",
}

_MAX_SUBSCRIPTION_BYTES = 4 * 1024 * 1024  # 4 MiB safety limit
_SUBSCRIPTION_USER_AGENT = "v2rayN/7.10 ZeroHub/1.0"

_WAN_TCP_TARGETS: tuple[tuple[str, int], ...] = (
    ("77.88.8.8", 443),
    ("1.1.1.1", 443),
)
_WAN_HTTP_TARGETS: tuple[str, ...] = (
    "http://connectivitycheck.gstatic.com/generate_204",
    "https://ya.ru",
)
_PROXY_PING_ENDPOINTS: tuple[str, ...] = (
    "https://cp.cloudflare.com/generate_204",
    "https://connectivitycheck.gstatic.com/generate_204",
)

_SCHEME_LINE_RE = re.compile(r"^([A-Za-z][A-Za-z0-9+.-]{0,24})://")
_BASE64_ONLY_RE = re.compile(r"^[A-Za-z0-9+/=_\-\s]+$")
_SLUG_NON_WORD_RE = re.compile(r"[^\w]+", flags=re.UNICODE)

# Live in-memory telemetry: node_key -> {ok, latency_ms, checked_at, error}
_NODE_TELEMETRY: dict[str, dict[str, Any]] = {}


def get_node_telemetry_snapshot() -> dict[str, dict[str, Any]]:
    return {k: dict(v) for k, v in _NODE_TELEMETRY.items()}


def clear_node_telemetry() -> None:
    _NODE_TELEMETRY.clear()


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_iso_dt(raw: str) -> Optional[datetime]:
    txt = str(raw or "").strip()
    if not txt:
        return None
    try:
        if txt.endswith("Z"):
            txt = txt[:-1] + "+00:00"
        dt = datetime.fromisoformat(txt)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt
    except Exception:
        return None


# ---------------------------------------------------------------------------
# 1. Subscription Content & Metadata Parser
# ---------------------------------------------------------------------------


def _decode_b64_text_loose(raw_b64: str) -> Optional[str]:
    compact = re.sub(r"\s+", "", str(raw_b64 or ""))
    if not compact:
        return None
    pad = (-len(compact)) % 4
    padded = compact + ("=" * pad)
    for decoder in (base64.urlsafe_b64decode, base64.b64decode):
        try:
            data = decoder(padded.encode("ascii"))
            return data.decode("utf-8", errors="replace")
        except Exception:
            continue
    return None


def decode_profile_title_header(raw_val: str) -> str:
    txt = str(raw_val or "").strip()
    if not txt:
        return ""
    if txt.lower().startswith("base64:"):
        dec = _decode_b64_text_loose(txt.split(":", 1)[1].strip())
        if dec:
            txt = dec.strip()
    else:
        try:
            txt = urllib.parse.unquote(txt).strip()
        except Exception:
            pass
    txt = re.sub(r"[\x00-\x1f\x7f]+", " ", txt).strip()
    return txt[:160]


def parse_subscription_userinfo_header(raw_val: str) -> dict[str, int]:
    txt = str(raw_val or "").strip()
    if not txt:
        return {}
    out: dict[str, int] = {}
    for part in txt.split(";"):
        piece = part.strip()
        if "=" not in piece:
            continue
        k, v = piece.split("=", 1)
        key = k.strip().lower()
        if key not in ("upload", "download", "total", "expire"):
            continue
        try:
            out[key] = max(0, int(float(v.strip())))
        except (TypeError, ValueError):
            continue
    return out


def _normalize_remark_slug(raw_remark: str, *, fallback_proto: str, fallback_host: str, fallback_port: int) -> str:
    txt = urllib.parse.unquote(str(raw_remark or "")).strip()
    txt = re.sub(r"[\x00-\x1f\x7f]+", " ", txt).strip()
    slug = _SLUG_NON_WORD_RE.sub("-", txt).strip("-_").lower()
    slug = re.sub(r"-{2,}", "-", slug)
    if slug:
        return slug[:96]
    return f"{fallback_proto.lower()}:{fallback_host.lower()}:{int(fallback_port)}"


def _clean_display_remark(raw_remark: str, fallback: str) -> str:
    txt = urllib.parse.unquote(str(raw_remark or "")).strip()
    txt = re.sub(r"[\x00-\x1f\x7f]+", " ", txt).strip()
    txt = proxy_router._UUID_LIKE_RE.sub("", txt)
    txt = proxy_router._LONG_TOKEN_RE.sub("", txt)
    txt = re.sub(r"\s{2,}", " ", txt).strip()
    return (txt[:80] if txt else fallback[:80]).strip()


def _maybe_decode_subscription_body(raw_text: str) -> str:
    text = str(raw_text or "").lstrip("\ufeff").strip()
    if not text:
        return ""
    if "://" in text:
        return text
    if _BASE64_ONLY_RE.match(text):
        dec = _decode_b64_text_loose(text)
        if dec and "://" in dec:
            return dec.lstrip("\ufeff")
    return text


def parse_subscription_content(
    raw_text: str,
    *,
    sub_id: str,
    headers: Optional[dict[str, str]] = None,
) -> dict[str, Any]:
    """Parse Base64 or plain-line Xray subscription payload.

    - Keeps supported Xray/SOCKS/HTTP nodes with stable `node_key = f"{sub_id}::{slug}"`
      (plus `#2`, `#3` suffix for duplicate names inside the same subscription).
    - Aggregates unsupported protocols (Hysteria2, TUIC, WireGuard, etc.) without failing.
    - Extracts `profile-title` (including `base64:...`) and `subscription-userinfo`.
    """
    clean_sid = str(sub_id or "").strip() or "sub"
    hdr_lower = {str(k).strip().lower(): str(v).strip() for k, v in (headers or {}).items() if k}

    decoded_text = _maybe_decode_subscription_body(raw_text)
    comment_title = ""
    comment_userinfo = ""

    nodes: list[dict[str, Any]] = []
    skipped_by_label: dict[str, int] = {}
    skipped_count = 0
    slug_counts: dict[str, int] = {}

    for raw_line in decoded_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#"):
            low_c = line.lstrip("#").strip()
            if low_c.lower().startswith("profile-title:") and not comment_title:
                comment_title = low_c.split(":", 1)[1].strip()
            elif low_c.lower().startswith("subscription-userinfo:") and not comment_userinfo:
                comment_userinfo = low_c.split(":", 1)[1].strip()
            continue

        m_scheme = _SCHEME_LINE_RE.match(line)
        if not m_scheme:
            continue
        scheme = m_scheme.group(1).strip().lower()

        if scheme in UNSUPPORTED_PROTOCOL_LABELS:
            lbl = UNSUPPORTED_PROTOCOL_LABELS[scheme]
            skipped_by_label[lbl] = skipped_by_label.get(lbl, 0) + 1
            skipped_count += 1
            continue

        if scheme not in SUPPORTED_SCHEMES:
            lbl = scheme.upper()
            skipped_by_label[lbl] = skipped_by_label.get(lbl, 0) + 1
            skipped_count += 1
            continue

        try:
            parsed = proxy_router.parse_proxy_spec(line)
            proxy_router.validate_proxy_target_security(
                parsed.host,
                parsed.port,
                is_admin=True,
                resolve_dns=False,
            )
        except Exception:
            skipped_by_label["Некорректные"] = skipped_by_label.get("Некорректные", 0) + 1
            skipped_count += 1
            continue

        base_slug = _normalize_remark_slug(
            parsed.remark,
            fallback_proto=parsed.protocol,
            fallback_host=parsed.host,
            fallback_port=parsed.port,
        )
        seen_idx = slug_counts.get(base_slug, 0) + 1
        slug_counts[base_slug] = seen_idx
        unique_slug = base_slug if seen_idx == 1 else f"{base_slug}#{seen_idx}"
        node_key = f"{clean_sid}::{unique_slug}"
        disp_remark = _clean_display_remark(parsed.remark, parsed.safe_label)
        if seen_idx > 1 and disp_remark and not disp_remark.endswith(f"#{seen_idx}"):
            disp_remark = f"{disp_remark} #{seen_idx}"

        nodes.append(
            {
                "node_key": node_key,
                "sub_id": clean_sid,
                "remark": disp_remark,
                "safe_label": parsed.safe_label,
                "protocol": parsed.protocol,
                "transport": parsed.transport or ("tcp" if parsed.needs_xray else parsed.protocol),
                "security": parsed.security or "",
                "config_hash": parsed.config_hash,
                "raw_spec": line,
            }
        )

    skipped_parts = [
        f"{lbl}: {cnt}"
        for lbl, cnt in sorted(skipped_by_label.items(), key=lambda kv: (-kv[1], kv[0]))
    ]
    skipped_summary = ", ".join(skipped_parts)

    profile_title = decode_profile_title_header(hdr_lower.get("profile-title") or comment_title)
    userinfo = parse_subscription_userinfo_header(
        hdr_lower.get("subscription-userinfo") or comment_userinfo
    )

    return {
        "nodes": nodes,
        "supported_count": len(nodes),
        "skipped_count": skipped_count,
        "skipped_summary": skipped_summary,
        "profile_title": profile_title,
        "userinfo": userinfo,
    }


# ---------------------------------------------------------------------------
# 2. Two-Contour Subscription Downloader (Active Xray -> Direct -> System Proxy)
# ---------------------------------------------------------------------------


def validate_subscription_url(raw_url: str) -> str:
    clean = str(raw_url or "").strip()
    if not clean:
        raise ValueError("Укажите URL подписки Xray (http:// или https://)")
    if len(clean) > 4096 or any(ch in clean for ch in ("\r", "\n", "\x00")):
        raise ValueError("Некорректный URL подписки Xray")
    sp = urllib.parse.urlsplit(clean)
    scheme = (sp.scheme or "").lower()
    if scheme not in ("http", "https"):
        raise ValueError("URL подписки должен начинаться с http:// или https://")
    host = (sp.hostname or "").strip()
    if not host or any(c.isspace() for c in host):
        raise ValueError("В URL подписки не указан корректный домен")
    return clean


class _SafeHttpRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Forbid redirects to non-HTTP(S) schemes (e.g. file://, ftp://, gopher://)."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, str(newurl or ""))
        sp = urllib.parse.urlsplit(target)
        if (sp.scheme or "").lower() not in ("http", "https"):
            raise urllib.error.URLError("Редирект подписки на не-HTTP схему заблокирован")
        return super().redirect_request(req, fp, code, msg, headers, target)


def _build_subscription_opener(proxy_url: Optional[str]) -> urllib.request.OpenerDirector:
    clean = (proxy_url or "").strip()
    if clean:
        proxy_handler: urllib.request.ProxyHandler = urllib.request.ProxyHandler(
            {"http": clean, "https": clean}
        )
    else:
        proxy_handler = proxy_router._DirectProxyHandler()
    return urllib.request.build_opener(proxy_handler, _SafeHttpRedirectHandler())


def _download_subscription_once_sync(
    url: str,
    *,
    proxy_url: Optional[str],
    timeout_sec: float,
) -> tuple[str, dict[str, str]]:
    opener = _build_subscription_opener(proxy_url)
    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": _SUBSCRIPTION_USER_AGENT,
            "Accept": "text/plain, application/octet-stream, */*",
        },
    )
    with opener.open(req, timeout=timeout_sec) as resp:
        status = int(getattr(resp, "status", 200) or 200)
        if status >= 400:
            raise RuntimeError(f"HTTP {status}")
        raw_bytes = resp.read(_MAX_SUBSCRIPTION_BYTES + 1)
        if len(raw_bytes) > _MAX_SUBSCRIPTION_BYTES:
            raise ValueError("Размер подписки превышает лимит 4 МиБ")
        hdrs: dict[str, str] = {}
        try:
            for k, v in resp.headers.items():
                hdrs[str(k).strip().lower()] = str(v).strip()
        except Exception:
            pass
    return raw_bytes.decode("utf-8", errors="replace"), hdrs


def _fetch_subscription_payload_sync(
    url: str,
    *,
    active_proxy_url: Optional[str] = None,
    skip_active_tunnel: bool = False,
) -> dict[str, Any]:
    clean_url = validate_subscription_url(url)
    attempts: list[tuple[str, Optional[str], float]] = []

    sup_state = _SUPERVISOR.state if _SUPERVISOR is not None else "idle"
    clean_active = (active_proxy_url or "").strip()
    if not clean_active and not skip_active_tunnel and sup_state != "all_down":
        rt = proxy_router.get_global_subscription_runtime_state()
        if rt.get("tunnel_alive") and rt.get("proxy_url"):
            clean_active = str(rt["proxy_url"])

    # 1) Current active Xray tunnel (8.0s)
    if clean_active and not skip_active_tunnel and sup_state != "all_down":
        attempts.append(("active_xray", clean_active, 8.0))

    # 2) Direct fallback bypassing Windows system proxy (10.0s)
    attempts.append(("direct", None, 10.0))

    # 3) Reserve via Windows system proxy (8.0s) only if detected & distinct
    sys_proxy = config.detect_system_proxy()
    if sys_proxy and sys_proxy.strip() and sys_proxy.strip() != clean_active:
        attempts.append(("system_proxy", sys_proxy.strip(), 8.0))

    errors: list[str] = []
    for via, p_url, timeout_s in attempts:
        try:
            body, headers = _download_subscription_once_sync(
                clean_url,
                proxy_url=p_url,
                timeout_sec=timeout_s,
            )
            return {"body": body, "headers": headers, "via": via}
        except Exception as exc:
            errors.append(f"{via}: {exc}")
            continue

    raise RuntimeError(
        f"Не удалось загрузить подписку ({database.mask_subscription_url(clean_url)}): "
        + "; ".join(errors[-3:])
    )


async def fetch_subscription_payload(
    url: str,
    *,
    active_proxy_url: Optional[str] = None,
    skip_active_tunnel: bool = False,
) -> dict[str, Any]:
    return await asyncio.to_thread(
        _fetch_subscription_payload_sync,
        url,
        active_proxy_url=active_proxy_url,
        skip_active_tunnel=skip_active_tunnel,
    )


# ---------------------------------------------------------------------------
# 3. Direct Home WAN Gate (Bypassing All Proxies)
# ---------------------------------------------------------------------------


async def _wan_tcp_probe(host: str, port: int, timeout_sec: float) -> bool:
    writer: Optional[asyncio.StreamWriter] = None
    try:
        _reader, writer = await asyncio.wait_for(
            asyncio.open_connection(host, port),
            timeout=timeout_sec,
        )
        return True
    except Exception:
        return False
    finally:
        if writer is not None:
            try:
                writer.close()
            except Exception:
                pass


def _wan_http_probe_sync(url: str, timeout_sec: float) -> bool:
    try:
        opener = proxy_router.build_urllib_proxy_opener(None)
        req = urllib.request.Request(
            url,
            method="GET",
            headers={"User-Agent": "ZeroHub-WANGate/1.0"},
        )
        with opener.open(req, timeout=timeout_sec) as resp:
            status = int(getattr(resp, "status", 200) or 200)
            resp.read(64)
            return 200 <= status < 500
    except Exception:
        return False


async def check_direct_wan_async(timeout_sec: float = 3.0) -> bool:
    """Fast parallel direct WAN reachability probe (first successful marker wins)."""
    tasks: set[asyncio.Task[bool]] = set()
    for host, port in _WAN_TCP_TARGETS:
        tasks.add(asyncio.create_task(_wan_tcp_probe(host, port, timeout_sec)))
    for url in _WAN_HTTP_TARGETS:
        tasks.add(asyncio.create_task(asyncio.to_thread(_wan_http_probe_sync, url, timeout_sec)))

    deadline = time.monotonic() + max(0.5, float(timeout_sec))
    pending = set(tasks)
    try:
        while pending:
            remaining = max(0.05, deadline - time.monotonic())
            done, pending = await asyncio.wait(
                pending,
                timeout=remaining,
                return_when=asyncio.FIRST_COMPLETED,
            )
            if not done:
                return False
            for t in done:
                try:
                    if t.result():
                        return True
                except Exception:
                    continue
        return False
    finally:
        for t in pending:
            t.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)


# ---------------------------------------------------------------------------
# 4. Single & Batch End-to-End HTTP Ping (Single Temp xray.exe per 24 nodes)
# ---------------------------------------------------------------------------


def _probe_http_via_proxy_sync(proxy_url: str, timeout_sec: float = 5.0) -> dict[str, Any]:
    opener = proxy_router.build_urllib_proxy_opener(proxy_url)
    last_err = ""
    for url in _PROXY_PING_ENDPOINTS:
        t0 = time.perf_counter()
        try:
            req = urllib.request.Request(
                url,
                headers={"User-Agent": "ZeroHub-NodePing/1.0"},
            )
            with opener.open(req, timeout=timeout_sec) as resp:
                status = int(getattr(resp, "status", 200) or 200)
                resp.read(128)
            if 200 <= status < 400:
                lat = max(1, int(round((time.perf_counter() - t0) * 1000.0)))
                return {
                    "ok": True,
                    "latency_ms": lat,
                    "checked_at": _utc_now_iso(),
                    "error": "",
                }
            last_err = f"HTTP {status}"
        except Exception as exc:
            last_err = str(exc)[:180]
            continue
    return {
        "ok": False,
        "latency_ms": None,
        "checked_at": _utc_now_iso(),
        "error": last_err or "нет ответа",
    }


async def probe_single_proxy_url_async(proxy_url: str, *, timeout_sec: float = 5.0) -> dict[str, Any]:
    return await asyncio.to_thread(_probe_http_via_proxy_sync, proxy_url, timeout_sec)


def _allocate_distinct_ports(count: int) -> list[int]:
    ports: list[int] = []
    seen: set[int] = set()
    for _ in range(count * 3):
        if len(ports) >= count:
            break
        p = proxy_router._allocate_free_loopback_port()
        if p not in seen:
            seen.add(p)
            ports.append(p)
    if len(ports) < count:
        raise RuntimeError("Не удалось выделить достаточно локальных портов для пакетного пинга Xray")
    return ports


def _build_batch_probe_xray_config(
    items: list[tuple[str, proxy_router.ParsedProxySpec, int]],
) -> dict[str, Any]:
    inbounds: list[dict[str, Any]] = []
    outbounds: list[dict[str, Any]] = []
    rules: list[dict[str, Any]] = []
    for idx, (_nk, parsed, port) in enumerate(items):
        in_tag = f"probe-in-{idx}"
        out_tag = f"probe-out-{idx}"
        inbounds.append(
            {
                "tag": in_tag,
                "listen": "127.0.0.1",
                "port": int(port),
                "protocol": "http",
                "settings": {"timeout": 30, "allowTransparent": False},
            }
        )
        out_cfg = copy.deepcopy(parsed.xray_outbound or {})
        out_cfg["tag"] = out_tag
        outbounds.append(out_cfg)
        rules.append(
            {
                "type": "field",
                "inboundTag": [in_tag],
                "outboundTag": out_tag,
            }
        )
    outbounds.append({"tag": "direct", "protocol": "freedom", "settings": {}})
    return {
        "log": {"loglevel": "error", "access": "none"},
        "inbounds": inbounds,
        "outbounds": outbounds,
        "routing": {"domainStrategy": "AsIs", "rules": rules},
    }


def _spawn_batch_xray_proc_sync(
    xray_bin: str,
    cfg: dict[str, Any],
    ports: list[int],
) -> tuple[subprocess.Popen[bytes], list[Any]]:
    cfg_bytes = json.dumps(cfg, ensure_ascii=False).encode("utf-8")
    env = os.environ.copy()
    proxy_router.apply_proxy_to_subprocess_env(env, None)
    env["CUDA_VISIBLE_DEVICES"] = ""
    env["ORT_DISABLE_ALL_GPU"] = "1"
    bin_dir = Path(xray_bin).resolve().parent
    if (bin_dir / "geoip.dat").is_file() or (bin_dir / "geosite.dat").is_file():
        env["XRAY_LOCATION_ASSET"] = str(bin_dir)

    proc = subprocess.Popen(
        proxy_router._build_xray_spawn_argv(xray_bin, "run", "-c", "stdin:"),
        cwd=str(bin_dir),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        **config.subprocess_hidden_kwargs(),
    )
    _out_tail, _err_tail, drain_threads = proxy_router._start_pipe_drainers(proc)
    proxy_router._attach_pid_to_xray_job(proc.pid)

    assert proc.stdin is not None
    proc.stdin.write(cfg_bytes)
    proc.stdin.flush()
    proc.stdin.close()

    deadline = time.monotonic() + 4.0
    check_port = ports[0]
    last_port = ports[-1]
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            break
        if proxy_router._is_local_port_open(check_port, timeout=0.08) and (
            last_port == check_port or proxy_router._is_local_port_open(last_port, timeout=0.08)
        ):
            break
        time.sleep(0.04)

    return proc, drain_threads


def _terminate_proc_sync(proc: Optional[subprocess.Popen[bytes]]) -> None:
    if proc is None:
        return
    if proc.poll() is None:
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
    for stream in (proc.stdin, proc.stdout, proc.stderr):
        if stream is not None:
            try:
                stream.close()
            except Exception:
                pass


async def _probe_xray_chunk_async(
    chunk: list[tuple[str, proxy_router.ParsedProxySpec]],
    *,
    timeout_sec: float,
) -> dict[str, dict[str, Any]]:
    results: dict[str, dict[str, Any]] = {}
    if not chunk:
        return results

    xray_bin = proxy_router.resolve_xray_bin()
    if not xray_bin:
        now = _utc_now_iso()
        for nk, _parsed in chunk:
            results[nk] = {
                "ok": False,
                "latency_ms": None,
                "checked_at": now,
                "error": "Xray-core не установлен",
            }
        return results

    ports = _allocate_distinct_ports(len(chunk))
    items = [(nk, parsed, port) for (nk, parsed), port in zip(chunk, ports)]
    cfg = _build_batch_probe_xray_config(items)
    proc: Optional[subprocess.Popen[bytes]] = None
    try:
        proc, _drainers = await asyncio.to_thread(_spawn_batch_xray_proc_sync, xray_bin, cfg, ports)
        if proc.poll() is not None:
            now = _utc_now_iso()
            for nk, _parsed, _port in items:
                results[nk] = {
                    "ok": False,
                    "latency_ms": None,
                    "checked_at": now,
                    "error": "Временный процесс Xray завершился до начала пинга",
                }
            return results

        async def _probe_one(nk: str, port: int) -> tuple[str, dict[str, Any]]:
            res = await asyncio.to_thread(
                _probe_http_via_proxy_sync,
                f"http://127.0.0.1:{port}",
                timeout_sec,
            )
            return nk, res

        pairs = await asyncio.gather(*(_probe_one(nk, port) for nk, _p, port in items))
        for nk, res in pairs:
            results[nk] = res
        return results
    finally:
        await asyncio.to_thread(_terminate_proc_sync, proc)


async def _probe_non_xray_node_async(
    node_key: str,
    parsed: proxy_router.ParsedProxySpec,
    *,
    timeout_sec: float,
) -> tuple[str, dict[str, Any]]:
    srv = None
    try:
        if parsed.needs_local_bridge:
            srv, port = await asyncio.to_thread(
                proxy_router._BRIDGE_RUNNER.start_bridge,
                parsed,
                enforce_non_admin_ssrf=False,
            )
            proxy_url = f"http://127.0.0.1:{port}"
        else:
            proxy_url = parsed.direct_proxy_url
        res = await asyncio.to_thread(_probe_http_via_proxy_sync, proxy_url, timeout_sec)
        return node_key, res
    except Exception as exc:
        return node_key, {
            "ok": False,
            "latency_ms": None,
            "checked_at": _utc_now_iso(),
            "error": str(exc)[:180],
        }
    finally:
        if srv is not None:
            await asyncio.to_thread(proxy_router._BRIDGE_RUNNER.stop_bridge, srv)


async def probe_subscription_nodes_batch(
    nodes: list[dict[str, Any]],
    *,
    timeout_sec: float = 5.0,
    chunk_size: int = 24,
) -> dict[str, dict[str, Any]]:
    """Batch-probe subscription nodes: one temporary `xray.exe` per up to 24 Xray nodes + parallel non-Xray probes."""
    results: dict[str, dict[str, Any]] = {}
    xray_items: list[tuple[str, proxy_router.ParsedProxySpec]] = []
    non_xray_items: list[tuple[str, proxy_router.ParsedProxySpec]] = []
    now = _utc_now_iso()

    for node in nodes or []:
        nk = str(node.get("node_key") or "").strip()
        raw = str(node.get("raw_spec") or "").strip()
        if not nk or not raw:
            continue
        try:
            parsed = proxy_router.parse_proxy_spec(raw)
        except Exception as exc:
            results[nk] = {
                "ok": False,
                "latency_ms": None,
                "checked_at": now,
                "error": str(exc)[:180],
            }
            continue
        if parsed.needs_xray:
            xray_items.append((nk, parsed))
        else:
            non_xray_items.append((nk, parsed))

    step = max(1, min(24, int(chunk_size or 24)))
    for i in range(0, len(xray_items), step):
        chunk = xray_items[i : i + step]
        chunk_res = await _probe_xray_chunk_async(chunk, timeout_sec=timeout_sec)
        results.update(chunk_res)

    if non_xray_items:
        non_pairs = await asyncio.gather(
            *(
                _probe_non_xray_node_async(nk, parsed, timeout_sec=timeout_sec)
                for nk, parsed in non_xray_items
            )
        )
        for nk, res in non_pairs:
            results[nk] = res

    for nk, rec in results.items():
        _NODE_TELEMETRY[nk] = dict(rec)

    return results


# ---------------------------------------------------------------------------
# 5. Best Node Selection, Sync Operations & Failover Supervisor
# ---------------------------------------------------------------------------


def select_best_live_node(
    nodes_by_key: dict[str, dict[str, Any]],
    telemetry: dict[str, dict[str, Any]],
    priority_keys: list[str],
) -> Optional[dict[str, Any]]:
    """Choose best working node:
    1) First live (`ok == True`) node following `priority_keys` order;
    2) Otherwise live node with minimal `latency_ms`.
    """
    for pk in priority_keys or []:
        key = str(pk or "").strip()
        if key in nodes_by_key:
            tel = telemetry.get(key)
            if tel and tel.get("ok"):
                return nodes_by_key[key]

    best_node: Optional[dict[str, Any]] = None
    best_lat: int = 10**9
    for nk, node in nodes_by_key.items():
        tel = telemetry.get(nk)
        if not tel or not tel.get("ok"):
            continue
        lat_raw = tel.get("latency_ms")
        lat = int(lat_raw) if isinstance(lat_raw, (int, float)) and lat_raw > 0 else 999999
        if best_node is None or lat < best_lat:
            best_node = node
            best_lat = lat
    return best_node


async def _load_enabled_nodes_map() -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    subs = await database.list_xray_subscriptions(
        enabled_only=True,
        include_decrypted_url=False,
        include_decrypted_nodes=True,
    )
    ordered: list[dict[str, Any]] = []
    by_key: dict[str, dict[str, Any]] = {}
    for sub in subs:
        for node in sub.get("nodes") or []:
            nk = str(node.get("node_key") or "").strip()
            rs = str(node.get("raw_spec") or "").strip()
            if nk and rs and nk not in by_key:
                by_key[nk] = node
                ordered.append(node)
    return ordered, by_key


async def add_subscription_from_url(
    raw_url: str,
    *,
    title: str = "",
) -> dict[str, Any]:
    """Fetch, parse and persist a new Xray subscription. Fails with ValueError if 0 supported nodes."""
    clean_url = validate_subscription_url(raw_url)
    sub_id = f"sub_{secrets.token_hex(5)}"

    fetched = await fetch_subscription_payload(clean_url)
    parsed = parse_subscription_content(
        fetched["body"],
        sub_id=sub_id,
        headers=fetched.get("headers") or {},
    )
    if parsed["supported_count"] <= 0:
        skip_hint = (
            f" (обнаружены только неподдерживаемые протоколы: {parsed['skipped_summary']})"
            if parsed["skipped_summary"]
            else ""
        )
        raise ValueError(
            f"В подписке не найдено ни одного поддерживаемого узла Xray (VLESS / VMess / Trojan / Shadowsocks / SOCKS5 / HTTP){skip_hint}."
        )

    eff_title = (
        str(title or "").strip()
        or str(parsed.get("profile_title") or "").strip()
        or (urllib.parse.urlsplit(clean_url).hostname or "Подписка Xray")
    )

    created = await database.create_xray_subscription(
        sub_id=sub_id,
        title=eff_title,
        raw_url=clean_url,
        enabled=True,
        nodes=parsed["nodes"],
        supported_count=parsed["supported_count"],
        skipped_count=parsed["skipped_count"],
        skipped_summary=parsed["skipped_summary"],
        userinfo=parsed["userinfo"],
        last_synced_at=_utc_now_iso(),
        last_error="",
    )

    # Auto-seed priority_keys[0] if empty
    policy = await database.get_xray_subscription_policy(include_decrypted_last_good=False)
    if not policy.get("priority_keys") and parsed["nodes"]:
        first_node = parsed["nodes"][0]
        await database.save_xray_subscription_policy(
            priority_keys=[str(first_node["node_key"])],
        )

    return created


async def sync_single_subscription(
    sub_id: str,
    *,
    skip_active_tunnel: bool = False,
) -> dict[str, Any]:
    """Refresh one subscription preserving previous cached nodes if fetch fails or yields 0 supported nodes."""
    existing = await database.get_xray_subscription(
        sub_id,
        include_decrypted_url=True,
        include_decrypted_nodes=True,
    )
    if not existing:
        raise KeyError("Подписка не найдена")

    raw_url = str(existing.get("url") or "").strip()
    prev_supported = int(existing.get("supported_count") or 0)

    try:
        fetched = await fetch_subscription_payload(
            raw_url,
            skip_active_tunnel=skip_active_tunnel,
        )
        parsed = parse_subscription_content(
            fetched["body"],
            sub_id=sub_id,
            headers=fetched.get("headers") or {},
        )
        if parsed["supported_count"] <= 0:
            skip_hint = f" ({parsed['skipped_summary']})" if parsed["skipped_summary"] else ""
            err_msg = f"Обновление вернуло 0 поддерживаемых узлов Xray{skip_hint}; сохранён прежний кэш узлов"
            if prev_supported > 0:
                updated = await database.update_xray_subscription(
                    sub_id,
                    last_error=err_msg,
                )
                return {
                    "ok": False,
                    "preserved_cache": True,
                    "error": err_msg,
                    "subscription": updated or existing,
                }
            updated = await database.update_xray_subscription(
                sub_id,
                nodes=[],
                supported_count=0,
                skipped_count=parsed["skipped_count"],
                skipped_summary=parsed["skipped_summary"],
                userinfo=parsed["userinfo"],
                last_synced_at=_utc_now_iso(),
                last_error=err_msg,
            )
            return {
                "ok": False,
                "preserved_cache": False,
                "error": err_msg,
                "subscription": updated or existing,
            }

        # Keep user custom title if set, otherwise update from profile-title header
        new_title: Optional[str] = None
        if not str(existing.get("title") or "").strip() and parsed.get("profile_title"):
            new_title = str(parsed["profile_title"])

        updated = await database.update_xray_subscription(
            sub_id,
            title=new_title,
            nodes=parsed["nodes"],
            supported_count=parsed["supported_count"],
            skipped_count=parsed["skipped_count"],
            skipped_summary=parsed["skipped_summary"],
            userinfo=parsed["userinfo"],
            last_synced_at=_utc_now_iso(),
            last_error="",
        )
        return {
            "ok": True,
            "preserved_cache": False,
            "via": fetched.get("via", ""),
            "error": "",
            "subscription": updated or existing,
        }
    except Exception as exc:
        err_msg = str(exc)[:380]
        updated = await database.update_xray_subscription(
            sub_id,
            last_error=err_msg,
        )
        return {
            "ok": False,
            "preserved_cache": prev_supported > 0,
            "error": err_msg,
            "subscription": updated or existing,
        }


async def sync_enabled_subscriptions(
    *,
    sub_id: Optional[str] = None,
    skip_active_tunnel: bool = False,
) -> list[dict[str, Any]]:
    if sub_id:
        return [await sync_single_subscription(sub_id, skip_active_tunnel=skip_active_tunnel)]
    subs = await database.list_xray_subscriptions(enabled_only=True)
    results: list[dict[str, Any]] = []
    for s in subs:
        results.append(await sync_single_subscription(str(s["id"]), skip_active_tunnel=skip_active_tunnel))
    return results


async def activate_subscription_node(
    node_key: str,
    *,
    force_restart: bool = False,
) -> dict[str, Any]:
    """Activate a specific node from enabled subscriptions and persist it to `last_good_node`."""
    _ordered, by_key = await _load_enabled_nodes_map()
    target = by_key.get(str(node_key or "").strip())
    if not target:
        raise ValueError("Указанный узел не найден среди включённых подписок")
    res = await proxy_router.switch_global_subscription_tunnel(
        str(target["raw_spec"]),
        node_key=str(target["node_key"]),
        safe_label=str(target.get("safe_label") or target.get("remark") or ""),
        force_restart=force_restart,
    )
    await database.update_xray_last_good_node(
        node_key=str(target["node_key"]),
        label=str(res.get("safe_label") or target.get("safe_label") or ""),
        raw_spec=str(target["raw_spec"]),
    )
    if _SUPERVISOR is not None:
        _SUPERVISOR.record_manual_activation(
            node_key=str(target["node_key"]),
            label=str(res.get("safe_label") or ""),
        )
    return res


class SubscriptionSupervisor:
    """Autonomous failover, WAN-gate, failback and scheduled refresh supervisor for Xray subscriptions."""

    def __init__(
        self,
        *,
        has_active_generations: Optional[Callable[[], bool]] = None,
        on_route_changed: Optional[Callable[[], Awaitable[None]]] = None,
        wan_retry_sec: float = 10.0,
        retry_delay_sec: float = 4.0,
        failback_interval_sec: float = 900.0,
    ) -> None:
        self._has_active_generations = has_active_generations or (lambda: False)
        self._on_route_changed = on_route_changed
        self.wan_retry_sec = float(wan_retry_sec)
        self.retry_delay_sec = float(retry_delay_sec)
        self.failback_interval_sec = float(failback_interval_sec)

        self.state: str = "idle"  # idle | ok | waiting_wan | failover | all_down | no_nodes
        self.status_text: str = "Ожидание"
        self.wan_online: Optional[bool] = None
        self.last_check_at: str = ""
        self.last_switch_at: str = ""
        self.last_error: str = ""
        self._last_failback_mono: float = 0.0

        self._task: Optional[asyncio.Task[None]] = None
        self._stop_event = asyncio.Event()
        self._wake_event = asyncio.Event()
        self._cycle_lock = asyncio.Lock()

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._stop_event.clear()
        self._wake_event.clear()
        self._task = asyncio.create_task(self._run_loop(), name="xray-subscription-supervisor")

    async def stop(self) -> None:
        self._stop_event.set()
        self._wake_event.set()
        if self._task is not None and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None

    def wake(self) -> None:
        self._wake_event.set()

    def record_manual_activation(self, *, node_key: str, label: str) -> None:
        self.state = "ok"
        self.status_text = f"Активен: {label or node_key}"
        self.last_switch_at = _utc_now_iso()
        self.last_error = ""
        self._wake_event.set()

    def get_status_snapshot(self) -> dict[str, Any]:
        rt = proxy_router.get_global_subscription_runtime_state()
        nk = str(rt.get("active_node_key") or "")
        tel = _NODE_TELEMETRY.get(nk) or {}
        return {
            "state": self.state,
            "status_text": self.status_text,
            "wan_online": self.wan_online,
            "active_node_key": nk,
            "active_label": str(rt.get("active_label") or ""),
            "active_ping_ms": tel.get("latency_ms"),
            "active_ping_ok": tel.get("ok"),
            "local_port": int(rt.get("local_port") or 0),
            "tunnel_alive": bool(rt.get("tunnel_alive")),
            "last_check_at": self.last_check_at,
            "last_switch_at": self.last_switch_at,
            "last_error": self.last_error,
        }

    async def _notify_route_changed(self) -> None:
        if self._on_route_changed is not None:
            try:
                await self._on_route_changed()
            except Exception as exc:
                logger.warning("on_route_changed callback failed: %s", exc)

    async def _switch_to_node(self, node: dict[str, Any], *, force_restart: bool = False) -> dict[str, Any]:
        res = await proxy_router.switch_global_subscription_tunnel(
            str(node["raw_spec"]),
            node_key=str(node["node_key"]),
            safe_label=str(node.get("safe_label") or node.get("remark") or ""),
            force_restart=force_restart,
        )
        await database.update_xray_last_good_node(
            node_key=str(node["node_key"]),
            label=str(res.get("safe_label") or node.get("safe_label") or ""),
            raw_spec=str(node["raw_spec"]),
        )
        self.state = "ok"
        self.status_text = f"Подключено: {res.get('safe_label') or node.get('node_key')}"
        self.last_switch_at = _utc_now_iso()
        self.last_error = ""
        await self._notify_route_changed()
        return res

    async def run_all_down_recovery_cycle(self) -> dict[str, Any]:
        """Emergency cycle when WAN is online but 0 subscription nodes respond."""
        self.state = "all_down"
        self.status_text = "Все узлы недоступны — аварийное обновление подписок…"
        self.last_error = "Все узлы недоступны"

        await sync_enabled_subscriptions(skip_active_tunnel=True)
        ordered, by_key = await _load_enabled_nodes_map()
        if not ordered:
            self.state = "all_down"
            self.status_text = "Нет рабочих узлов (подписки не содержат доступных узлов)"
            await self._notify_route_changed()
            return {"recovered": False, "state": self.state}

        policy = await database.get_xray_subscription_policy(include_decrypted_last_good=False)
        telemetry = await probe_subscription_nodes_batch(ordered)
        best = select_best_live_node(by_key, telemetry, policy.get("priority_keys") or [])
        if best is not None:
            await self._switch_to_node(best)
            return {"recovered": True, "state": self.state, "node_key": best["node_key"]}

        self.state = "all_down"
        self.status_text = "Нет рабочих узлов — повторная проверка по расписанию"
        self.last_error = "Пакетный пинг после обновления подписок не нашёл рабочих узлов"
        await self._notify_route_changed()
        return {"recovered": False, "state": self.state}

    async def _failover_from_candidates(self) -> dict[str, Any]:
        self.state = "failover"
        self.status_text = "Поиск рабочего узла подписки…"
        ordered, by_key = await _load_enabled_nodes_map()
        if not ordered:
            self.state = "no_nodes"
            self.status_text = "Нет добавленных узлов в включённых подписках"
            await self._notify_route_changed()
            return {"action": "no_nodes", "state": self.state}

        policy = await database.get_xray_subscription_policy(include_decrypted_last_good=False)
        telemetry = await probe_subscription_nodes_batch(ordered)
        best = select_best_live_node(by_key, telemetry, policy.get("priority_keys") or [])
        if best is not None:
            await self._switch_to_node(best)
            return {"action": "switched", "state": self.state, "node_key": best["node_key"]}

        res = await self.run_all_down_recovery_cycle()
        return {"action": "all_down_recovery", **res}

    async def run_scheduled_sync_cycle(self, *, force: bool = False) -> dict[str, Any]:
        """Refresh stale enabled subscriptions when WAN is online; restart tunnel seamlessly if active node changed."""
        policy = await database.get_xray_subscription_policy(include_decrypted_last_good=False)
        hours = int(policy.get("sync_interval_hours") or 0)
        if not force and hours <= 0:
            return {"synced": 0}

        subs = await database.list_xray_subscriptions(enabled_only=True)
        if not subs:
            return {"synced": 0}

        now_dt = datetime.now(timezone.utc)
        stale_ids: list[str] = []
        for s in subs:
            if force:
                stale_ids.append(str(s["id"]))
                continue
            last_dt = _parse_iso_dt(str(s.get("last_synced_at") or ""))
            if last_dt is None or (now_dt - last_dt).total_seconds() >= hours * 3600.0:
                stale_ids.append(str(s["id"]))

        if not stale_ids:
            return {"synced": 0}

        synced_count = 0
        for sid in stale_ids:
            res = await sync_single_subscription(sid, skip_active_tunnel=(self.state == "all_down"))
            if res.get("ok"):
                synced_count += 1

        # If active node's raw_spec changed and no active generations are running, seamlessly reload tunnel
        rt = proxy_router.get_global_subscription_runtime_state()
        active_nk = str(rt.get("active_node_key") or "")
        active_hash = str(rt.get("active_config_hash") or "")
        if active_nk and not self._has_active_generations():
            _ordered, by_key = await _load_enabled_nodes_map()
            refreshed = by_key.get(active_nk)
            if refreshed and str(refreshed.get("config_hash") or "") and refreshed["config_hash"] != active_hash:
                try:
                    await self._switch_to_node(refreshed, force_restart=True)
                except Exception as exc:
                    logger.warning("Seamless refresh restart for %s failed: %s", active_nk, exc)

        if synced_count > 0:
            await self._notify_route_changed()
        return {"synced": synced_count}

    async def run_failback_check_cycle(self, *, force: bool = False) -> dict[str, Any]:
        """Quietly probe higher-priority nodes every 15 min and fail back if alive and no active generations."""
        policy = await database.get_xray_subscription_policy(include_decrypted_last_good=False)
        if not policy.get("auto_failback", True):
            return {"action": "disabled"}

        now_mono = time.monotonic()
        if not force and (now_mono - self._last_failback_mono) < self.failback_interval_sec:
            return {"action": "cooldown"}

        if self._has_active_generations():
            return {"action": "blocked_active_generation"}

        priority_keys: list[str] = list(policy.get("priority_keys") or [])
        if not priority_keys:
            return {"action": "no_priorities"}

        rt = proxy_router.get_global_subscription_runtime_state()
        active_nk = str(rt.get("active_node_key") or "")
        if active_nk in priority_keys:
            cur_idx = priority_keys.index(active_nk)
            higher_keys = priority_keys[:cur_idx]
        else:
            higher_keys = priority_keys

        if not higher_keys:
            self._last_failback_mono = now_mono
            return {"action": "already_top_priority"}

        _ordered, by_key = await _load_enabled_nodes_map()
        candidates = [by_key[k] for k in higher_keys if k in by_key]
        if not candidates:
            self._last_failback_mono = now_mono
            return {"action": "no_higher_candidates"}

        self._last_failback_mono = now_mono
        telemetry = await probe_subscription_nodes_batch(candidates)
        for key in higher_keys:
            tel = telemetry.get(key)
            if tel and tel.get("ok") and key in by_key:
                # Re-check active generations right before switching
                if self._has_active_generations():
                    return {"action": "blocked_active_generation"}
                await self._switch_to_node(by_key[key])
                return {"action": "failed_back", "node_key": key}

        return {"action": "higher_still_down"}

    async def run_health_check_cycle(self) -> dict[str, Any]:
        """Single health check iteration (WAN gate -> active tunnel check -> retries -> failover -> sync/failback)."""
        async with self._cycle_lock:
            g_cfg = await database.get_global_proxy_settings(include_decrypted_proxy=False)
            if g_cfg.get("mode") != "subscription":
                self.state = "idle"
                self.status_text = "Режим подписок выключен"
                return {"action": "idle"}

            self.last_check_at = _utc_now_iso()
            was_waiting_wan = self.state == "waiting_wan"

            # 1) Direct WAN gate BEFORE touching tunnel or subscriptions
            wan_ok = await check_direct_wan_async()
            self.wan_online = wan_ok
            if not wan_ok:
                changed = self.state != "waiting_wan"
                self.state = "waiting_wan"
                self.status_text = "Ожидание интернета на роутере…"
                if changed:
                    await self._notify_route_changed()
                return {"action": "waiting_wan", "wan_online": False}

            # If we just came back from all_down state, run emergency recovery directly
            if self.state == "all_down":
                return await self.run_all_down_recovery_cycle()

            rt = proxy_router.get_global_subscription_runtime_state()
            active_nk = str(rt.get("active_node_key") or "")
            proxy_url = str(rt.get("proxy_url") or "")
            tunnel_alive = bool(rt.get("tunnel_alive"))

            # 2) Crashed/missing tunnel -> immediate failover
            if not tunnel_alive or not proxy_url:
                result = await self._failover_from_candidates()
                if was_waiting_wan:
                    await self.run_scheduled_sync_cycle(force=False)
                return result

            # 3) Single end-to-end ping of active tunnel (+ 2 retries after 4s with WAN re-check)
            ping_res = await probe_single_proxy_url_async(proxy_url)
            if not ping_res.get("ok"):
                for _attempt in range(2):
                    if self._stop_event.is_set():
                        return {"action": "stopped"}
                    if self.retry_delay_sec > 0:
                        await asyncio.sleep(self.retry_delay_sec)
                    wan_recheck = await check_direct_wan_async()
                    self.wan_online = wan_recheck
                    if not wan_recheck:
                        self.state = "waiting_wan"
                        self.status_text = "Ожидание интернета на роутере…"
                        await self._notify_route_changed()
                        return {"action": "waiting_wan", "wan_online": False}
                    ping_res = await probe_single_proxy_url_async(proxy_url)
                    if ping_res.get("ok"):
                        break

            if active_nk:
                _NODE_TELEMETRY[active_nk] = dict(ping_res)

            if not ping_res.get("ok"):
                self.last_error = str(ping_res.get("error") or "активный узел не отвечает")
                return await self._failover_from_candidates()

            # Active tunnel healthy
            prev_state = self.state
            self.state = "ok"
            lat = ping_res.get("latency_ms")
            lbl = str(rt.get("active_label") or active_nk or "активный узел")
            self.status_text = f"Подключено: {lbl}" + (f" ({lat} мс)" if lat else "")
            self.last_error = ""

            # Ensure last_good_node is persisted in DB once confirmed healthy
            if active_nk:
                pol = await database.get_xray_subscription_policy(include_decrypted_last_good=False)
                if pol.get("last_good_node_key") != active_nk or not pol.get("has_last_good_spec"):
                    _ordered, by_key = await _load_enabled_nodes_map()
                    cur_node = by_key.get(active_nk)
                    if cur_node and cur_node.get("raw_spec"):
                        await database.update_xray_last_good_node(
                            node_key=active_nk,
                            label=lbl,
                            raw_spec=str(cur_node["raw_spec"]),
                        )

            if prev_state != "ok":
                await self._notify_route_changed()

            # 4) Scheduled sync (especially on WAN return) + 15-min auto-failback
            await self.run_scheduled_sync_cycle(force=False)
            await self.run_failback_check_cycle(force=False)
            return {"action": "ok", "latency_ms": lat, "node_key": active_nk}

    async def _sleep_interruptible(self, seconds: float) -> None:
        self._wake_event.clear()
        try:
            await asyncio.wait_for(self._wake_event.wait(), timeout=max(0.5, float(seconds)))
        except asyncio.TimeoutError:
            pass

    async def _run_loop(self) -> None:
        # Short initial delay so cold-start startup completes immediately
        await self._sleep_interruptible(2.0)
        while not self._stop_event.is_set():
            try:
                await self.run_health_check_cycle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Xray subscription supervisor cycle error: %s", exc)
                self.last_error = str(exc)[:240]

            try:
                policy = await database.get_xray_subscription_policy(include_decrypted_last_good=False)
            except Exception:
                policy = {}

            if self.state == "waiting_wan":
                delay = self.wan_retry_sec
            elif self.state == "all_down":
                delay = float(policy.get("all_down_retry_sec") or 180)
            elif self.state == "idle":
                delay = 30.0
            else:
                delay = float(policy.get("check_interval_sec") or 60)

            await self._sleep_interruptible(delay)


_SUPERVISOR: Optional[SubscriptionSupervisor] = None


def get_supervisor() -> SubscriptionSupervisor:
    global _SUPERVISOR
    if _SUPERVISOR is None:
        _SUPERVISOR = SubscriptionSupervisor()
    return _SUPERVISOR


def start_supervisor(
    *,
    has_active_generations: Optional[Callable[[], bool]] = None,
    on_route_changed: Optional[Callable[[], Awaitable[None]]] = None,
) -> SubscriptionSupervisor:
    global _SUPERVISOR
    if _SUPERVISOR is None:
        _SUPERVISOR = SubscriptionSupervisor(
            has_active_generations=has_active_generations,
            on_route_changed=on_route_changed,
        )
    else:
        if has_active_generations is not None:
            _SUPERVISOR._has_active_generations = has_active_generations
        if on_route_changed is not None:
            _SUPERVISOR._on_route_changed = on_route_changed
    _SUPERVISOR.start()
    return _SUPERVISOR


async def stop_supervisor() -> None:
    global _SUPERVISOR
    if _SUPERVISOR is not None:
        await _SUPERVISOR.stop()


def wake_supervisor() -> None:
    if _SUPERVISOR is not None:
        _SUPERVISOR.wake()


# ---------------------------------------------------------------------------
# 6. Admin-Safe Status Payload Builder (Zero Secrets)
# ---------------------------------------------------------------------------


async def build_subscriptions_status_data() -> dict[str, Any]:
    """Build RBAC-safe `subscriptions_data` payload for admin `/api/proxy/status` (NEVER leaks raw URLs or URIs)."""
    subs = await database.list_xray_subscriptions(
        enabled_only=False,
        include_decrypted_url=False,
        include_decrypted_nodes=False,
        include_public_nodes=True,
    )
    policy = await database.get_xray_subscription_policy(include_decrypted_last_good=False)
    rt = proxy_router.get_global_subscription_runtime_state()
    active_nk = str(rt.get("active_node_key") or "")
    prio_rank = {k: idx + 1 for idx, k in enumerate(policy.get("priority_keys") or [])}

    flat_nodes: list[dict[str, Any]] = []
    public_subs: list[dict[str, Any]] = []
    for s in subs:
        sub_nodes = s.get("nodes") or []
        sub_copy = {k: v for k, v in s.items() if k != "nodes"}
        public_subs.append(sub_copy)
        for n in sub_nodes:
            nk = str(n.get("node_key") or "")
            tel = _NODE_TELEMETRY.get(nk) or {}
            flat_nodes.append(
                {
                    "node_key": nk,
                    "sub_id": str(s["id"]),
                    "sub_title": str(s.get("title") or ""),
                    "sub_enabled": bool(s.get("enabled", True)),
                    "remark": str(n.get("remark") or ""),
                    "safe_label": str(n.get("safe_label") or ""),
                    "protocol": str(n.get("protocol") or ""),
                    "transport": str(n.get("transport") or ""),
                    "security": str(n.get("security") or ""),
                    "priority_rank": int(prio_rank.get(nk, 0)),
                    "is_active": bool(active_nk and nk == active_nk),
                    "ping_ms": tel.get("latency_ms"),
                    "ping_ok": tel.get("ok"),
                    "ping_checked_at": str(tel.get("checked_at") or ""),
                    "ping_error": str(tel.get("error") or ""),
                }
            )

    sup_snap = get_supervisor().get_status_snapshot()
    return {
        "subscriptions": public_subs,
        "policy": policy,
        "supervisor": sup_snap,
        "nodes": flat_nodes,
    }
