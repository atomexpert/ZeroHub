from __future__ import annotations

import asyncio
import base64
import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

from fastapi import Request

from app import agy_engine, sandbox_service

ROOT_DIR = Path(__file__).resolve().parents[1]
_META_B64_RE = re.compile(
    r"printf '%s' '([A-Za-z0-9+/=]+)' \| base64 -d > /tmp/agy_svc_([a-zA-Z0-9_-]+)\.json"
)
_CAT_META_RE = re.compile(r"cat /tmp/agy_svc_([a-zA-Z0-9_-]+)\.json")


def _extract_meta_b64(script: str) -> tuple[str, dict[str, Any]]:
    m = _META_B64_RE.search(script)
    assert m is not None, f"meta_b64 payload write not found in script:\n{script}"
    raw_json = base64.b64decode(m.group(1)).decode("utf-8")
    return m.group(2), json.loads(raw_json)


def _extract_exec_workdir(docker_args: list[str]) -> str:
    idx = docker_args.index("-w")
    return docker_args[idx + 1]


def _extract_env_pairs(docker_args: list[str]) -> list[str]:
    envs: list[str] = []
    for i, token in enumerate(docker_args):
        if token == "-e" and i + 1 < len(docker_args):
            envs.append(docker_args[i + 1])
    return envs


def _extract_label_values(docker_args: list[str]) -> list[str]:
    labels: list[str] = []
    for i, token in enumerate(docker_args):
        if token == "--label" and i + 1 < len(docker_args):
            labels.append(docker_args[i + 1])
    return labels


class _FakeDockerRuntime:
    def __init__(self, *, initial_schema: str = "v3", exists: bool = True, running: bool = True) -> None:
        self.schema = initial_schema
        self.exists = exists
        self.running = running
        self.network_mode = "bridge"
        self.label_network = "internet"
        self.calls: list[list[str]] = []
        self.saved_metas: dict[str, dict[str, Any]] = {}
        self.return_empty_service_list = False

    async def run_docker_short(self, args: list[str], *, timeout: float = 15.0) -> tuple[int, str, str]:
        self.calls.append(list(args))
        if not args:
            return 1, "", "empty docker args"

        sub = args[0]
        if sub == "inspect":
            if not self.exists:
                return 1, "", "Error: No such object"
            running_s = "true" if self.running else "false"
            return (
                0,
                f"{running_s}|{self.network_mode}|{self.label_network}|{self.schema}|2026-11-27T00:00:00Z",
                "",
            )

        if sub == "rm":
            self.exists = False
            self.running = False
            return 0, args[-1], ""

        if sub == "run":
            self.exists = True
            self.running = True
            labels = _extract_label_values(args)
            for lbl in labels:
                if lbl.startswith("agy.hub.schema="):
                    self.schema = lbl.split("=", 1)[1]
                elif lbl.startswith("agy.hub.network="):
                    self.label_network = lbl.split("=", 1)[1]
            self.network_mode = "none" if "--network" in args and "none" in args else "bridge"
            return 0, "fake-container-id", ""

        if sub == "exec":
            if "python3" in args and "-c" in args:
                if self.return_empty_service_list:
                    return 0, "[]", ""
                items = []
                for svc_name, meta in sorted(self.saved_metas.items()):
                    manual_stopped = bool(meta.get("manual_stopped"))
                    items.append(
                        {
                            "name": str(meta.get("name") or svc_name),
                            "safe_name": svc_name,
                            "command": str(meta.get("command") or ""),
                            "workdir": str(meta.get("workdir") or "."),
                            "pid": 0 if manual_stopped else 4242,
                            "alive": not manual_stopped,
                            "status": "stopped" if manual_stopped else "running",
                            "exit_code": None,
                            "ram_mb": None if manual_stopped else 14.5,
                            "port": meta.get("port"),
                            "port_listening": bool(not manual_stopped and meta.get("port")),
                            "started_at": str(meta.get("started_at") or ""),
                            "finished_at": "",
                            "stopped_at": str(meta.get("stopped_at") or ""),
                            "crash_unseen": False,
                            "log_path": f"/tmp/agy_svc_{svc_name}.log",
                        }
                    )
                return 0, json.dumps(items, ensure_ascii=False), ""

            if "bash" in args and "-lc" in args:
                script = args[args.index("-lc") + 1]
                m_cat = _CAT_META_RE.search(script)
                if m_cat and "NEW_PID=" not in script and "STATE=" not in script:
                    meta = self.saved_metas.get(m_cat.group(1))
                    return (0, json.dumps(meta, ensure_ascii=False), "") if meta else (0, "", "")

                if "NEW_PID=" in script:
                    svc_name, meta = _extract_meta_b64(script)
                    self.saved_metas[svc_name] = meta
                    return 0, "STATE=running PID=4242\nservice listening", ""

                if "STATE=stopped NAME=" in script:
                    svc_name, meta = _extract_meta_b64(script)
                    self.saved_metas[svc_name] = meta
                    return 0, f"STATE=stopped NAME={svc_name}", ""

                if "STATE=acked NAME=" in script:
                    if _META_B64_RE.search(script):
                        svc_name, meta = _extract_meta_b64(script)
                        self.saved_metas[svc_name] = meta
                    else:
                        svc_name = script.rsplit("NAME=", 1)[-1].strip('"\' ')
                    return 0, f"STATE=acked NAME={svc_name}", ""

                if "STATE=deleted NAME=" in script:
                    svc_name = script.rsplit("NAME=", 1)[-1].strip('"\' ')
                    self.saved_metas.pop(svc_name, None)
                    return 0, f"STATE=deleted NAME={svc_name}", ""

                if "STATE=running PID=$CUR_PID" in script:
                    return 0, "STATE=running PID=4242\nrecent log line", ""

                if "tail -n" in script:
                    return 0, "log line 1\nlog line 2", ""

        return 0, "", ""


def _isolate_sandbox_state(monkeypatch: Any, tmp_path: Path, runtime: _FakeDockerRuntime) -> None:
    uploads_root = tmp_path / "sbx_uploads"
    uploads_root.mkdir(parents=True, exist_ok=True)
    monkeypatch.setattr(sandbox_service.config, "SANDBOX_UPLOADS_DIR", uploads_root)
    monkeypatch.setattr(sandbox_service, "_run_docker_short", runtime.run_docker_short)
    monkeypatch.setattr(sandbox_service, "sync_chat_uploads_to_sandbox", lambda _cid, _dst: "")
    monkeypatch.setattr(sandbox_service, "_schedule_sandbox_processes_notify", lambda *_a, **_kw: None)
    monkeypatch.setattr(sandbox_service, "_CONTAINER_LAST_USED", {})
    monkeypatch.setattr(sandbox_service, "_CONTAINER_STARTED_MONO", {})
    monkeypatch.setattr(sandbox_service, "_CONTAINER_META", {})
    monkeypatch.setattr(sandbox_service, "_SANDBOX_WATCHED_SERVICES", {})


def test_resolve_safe_container_workdir_preserves_return_contract(tmp_path: Path) -> None:
    project_dir = tmp_path / "demo_proj"
    nested = project_dir / "backend" / "api"
    nested.mkdir(parents=True)

    wd_root, host_root = sandbox_service.resolve_safe_container_workdir(".", project_dir)
    assert wd_root == "/workspace"
    assert isinstance(host_root, Path)
    assert host_root == project_dir.resolve()

    wd_nested, host_nested = sandbox_service.resolve_safe_container_workdir("backend/api", project_dir)
    assert wd_nested == "/workspace/backend/api"
    assert isinstance(host_nested, Path)
    assert host_nested == nested.resolve()

    for bad_wd in (str(project_dir), "D:\\secret\\path", "../outside", "/etc"):
        try:
            sandbox_service.resolve_safe_container_workdir(bad_wd, project_dir)
        except ValueError as err:
            assert "Path traversal forbidden" in str(err)
        else:
            raise AssertionError(f"Expected ValueError for bad workdir={bad_wd!r}")


def test_control_sandbox_service_start_restart_and_all_branches_json_serializable(
    monkeypatch: Any, tmp_path: Path
) -> None:
    project_dir = tmp_path / "proj_v183"
    (project_dir / "backend" / "api").mkdir(parents=True)
    runtime = _FakeDockerRuntime(initial_schema="v3", exists=True, running=True)
    _isolate_sandbox_state(monkeypatch, tmp_path, runtime)

    async def _scenario() -> None:
        # 1. Start in root workdir ('.') without port
        res_root = await sandbox_service.control_project_sandbox_service(
            user_id="user_v183",
            project_dir=project_dir,
            project_name="proj_v183",
            action="start",
            name="web",
            command="python3 -m http.server 8000",
            workdir=".",
            port=None,
        )
        assert res_root["ok"] is True
        assert "STATE=running" in res_root["text"]
        assert res_root["workdir"] == "."
        assert isinstance(res_root["workdir"], str)
        json.dumps(res_root)
        assert runtime.saved_metas["web"]["workdir"] == "."
        assert runtime.saved_metas["web"]["port"] is None
        assert str(project_dir) not in runtime.saved_metas["web"]["workdir"]

        # 2. Start in nested subfolder ('backend/api') with port=18991
        res_nested = await sandbox_service.control_project_sandbox_service(
            user_id="user_v183",
            project_dir=project_dir,
            project_name="proj_v183",
            action="start",
            name="api",
            command="python3 -m http.server 18991",
            workdir="backend/api",
            port=18991,
        )
        assert res_nested["ok"] is True
        assert "STATE=running" in res_nested["text"]
        assert res_nested["workdir"] == "backend/api"
        assert res_nested["port"] == 18991
        json.dumps(res_nested)
        assert runtime.saved_metas["api"]["workdir"] == "backend/api"
        assert runtime.saved_metas["api"]["port"] == 18991
        assert ":" not in runtime.saved_metas["api"]["workdir"]
        assert "\\" not in runtime.saved_metas["api"]["workdir"]

        # 3. Restart with empty command must reuse saved workdir='backend/api' and pass -w /workspace/backend/api
        calls_before_restart = len(runtime.calls)
        res_restart = await sandbox_service.control_project_sandbox_service(
            user_id="user_v183",
            project_dir=project_dir,
            project_name="proj_v183",
            action="restart",
            name="api",
            command="",
            workdir=".",
            port=None,
        )
        assert res_restart["ok"] is True
        assert "STATE=running" in res_restart["text"]
        assert res_restart["workdir"] == "backend/api"
        assert res_restart["port"] == 18991
        json.dumps(res_restart)

        restart_execs = [
            c
            for c in runtime.calls[calls_before_restart:]
            if c and c[0] == "exec" and "-w" in c and "bash" in c
        ]
        assert restart_execs, "Expected docker exec call during restart"
        assert _extract_exec_workdir(restart_execs[0]) == "/workspace/backend/api"
        assert runtime.saved_metas["api"]["workdir"] == "backend/api"
        assert runtime.saved_metas["api"]["port"] == 18991

        # 4. Exercise EVERY branch with list_project_sandbox_services returning [] (fallback view dict!)
        runtime.return_empty_service_list = True
        for act, cmd, wd, prt in (
            ("start", "python3 -m http.server 18991", "backend/api", 18991),
            ("status", "", "backend/api", None),
            ("logs", "", "backend/api", None),
            ("stop", "", "backend/api", None),
            ("ack", "", "backend/api", None),
            ("delete", "", "backend/api", None),
        ):
            res_branch = await sandbox_service.control_project_sandbox_service(
                user_id="user_v183",
                project_dir=project_dir,
                project_name="proj_v183",
                action=act,
                name="api",
                command=cmd,
                workdir=wd,
                port=prt,
                ensure_warm_for_status=True,
            )
            assert res_branch["ok"] is True
            assert res_branch["workdir"] == "backend/api"
            assert isinstance(res_branch["workdir"], str)
            serialized = json.dumps(res_branch, ensure_ascii=False)
            assert serialized

        # 5. Stopped container fast-path for status/logs/stop/ack/delete also JSON-serializable
        runtime.running = False
        for act in ("status", "logs", "stop", "ack", "delete"):
            res_stopped = await sandbox_service.control_project_sandbox_service(
                user_id="user_v183",
                project_dir=project_dir,
                project_name="proj_v183",
                action=act,
                name="api",
                ensure_warm_for_status=False,
            )
            assert res_stopped["ok"] is True
            assert res_stopped["workdir"] == "."
            json.dumps(res_stopped, ensure_ascii=False)

    asyncio.run(_scenario())


def test_mcp_sandbox_jsonrpc_service_ctl_start_and_restart(monkeypatch: Any, tmp_path: Path) -> None:
    project_dir = tmp_path / "mcp_proj"
    (project_dir / "backend" / "api").mkdir(parents=True)
    runtime = _FakeDockerRuntime(initial_schema="v3", exists=True, running=True)
    _isolate_sandbox_state(monkeypatch, tmp_path, runtime)

    fake_user = {
        "id": "u_mcp_183",
        "username": "tester",
        "role": "user",
        "sandbox_network": "internet",
    }
    fake_run = SimpleNamespace(
        cancelled=False,
        user_id="u_mcp_183",
        sandbox_allowed=True,
        kind="project",
        access_mode="full_access",
        project_dir=project_dir,
        project_name="mcp_proj",
        chat_id="chat_v183",
        sandbox_network="internet",
        started_ts=1.0,
    )

    async def _fake_auth(token: str) -> dict[str, Any] | None:
        return fake_user if token == "tok_v183" else None

    monkeypatch.setattr(sandbox_service, "_authenticate_sandbox_user_from_token", _fake_auth)
    monkeypatch.setattr(agy_engine, "ACTIVE_RUNS", {"chat_v183": fake_run})

    def _make_post_request(payload: dict[str, Any]) -> Request:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        delivered = False

        async def _receive() -> dict[str, Any]:
            nonlocal delivered
            if not delivered:
                delivered = True
                return {"type": "http.request", "body": raw, "more_body": False}
            return {"type": "http.request", "body": b"", "more_body": False}

        scope = {
            "type": "http",
            "asgi": {"version": "3.0"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/mcp/sandbox/tok_v183",
            "raw_path": b"/mcp/sandbox/tok_v183",
            "query_string": b"",
            "headers": [(b"content-type", b"application/json")],
            "client": ("127.0.0.1", 51234),
            "server": ("127.0.0.1", 8000),
        }
        return Request(scope, receive=_receive)

    async def _post_mcp(payload: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        resp = await sandbox_service.handle_mcp_sandbox_http(_make_post_request(payload), "tok_v183")
        return resp.status_code, json.loads(resp.body.decode("utf-8"))

    async def _scenario() -> None:
        # Start with workdir="." and no port
        status1, body1 = await _post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {
                    "name": "sandbox_service_ctl",
                    "arguments": {
                        "action": "start",
                        "name": "root_svc",
                        "command": "python3 -m http.server 8080",
                        "workdir": ".",
                    },
                },
            }
        )
        assert status1 == 200
        assert body1["result"]["isError"] is False
        text1 = body1["result"]["content"][0]["text"]
        assert "STATE=running" in text1
        assert "WindowsPath" not in text1
        assert runtime.saved_metas["root_svc"]["workdir"] == "."
        assert runtime.saved_metas["root_svc"]["port"] is None

        # Start with workdir="backend/api" and port=18991
        status2, body2 = await _post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {
                    "name": "sandbox_service_ctl",
                    "arguments": {
                        "action": "start",
                        "name": "api_svc",
                        "command": "python3 -m http.server 18991",
                        "workdir": "backend/api",
                        "port": 18991,
                    },
                },
            }
        )
        assert status2 == 200
        assert body2["result"]["isError"] is False
        text2 = body2["result"]["content"][0]["text"]
        assert "STATE=running" in text2
        assert "workdir=/workspace/backend/api" in text2
        assert runtime.saved_metas["api_svc"]["workdir"] == "backend/api"
        assert runtime.saved_metas["api_svc"]["port"] == 18991

        # Restart with empty command -> must reuse backend/api without Path traversal error
        calls_before = len(runtime.calls)
        status3, body3 = await _post_mcp(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {
                    "name": "sandbox_service_ctl",
                    "arguments": {
                        "action": "restart",
                        "name": "api_svc",
                        "command": "",
                    },
                },
            }
        )
        assert status3 == 200
        assert body3["result"]["isError"] is False
        text3 = body3["result"]["content"][0]["text"]
        assert "STATE=running" in text3
        assert "Path traversal forbidden" not in text3

        exec_calls = [
            c
            for c in runtime.calls[calls_before:]
            if c and c[0] == "exec" and "-w" in c and "bash" in c
        ]
        assert exec_calls
        assert _extract_exec_workdir(exec_calls[0]) == "/workspace/backend/api"

    asyncio.run(_scenario())


def test_ensure_warm_sandbox_container_recreates_v2_and_sets_git_safe_directory(
    monkeypatch: Any, tmp_path: Path
) -> None:
    assert sandbox_service.SANDBOX_CONTAINER_SCHEMA == "v3"
    project_dir = tmp_path / "warm_proj"
    project_dir.mkdir(parents=True)

    runtime = _FakeDockerRuntime(initial_schema="v2", exists=True, running=True)
    _isolate_sandbox_state(monkeypatch, tmp_path, runtime)

    async def _scenario() -> None:
        cname = await sandbox_service.ensure_warm_sandbox_container(
            user_id="u_warm",
            project_dir=project_dir,
            project_name="warm_proj",
            sandbox_network="internet",
        )
        rm_idx = next(
            (i for i, c in enumerate(runtime.calls) if c == ["rm", "-f", cname]),
            -1,
        )
        run_idx = next(
            (i for i, c in enumerate(runtime.calls) if c and c[0] == "run"),
            -1,
        )
        assert rm_idx >= 0, f"Expected rm -f {cname} for outdated schema=v2, calls={runtime.calls}"
        assert run_idx > rm_idx, f"Expected docker run after rm -f, calls={runtime.calls}"

        run_args = runtime.calls[run_idx]
        labels = _extract_label_values(run_args)
        envs = _extract_env_pairs(run_args)

        assert "agy.hub.schema=v3" in labels
        assert "GIT_CONFIG_COUNT=1" in envs
        assert "GIT_CONFIG_KEY_0=safe.directory" in envs
        assert "GIT_CONFIG_VALUE_0=*" in envs

        # Subsequent call with v3 schema must reuse warm container without rm/run
        calls_before_reuse = len(runtime.calls)
        cname2 = await sandbox_service.ensure_warm_sandbox_container(
            user_id="u_warm",
            project_dir=project_dir,
            project_name="warm_proj",
            sandbox_network="internet",
        )
        assert cname2 == cname
        reuse_calls = runtime.calls[calls_before_reuse:]
        assert all(c[0] == "inspect" for c in reuse_calls), f"Unexpected recreation: {reuse_calls}"

    asyncio.run(_scenario())


def test_dockerfile_and_setup_scripts_v183_contracts() -> None:
    dockerfile_text = (ROOT_DIR / "Dockerfile.sandbox").read_text(encoding="utf-8")
    assert "python3-pytest" in dockerfile_text
    assert "git config --system --add safe.directory '*'" in dockerfile_text
    assert "chmod a+r /etc/gitconfig" in dockerfile_text
    idx_safe = dockerfile_text.index("git config --system --add safe.directory '*'")
    idx_chmod = dockerfile_text.index("chmod a+r /etc/gitconfig")
    idx_user = dockerfile_text.index("USER dev")
    assert idx_safe < idx_chmod < idx_user

    win_ps1 = (ROOT_DIR / "tools" / "setup_sandbox_win.ps1").read_text(encoding="utf-8")
    m_smoke = re.search(r"^\s*\$smokeCmd\s*=\s*(.+)$", win_ps1, flags=re.MULTILINE)
    assert m_smoke is not None, "Missing $smokeCmd in tools/setup_sandbox_win.ps1"
    smoke_rhs = m_smoke.group(1).strip()
    assert '""' not in smoke_rhs
    assert "pytest --version" in smoke_rhs
    assert "git config --system --get-all safe.directory" in smoke_rhs
    assert "GPU=$NVIDIA_VISIBLE_DEVICES" in smoke_rhs

    linux_bytes = (ROOT_DIR / "setup_sandbox_linux.sh").read_bytes()
    assert b"\r" not in linux_bytes, "setup_sandbox_linux.sh must strictly use LF line endings"
    linux_text = linux_bytes.decode("utf-8")
    assert not linux_text.startswith("\ufeff")
    assert "pytest --version" in linux_text
    assert "safe.directory" in linux_text
