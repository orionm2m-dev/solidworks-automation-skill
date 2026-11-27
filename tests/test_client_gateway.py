"""Shared HTTP gateway: clients by token, isolation, path and process guards, file exchange."""
import asyncio
import base64
import json
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))

import client_gateway as g  # noqa: E402

CHILD = Path(__file__).resolve().parent / "fixtures" / "gateway_echo_child.py"
WIN = sys.platform == "win32"


def config(tmp_path, extra_roots=None):
    return g.GatewayConfig(
        clients=[g.ClientConfig("alice", g.token_digest("tok-a"), extra_roots or []),
                 g.ClientConfig("bob", g.token_digest("tok-b"))],
        workspace_root=str(tmp_path / "work"), child_command=sys.executable, child_args=[str(CHILD)], idle_seconds=600)


# ------------------------------------------------------------------ pure guards

def test_token_maps_to_client(tmp_path):
    c = config(tmp_path)
    assert g.client_for_token(c, "Bearer tok-a").name == "alice"
    assert g.client_for_token(c, "Bearer tok-b").name == "bob"
    assert g.client_for_token(c, "Bearer nope") is None
    assert g.client_for_token(c, None) is None and g.client_for_token(c, "tok-a") is None


def test_path_roots_and_dotdot_escape():
    roots = ["C:\\work\\alice", "Z:\\mnt\\projects\\bms"]
    assert g.path_allowed("C:\\work\\alice\\a.SLDPRT", roots)
    assert g.path_allowed("c:/WORK/alice/sub/b.step", roots)
    assert not g.path_allowed("C:\\work\\alice\\..\\bob\\x.SLDPRT", roots)
    assert not g.path_allowed("C:\\work\\alicefoo\\x", roots)
    assert g.path_allowed("Z:\\mnt\\projects\\bms\\cad\\x.SLDASM", roots)
    assert not g.path_allowed("\\\\server\\share\\x", roots)


def test_check_arguments_paths_pids_and_launch():
    roots = ["C:\\work\\alice"]
    owner = {111: "bob", 222: "alice"}.get
    g.check_arguments("solidworks_open_document", {"path": "C:\\work\\alice\\p.SLDPRT"}, roots, owner, "alice")
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_open_document", {"path": "C:\\Users\\x\\p.SLDPRT"}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_PATH_OUTSIDE_ROOTS"
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("x", {"nested": [{"paths": ["D:\\a"]}]}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_PATH_OUTSIDE_ROOTS"
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_exit_empty_session", {"process_id": 111}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_PROCESS_OWNED_BY_OTHER_CLIENT"
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_connect", {}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_CONNECT_REQUIRES_TARGET"
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_connect", {"launch_new_instance": True, "launch_mode": "com"}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_LAUNCH_REQUIRES_RECEIPT"
    g.check_arguments("solidworks_connect", {"launch_new_instance": True, "launch_mode": "executable",
                                             "startup_receipt_path": "C:\\work\\alice\\r.json"}, roots, owner, "alice")
    g.check_arguments("solidworks_connect", {"process_id": 222}, roots, owner, "alice")
    with pytest.raises(g.GuardError) as e:  # a process the gateway never handed to this client
        g.check_arguments("solidworks_connect", {"params": {"process_id": 333}}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_PROCESS_NOT_LEASED"
    # Real server calls arrive this way: everything inside params.
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_connect", {"params": {"launch_new_instance": True, "launch_mode": "com"}}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_LAUNCH_REQUIRES_RECEIPT"
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_connect", {"params": {}}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_CONNECT_REQUIRES_TARGET"
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_exit_empty_session", {"params": {"process_id": 111}}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_PROCESS_OWNED_BY_OTHER_CLIENT"
    g.check_arguments("solidworks_connect", {"params": {"process_id": 222}}, roots, owner, "alice")


def test_leases_survive_restart_but_not_pid_reuse(tmp_path):
    path = str(tmp_path / "leases.json")
    alive = {10: 1000.0, 20: 2000.0}
    leases = g.Leases(path, create_time=lambda pid: alive.get(pid))
    leases.claim(10, "alice")
    leases.claim(20, "bob")
    again = g.Leases(path, create_time=lambda pid: alive.get(pid))
    assert again.owner_of(10) == "alice" and again.owner_of(20) == "bob"
    alive[20] = 2500.0  # process 20 ended, its number went to another process
    alive.pop(10)        # process 10 ended
    third = g.Leases(path, create_time=lambda pid: alive.get(pid))
    assert third.owner_of(10) is None and third.owner_of(20) is None


def test_leases_one_owner_per_process_and_rebinding():
    leases = g.Leases(create_time=lambda pid: 1.0)
    leases.claim(10, "alice")
    with pytest.raises(g.GuardError):
        leases.claim(10, "bob")
    leases.claim(20, "alice")  # alice moves to another process: old lease dropped
    assert leases.owner_of(10) is None and leases.of_client("alice") == 20
    leases.release(20)
    assert leases.of_client("alice") is None


def test_check_arguments_node_limit():
    roots = ["C:\\work\\alice"]
    launch = {"params": {"launch_new_instance": True, "launch_mode": "executable",
                         "startup_receipt_path": "C:\\work\\alice\\r.json"}}
    leased = {10: "bob", 20: "carol"}
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_connect", launch, roots, leased.get, "alice", leased, 2)
    assert e.value.code == "GATEWAY_NODE_FULL"
    g.check_arguments("solidworks_connect", launch, roots, leased.get, "alice", leased, 3)
    g.check_arguments("solidworks_connect", launch, roots, leased.get, "alice", leased, 0)  # 0 = no limit
    mine = {10: "bob", 20: "alice"}  # a second launch would orphan alice's first SOLIDWORKS
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_connect", launch, roots, mine.get, "alice", mine, 0)
    assert e.value.code == "GATEWAY_ALREADY_HAS_SOLIDWORKS"
    with pytest.raises(g.GuardError) as e:  # launches still running for other clients count toward the limit
        g.check_arguments("solidworks_connect", launch, roots, {10: "bob"}.get, "alice", {10: "bob"}, 2, pending_launches=1)
    assert e.value.code == "GATEWAY_NODE_FULL"


def _write_clients(path, pairs):
    path.write_text(json.dumps({"clients": [{"name": n, "token_sha256": g.token_digest(t)} for n, t in pairs]}),
                    encoding="utf-8")


def test_clients_file_is_reloaded_and_revocation_stops_the_child(tmp_path):
    clients = tmp_path / "clients.json"
    _write_clients(clients, [("remote:s1", "tok-s1")])
    cfg = config(tmp_path)
    cfg.clients_file = str(clients)
    gw = g.Gateway(cfg)
    assert gw.client_for("Bearer tok-s1").name == "remote:s1"
    assert gw.client_for("Bearer tok-a").name == "alice"  # clients of the config itself stay
    assert gw.client_for("Bearer tok-s2") is None

    class FakeChild:
        stopped = False

        def stop(self):
            self.stopped = True

    child = FakeChild()
    gw.children["remote:s1"] = child
    _write_clients(clients, [("remote:s2", "tok-s2")])
    gw.refresh_clients(now=time.monotonic() + 10)
    assert gw.client_for("Bearer tok-s1") is None and child.stopped and "remote:s1" not in gw.children
    assert gw.client_for("Bearer tok-s2").name == "remote:s2"
    clients.write_text("{broken", encoding="utf-8")  # a bad edit keeps the previous clients
    gw.refresh_clients(now=time.monotonic() + 20)
    assert gw.client_for("Bearer tok-s2").name == "remote:s2" and gw.clients_error


def test_config_load_validates_clients(tmp_path):
    clients = tmp_path / "clients.json"
    _write_clients(clients, [("remote:s1", "tok-s1")])
    base = {"workspace_root": str(tmp_path / "w"), "child": {"command": "python"}, "clients_file": "clients.json",
            "clients": [{"name": "local", "token_sha256": g.token_digest("tok-l")}], "max_solidworks": 3}
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(base), encoding="utf-8")
    loaded = g.GatewayConfig.load(path)
    assert [c.name for c in loaded.clients] == ["local", "remote:s1"] and loaded.max_solidworks == 3
    for bad in ([{"name": "x y", "token_sha256": "0" * 64}], [{"name": "x", "token_sha256": "abc"}],
                [{"name": "remote:s1", "token_sha256": "0" * 64}], [{"name": "z", "token_sha256": g.token_digest("tok-s1")}]):
        path.write_text(json.dumps({**base, "clients": bad}), encoding="utf-8")
        with pytest.raises(ValueError):
            g.GatewayConfig.load(path)


def test_leases_drop_ended_processes():
    alive = {10: 1000.0, 20: 2000.0}
    leases = g.Leases(create_time=lambda pid: alive.get(pid))
    leases.claim(10, "alice")
    leases.claim(20, "bob")
    alive.pop(10)        # SOLIDWORKS of alice crashed
    alive[20] = 2600.0   # bob's PID now belongs to another process
    assert leases.snapshot() == {} and leases.of_client("alice") is None


def test_settings_change_during_a_call_waits_for_it(tmp_path):
    clients = tmp_path / "clients.json"
    _write_clients(clients, [("pc:a", "tok-pa")])
    cfg = config(tmp_path)
    cfg.clients_file = str(clients)
    gw = g.Gateway(cfg)

    class BusyChild:
        stopped = retire = False

        class lock:
            @staticmethod
            def locked():
                return True

        def stop(self):
            self.stopped = True

    child = BusyChild()
    gw.children["pc:a"] = child
    clients.write_text(json.dumps({"clients": [{"name": "pc:a", "token_sha256": g.token_digest("tok-pa"),
                                                "allow_drafts": True}]}), encoding="utf-8")
    gw.refresh_clients(now=time.monotonic() + 10)
    assert child.retire is True and child.stopped is False  # the draft or call in flight is not cut
    _write_clients(clients, [])  # revocation does not wait
    gw.refresh_clients(now=time.monotonic() + 20)
    assert child.stopped is True and "pc:a" not in gw.children


def test_drafts_are_decided_per_client(tmp_path):
    cfg = config(tmp_path)
    cfg.clients[0].allow_drafts = True
    cfg.child_env = {"SOLIDWORKS_MCP_ALLOW_DRAFTS": "1"}  # a node-wide setting must not enable drafts for everyone
    gw = g.Gateway(cfg)
    alice, bob = cfg.clients
    env_a, env_b = gw._params(alice).env, gw._params(bob).env
    assert env_a["SOLIDWORKS_MCP_ALLOW_DRAFTS"] == "1" and "SOLIDWORKS_MCP_ALLOW_DRAFTS" not in env_b
    assert env_a["SOLIDWORKS_MCP_DRAFTS_DIR"] == env_b["SOLIDWORKS_MCP_DRAFTS_DIR"]  # one journal per node
    assert not g.path_allowed(env_a["SOLIDWORKS_MCP_DRAFTS_DIR"] + "\\runs.jsonl", g.allowed_roots(cfg, alice))
    refused = asyncio.run(gw.call_tool(bob, "solidworks_run_draft", {"params": {"purpose": "x" * 20, "code": "def run(ctx): pass"}}))
    assert refused.isError and json.loads(refused.content[0].text)["error_code"] == "GATEWAY_DRAFTS_NOT_ALLOWED"
    with pytest.raises(ValueError):
        g.parse_clients([{"name": "c", "token_sha256": "0" * 64, "allow_drafts": "yes"}])


def test_changed_client_entry_restarts_its_server(tmp_path):
    clients = tmp_path / "clients.json"
    _write_clients(clients, [("pc:a", "tok-pa")])
    cfg = config(tmp_path)
    cfg.clients_file = str(clients)
    gw = g.Gateway(cfg)

    class FakeChild:
        stopped = False

        class lock:
            @staticmethod
            def locked():
                return False

        def stop(self):
            self.stopped = True

    child = FakeChild()
    gw.children["pc:a"] = child
    clients.write_text(json.dumps({"clients": [{"name": "pc:a", "token_sha256": g.token_digest("tok-pa"),
                                                "allow_drafts": True}]}), encoding="utf-8")
    gw.refresh_clients(now=time.monotonic() + 10)
    assert child.stopped and gw.client_for("Bearer tok-pa").allow_drafts is True


def test_guards_see_what_the_server_sees():
    import os
    ws = "C:\\work\\alice"
    roots = [ws]
    owner = {111: "bob"}.get
    os.environ.setdefault("USERPROFILE", "C:\\Users\\someone")
    # JSON text is parsed by FastMCP before validation: the guards must parse it too
    hidden = g.normalize_arguments({"params": '{"process_id": 111}'})
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_connect", hidden, roots, owner, "alice")
    assert e.value.code == "GATEWAY_PROCESS_OWNED_BY_OTHER_CLIENT"
    with pytest.raises(g.GuardError) as e:  # numbers as text are coerced by the server
        g.check_arguments("solidworks_exit_empty_session", {"params": {"process_id": "111"}}, roots, owner, "alice")
    assert e.value.code == "GATEWAY_PROCESS_OWNED_BY_OTHER_CLIENT"
    for path in ["..\\bob\\x.SLDPRT", "..", "\\Windows\\win.ini", "C:win.ini", "  C:\\Windows\\win.ini",
                 "//server/share/x", "~\\x", "%USERPROFILE%\\x", "sub\\..\\..\\bob\\x"]:
        with pytest.raises(g.GuardError) as e:
            g.check_arguments("solidworks_open_document", {"params": {"path": path}}, roots, owner, "alice")
        assert e.value.code == "GATEWAY_PATH_OUTSIDE_ROOTS", path
    for path in ["part.SLDPRT", "sub/x.step", "C:\\work\\alice\\a.SLDASM", "M3/M4"]:
        g.check_arguments("solidworks_open_document", {"params": {"path": path}}, roots, owner, "alice")
    g.check_arguments("solidworks_run_draft", {"params": {"code": "open('C:\\\\x')", "purpose": "see C:\\x"}}, roots, owner, "alice")


def test_workspace_names_and_client_folders():
    for bad in ("C:..\\x", "a:b", "\\\\s\\x", "/x", "a/ /b", "a/./b"):
        with pytest.raises(g.GuardError):
            g._safe_relative(bad)
    with pytest.raises(ValueError):
        g.merge_clients(g.parse_clients([{"name": "pc:a", "token_sha256": "1" * 64},
                                         {"name": "PC_a", "token_sha256": "2" * 64}]))


def test_leases_skip_bad_rows(tmp_path):
    path = tmp_path / "leases.json"
    path.write_text(json.dumps([{"pid": "x"}, {"client": "a"}, 7, {"pid": 10, "client": "alice", "create_time": 1.0}]))
    leases = g.Leases(str(path), create_time=lambda pid: 1.0)
    assert leases.owner_of(10) == "alice"


def test_safe_relative_names():
    assert g._safe_relative("a/b.step") == "a\\b.step"
    for bad in ("..\\x", "a\\..\\b", "C:\\x", "\\\\s\\x"):
        with pytest.raises(g.GuardError):
            g._safe_relative(bad)


@pytest.mark.skipif(not WIN, reason="workspace paths are Windows paths")
def test_workspace_upload_list_download(tmp_path):
    gw = g.Gateway(config(tmp_path))
    alice = gw.config.clients[0]
    data = b"STEP-DATA" * 1000
    up = gw.gateway_tool(alice, "workspace_upload", {"name": "in/part.step", "content_base64": base64.b64encode(data).decode()})
    assert Path(up["path"]).read_bytes() == data
    with pytest.raises(g.GuardError):
        gw.gateway_tool(alice, "workspace_upload", {"name": "in/part.step", "content_base64": "AA=="})
    listing = gw.gateway_tool(alice, "workspace_list", {"subdir": "in"})
    assert [e["name"] for e in listing["entries"]] == ["part.step"]
    down = gw.gateway_tool(alice, "workspace_download", {"path": "in/part.step"})
    assert base64.b64decode(down["content_base64"]) == data and down["eof"] is True
    bob = gw.config.clients[1]
    with pytest.raises(g.GuardError):
        gw.gateway_tool(bob, "workspace_download", {"path": up["path"]})


@pytest.mark.skipif(not WIN, reason="workspace paths are Windows paths")
def test_workspace_upload_in_parts(tmp_path):
    import hashlib
    gw = g.Gateway(config(tmp_path))
    alice = gw.config.clients[0]
    data = bytes(range(256)) * 20000  # 5 MB
    part = g.MAX_UPLOAD_PART_BYTES
    with pytest.raises(g.GuardError) as e:
        gw.gateway_tool(alice, "workspace_upload", {"name": "big.bin", "content_base64": base64.b64encode(data).decode()})
    assert e.value.code == "GATEWAY_UPLOAD_TOO_LARGE"
    chunks = [data[i:i + part] for i in range(0, len(data), part)]
    for i, chunk in enumerate(chunks):
        last = i == len(chunks) - 1
        answer = gw.gateway_tool(alice, "workspace_upload", {
            "name": "big.bin", "content_base64": base64.b64encode(chunk).decode(), "offset": i * part,
            "complete": last, **({"sha256": hashlib.sha256(data).hexdigest()} if last else {})})
    assert answer["bytes"] == len(data) and Path(answer["path"]).read_bytes() == data
    assert not Path(answer["path"] + ".part").exists()
    with pytest.raises(g.GuardError) as e:  # a gap in the offsets is refused
        gw.gateway_tool(alice, "workspace_upload", {"name": "gap.bin", "content_base64": "AAAA", "offset": 0, "complete": False})
        gw.gateway_tool(alice, "workspace_upload", {"name": "gap.bin", "content_base64": "AAAA", "offset": 10, "overwrite": True})
    assert e.value.code == "GATEWAY_UPLOAD_OFFSET"
    with pytest.raises(g.GuardError) as e:
        gw.gateway_tool(alice, "workspace_upload", {"name": "bad.bin", "content_base64": "AAAA", "sha256": "0" * 64})
    assert e.value.code == "GATEWAY_UPLOAD_CHECKSUM" and not Path(gw.config.workspace_root, "alice", "bad.bin").exists()


# ------------------------------------------------------------------ end to end over HTTP

def _free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@pytest.fixture
def running_gateway(tmp_path):
    import uvicorn
    gw = g.Gateway(config(tmp_path))
    gw.leases._create_time = lambda pid: 1.0  # the fake child reports PID 4242: treat it as a live process
    port = _free_port()
    server = uvicorn.Server(uvicorn.Config(g.build_app(gw), host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(300):
        if server.started:
            break
        time.sleep(0.1)
    assert server.started, "gateway did not start in 30 s"
    yield gw, f"http://127.0.0.1:{port}/mcp/"
    server.should_exit = True
    thread.join(timeout=20)


async def _session_calls(url, token, calls):
    from mcp import ClientSession
    from mcp.client.streamable_http import streamablehttp_client
    out = []
    async with streamablehttp_client(url, headers={"Authorization": f"Bearer {token}"}) as (r, w, _):
        async with ClientSession(r, w) as s:
            await s.initialize()
            tools = [t.name for t in (await s.list_tools()).tools]
            out.append(tools)
            for name, args in calls:
                res = await s.call_tool(name, args)
                out.append((res.isError, json.loads(res.content[0].text)))
    return out


@pytest.mark.skipif(not WIN, reason="workspace paths are Windows paths")
def test_two_clients_are_isolated_over_http(running_gateway):
    gw, url = running_gateway
    launch = {"params": {"launch_new_instance": True, "launch_mode": "executable",
                         "startup_receipt_path": str(Path(gw.config.workspace_root, "alice", "r.json"))}}
    a = asyncio.run(_session_calls(url, "tok-a", [("whoami", {}), ("solidworks_connect", launch)]))
    tools = a[0]
    assert {"whoami", "node_status", "workspace_upload"} <= set(tools)
    assert a[1][1]["client"] == "alice" and a[1][1]["workspace"].endswith("alice")
    assert a[2][1]["node"] and gw.leases.owner_of(4242) == "alice"
    b = asyncio.run(_session_calls(url, "tok-b", [
        ("whoami", {}),
        ("solidworks_connect", {"params": {"process_id": 4242}}),
        ("read_file", {"path": "C:\\Windows\\win.ini"}),
        ("node_status", {}),
    ]))
    assert b[1][1]["client"] == "bob" and b[1][1]["child_pid"] != a[1][1]["child_pid"]
    assert b[2][0] is True and b[2][1]["error_code"] == "GATEWAY_PROCESS_OWNED_BY_OTHER_CLIENT"
    assert b[3][0] is True and b[3][1]["error_code"] == "GATEWAY_PATH_OUTSIDE_ROOTS"
    assert b[4][1]["client"] == "bob" and b[4][1]["your_process_id"] is None
    again = asyncio.run(_session_calls(url, "tok-a", [("whoami", {})]))
    assert again[1][1]["child_pid"] == a[1][1]["child_pid"]  # reconnect reuses alice's server process
    gw.children["alice"].stop()  # idle stop or gateway restart: alice's server process is gone
    time.sleep(1)
    after = asyncio.run(_session_calls(url, "tok-a", [("whoami", {}), ("node_status", {})]))
    assert after[1][1]["child_pid"] != a[1][1]["child_pid"]
    assert after[2][1]["your_process_id"] == 4242 and after[2][1]["your_server_rebound"] == {"process_id": 4242, "ok": True}


@pytest.mark.skipif(not WIN, reason="workspace paths are Windows paths")
def test_stopped_or_crashed_server_ends_the_call_and_the_next_call_gets_a_new_one(running_gateway):
    gw, url = running_gateway
    first = asyncio.run(_session_calls(url, "tok-a", [("whoami", {})]))[1][1]["child_pid"]

    async def stop_during_slow_call():
        from mcp import ClientSession
        from mcp.client.streamable_http import streamablehttp_client
        async with streamablehttp_client(url, headers={"Authorization": "Bearer tok-a"}) as (r, w, _):
            async with ClientSession(r, w) as s:
                await s.initialize()
                async def stopper():
                    await anyio.sleep(1.5)
                    gw.children["alice"].stop()
                async with anyio.create_task_group() as tg:
                    tg.start_soon(stopper)
                    started = time.monotonic()
                    res = await s.call_tool("slow", {"seconds": 20})
                return res, time.monotonic() - started

    import anyio
    res, took = asyncio.run(stop_during_slow_call())
    assert res.isError and json.loads(res.content[0].text)["error_code"] == "GATEWAY_SERVER_STOPPED" and took < 10
    crashed = asyncio.run(_session_calls(url, "tok-a", [("crash", {}), ("whoami", {})]))
    assert crashed[1][0] is True and crashed[1][1]["error_code"] == "GATEWAY_SERVER_STOPPED"
    assert crashed[2][1]["child_pid"] not in (first, None)


@pytest.mark.skipif(not WIN, reason="workspace paths are Windows paths")
def test_binding_to_an_ended_process_is_dropped(running_gateway):
    gw, url = running_gateway
    launch = {"params": {"launch_new_instance": True, "launch_mode": "executable",
                         "startup_receipt_path": str(Path(gw.config.workspace_root, "alice", "r.json"))}}
    asyncio.run(_session_calls(url, "tok-a", [("solidworks_connect", launch)]))
    assert gw.children["alice"].bound_pid == 4242
    gw.leases._create_time = lambda pid: None  # SOLIDWORKS 4242 ended (or the number went to another process)
    after = asyncio.run(_session_calls(url, "tok-a", [("whoami", {}), ("whoami", {})]))
    assert after[1][0] is True and after[1][1]["error_code"] == "GATEWAY_PROCESS_GONE"
    assert after[2][0] is False and gw.leases.of_client("alice") is None


@pytest.mark.skipif(not WIN, reason="Windows Job Objects")
def test_process_started_by_a_client_server_survives_its_stop(running_gateway):
    gw, url = running_gateway
    started = asyncio.run(_session_calls(url, "tok-a", [("spawn_sleeper", {})]))
    pid = started[1][1]["process_id"]
    try:
        gw.children["alice"].stop()  # idle stop / revocation / gateway exit path of the child
        time.sleep(4)
        assert g.process_create_time(pid) is not None, "the grandchild died with the client's server (Job Object)"
    finally:
        import subprocess
        subprocess.run(["taskkill", "/PID", str(pid), "/F"], capture_output=True)


@pytest.mark.skipif(not WIN, reason="workspace paths are Windows paths")
def test_unknown_token_is_refused(running_gateway):
    import urllib.error
    import urllib.request
    _gw, url = running_gateway
    req = urllib.request.Request(url, data=b"{}", headers={"Authorization": "Bearer wrong", "Content-Type": "application/json"})
    status = None
    for _ in range(3):  # the 401 is sent before the body is read; Windows sometimes resets such a connection
        try:
            urllib.request.urlopen(req, timeout=10)
        except urllib.error.HTTPError as exc:
            status = exc.code
            break
        except ConnectionError:
            time.sleep(0.5)
    assert status == 401
