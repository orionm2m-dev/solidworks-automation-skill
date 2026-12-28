"""Shared HTTP gateway: clients by token, isolation, path and process guards, file exchange."""
import asyncio
import base64
import contextlib
import json
import os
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


def test_executable_path_of_the_clients_own_process_is_not_a_file_argument():
    roots, owner = ["C:\\work\\alice"], {222: "alice"}.get
    ask = lambda path: {"params": {"process_id": 222, "expected_executable_path": path}}  # noqa: E731
    g.check_arguments("solidworks_reconcile_owned_startup", ask("C:\\Program Files\\SW\\SLDWORKS.exe"), roots, owner, "alice")
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_reconcile_owned_startup", ask("C:\\Windows\\regedit.exe"), roots, owner, "alice")
    assert e.value.code == "GATEWAY_PATH_OUTSIDE_ROOTS"


def test_launch_over_a_failed_launch_says_how_to_go_on():
    launch = {"params": {"launch_new_instance": True, "launch_mode": "executable",
                         "startup_receipt_path": "C:\\work\\alice\\r.json"}}
    mine = {20: "alice"}
    with pytest.raises(g.GuardError) as e:
        g.check_arguments("solidworks_connect", launch, ["C:\\work\\alice"], mine.get, "alice", mine, 3, failed_launch=20)
    assert e.value.code == "GATEWAY_FAILED_LAUNCH_STILL_RUNNING" and "close_failed_launch(process_id=20)" in str(e.value)


def test_launch_is_proven_by_the_parent_process(monkeypatch):
    sw, other = "C:\\Program Files\\SW\\SLDWORKS.exe", "C:\\Windows\\explorer.exe"
    table = {70: (900.0, sw), 71: (1001.0, other), 72: (1002.0, sw), 73: (1005.0, sw), 74: (None, sw)}
    monkeypatch.setattr(g, "process_children", lambda parent: list(table) if parent == 5 else [])
    monkeypatch.setattr(g, "process_create_time", lambda pid: table[pid][0])
    monkeypatch.setattr(g, "process_image", lambda pid: table[pid][1])
    assert g.launched_by(5, 500.0, 1000.0) == 73  # the newest SOLIDWORKS of this server since the launch began
    table.pop(73)
    assert g.launched_by(5, 500.0, 1000.0) == 72
    table.pop(72)
    assert g.launched_by(5, 500.0, 1000.0) is None  # only an older one, another program and an ended one are left
    table[75] = (1003.0, sw)
    assert g.launched_by(5, 1004.0, 1000.0) is None  # started by an earlier process that had the server's number
    assert g.launched_by(6, 500.0, 1000.0) is None and g.launched_by(None, None, 1000.0) is None


def test_document_is_recognised_in_the_window_title():
    for title in ("SOLIDWORKS Design Premium 2026 SP4.1 - [Part1 *]", "SOLIDWORKS Design Premium 2026 SP4.1 - Деталь1"):
        assert g._DOCUMENT_TITLE.search(title), title
    for title in ("SOLIDWORKS Design Premium 2026 SP4.1", "splash", "SOLIDWORKS"):
        assert not g._DOCUMENT_TITLE.search(title), title


def test_failed_launch_lease_survives_restart_and_ends_on_attach(tmp_path):
    path, alive = str(tmp_path / "leases.json"), {10: 1000.0, 20: 2000.0}
    leases = g.Leases(path, create_time=alive.get)
    leases.claim(10, "alice", failed_launch=True)
    leases.claim(20, "bob")
    leases.begin_launch("carol", (5, 500.0))
    rows = json.loads(Path(path).read_text(encoding="utf-8"))
    assert [r["client"] for r in rows if "pid" in r] == ["bob"]  # an older release skips the other rows on rollback
    again = g.Leases(path, create_time=alive.get)
    assert again.failed_launch_of("alice") == 10 and again.of_client("alice") == 10 and again.failed_launch_of("bob") is None
    assert again.launch_of("carol")["server_pid"] == 5
    again.claim(10, "alice")  # attached after all
    assert again.failed_launch_of("alice") is None and g.Leases(path, create_time=alive.get).failed_launch_of("alice") is None
    again.claim(10, "alice", failed_launch=True)
    alive.pop(10)
    assert again.failed_launch_of("alice") is None and again.of_client("alice") is None


def test_launch_cut_off_by_a_restart_is_found_later(tmp_path, monkeypatch):
    now = time.time()
    alive, children = {5: now - 60}, []
    monkeypatch.setattr(g, "process_create_time", lambda pid: alive.get(pid))
    monkeypatch.setattr(g, "process_children", lambda parent: list(children))
    monkeypatch.setattr(g, "process_image", lambda pid: "C:\\SW\\SLDWORKS.exe")
    g.Gateway(config(tmp_path)).leases.begin_launch("alice", (5, now - 60))
    gw = g.Gateway(config(tmp_path))  # restarted while the launch was running
    gw.leases._create_time = lambda pid: alive.get(pid)
    launch = {"params": {"launch_new_instance": True, "launch_mode": "executable", "startup_receipt_path": "r.json"}}
    alice, bob = gw.config.clients
    answer = lambda client, name, args: json.loads(asyncio.run(gw.call_tool(client, name, args)).content[0].text)  # noqa: E731
    assert answer(alice, "solidworks_connect", launch)["error_code"] == "GATEWAY_LAUNCH_IN_PROGRESS"  # r1 may still start
    assert answer(alice, "node_status", {})["launch_in_progress"]["cut_off_from_gateway"] is True
    gw.config.max_solidworks = 1
    assert answer(bob, "solidworks_connect", launch)["error_code"] == "GATEWAY_NODE_FULL"  # it counts for the others
    alive[77] = time.time()
    children.append(77)
    gw._settle_interrupted()  # alice need not call again
    assert gw.leases.failed_launch_of("alice") == 77 and gw.leases.launch_of("alice") is None
    gw.leases.begin_launch("bob", (6, now))  # its server has ended without starting SOLIDWORKS
    children.clear()
    gw._settle_interrupted()
    assert gw.leases.launch_of("bob") is None and gw.leases.of_client("bob") is None


class FullDisk:
    def write(self, *_args):
        raise OSError(28, "No space left on device")

    flush = write


def test_full_disk_fails_no_call_and_does_not_stop_the_reaper(tmp_path, monkeypatch):
    gw = g.Gateway(config(tmp_path))
    monkeypatch.setattr(g.os, "replace", FullDisk().write)
    monkeypatch.setattr(g.sys, "stderr", FullDisk())  # the gateway log is on the same disk
    gw.leases.begin_launch("bob", (1, 1.0))

    async def reap():
        with g.anyio.move_on_after(1.0) as scope:
            await gw.reap_idle()
        return scope.cancelled_caught  # still running when the time was up

    assert asyncio.run(reap()) is True
    monkeypatch.setattr(gw, "_settle_interrupted", FullDisk().write)
    assert asyncio.run(reap()) is True
    gw.leases._create_time = lambda pid: 1.0
    gw.leases.claim(10, "alice")
    assert gw.leases.of_client("alice") == 10
    assert "No space left" in gw.gateway_tool(gw.config.clients[0], "node_status", {})["leases_not_saved"]
    monkeypatch.undo()
    gw.leases.claim(10, "alice")
    assert gw.leases.save_error is None


def test_launch_that_never_reached_the_server_leaves_nothing_behind(tmp_path, monkeypatch):
    gw = g.Gateway(config(tmp_path))
    launch = {"params": {"launch_new_instance": True, "launch_mode": "executable", "startup_receipt_path": "r.json"}}

    class Dead(g.Child):
        async def ready(self):
            return None

        async def call(self, name, _arguments):
            assert name == "solidworks_runtime_status"
            raise RuntimeError("no answer")

    async def child(client):
        return Dead(client, None)

    monkeypatch.setattr(gw, "child", child)
    begin = gw.leases.begin_launch
    for broken in (None, lambda *_args: (begin("alice", (g.os.getpid(), 1.0)), 1 / 0)):
        if broken:  # the record is there, the call was not sent
            monkeypatch.setattr(gw, "_identify", lambda _child: asyncio.sleep(0))
            monkeypatch.setattr(gw.leases, "begin_launch", broken)
        try:
            asyncio.run(gw.call_tool(gw.config.clients[0], "solidworks_connect", launch))
        except ZeroDivisionError:
            pass
        assert not gw.launching and gw.leases.launch_of("alice") is None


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


def test_status_shows_reserved_memory_without_naming_other_clients(tmp_path, monkeypatch):
    gw = g.Gateway(config(tmp_path))
    alice, bob = gw.config.clients
    gw.leases._create_time = lambda pid: 1.0
    gw.leases.claim(11, "alice")
    gw.leases.claim(22, "bob")
    reserved = {11: 9.9, 22: 23.9, 33: None}
    monkeypatch.setattr(g, "process_reserved_gb", lambda pid: reserved[pid])
    monkeypatch.setattr(g, "solidworks_processes", lambda leases, caller: [
        {"process_id": pid, "owner": "you" if leases.get(pid) == caller else "other_client" if pid in leases else "not_leased"}
        for pid in (11, 22, 33)])
    seen = gw.gateway_tool(alice, "node_status", {})
    assert seen["solidworks_memory"] == [
        {"owner": "other_client", "reserved_gb": 23.9, "restart_advised": True},
        {"owner": "you", "process_id": 11, "reserved_gb": 9.9, "restart_advised": False},
        {"owner": "not_leased", "reserved_gb": None, "restart_advised": False}]
    assert "solidworks_memory_warning" not in seen and "bob" not in json.dumps(seen) and "22" not in json.dumps(seen["solidworks_memory"])
    warned = gw.gateway_tool(bob, "node_status", {})["solidworks_memory_warning"]
    assert warned["process_id"] == 22 and warned["reserved_gb"] == 23.9 and "solidworks_exit_empty_session" in warned["advice"]
    # Waiting is right only once ExitApp was called; after a refusal (open documents) the process never ends by itself.
    assert "If it answered exit_not_observed, SOLIDWORKS is already ending: do not repeat it" in warned["advice"]
    reserved[11] = 10.0  # the limit itself counts
    assert gw._memory_note("alice")["solidworks_memory_warning"]["limit_gb"] == 10
    gw.config.solidworks_memory_warn_gb = 0
    assert gw._memory_note("bob") == {}
    assert not any(r["restart_advised"] for r in gw.gateway_tool(bob, "node_status", {})["solidworks_memory"])


def _answer(text, structured):
    return g.types.CallToolResult(content=[g.types.TextContent(type="text", text=text)], structuredContent=structured)


def test_notes_reach_clients_that_show_only_structured_content():
    notes = {"solidworks_memory_warning": {"process_id": 7}}
    body = json.dumps({"status": "ok", "имя": "деталь"}, ensure_ascii=False)
    done = g._annotate(_answer(body, {"result": body}), "node-1", "alice", notes)
    assert json.loads(done.structuredContent["result"]) == json.loads(done.content[0].text) == {
        "status": "ok", "имя": "деталь", "node": "node-1", **notes}
    text = g._annotate(_answer("| a |", {"result": "| a |"}), "node-1", "alice", notes)  # a markdown answer
    assert text.content[0].text == "| a |" and json.loads(text.content[1].text) == notes
    assert text.structuredContent["result"].startswith("| a |\n\n") and "solidworks_memory_warning" in text.structuredContent["result"]
    quiet = g._annotate(_answer("| a |", {"result": "| a |"}), "node-1", "alice")
    assert quiet.structuredContent == {"result": "| a |"} and len(quiet.content) == 1
    for other in (None, {"result": 5}, {"result": "[1]"}, {"result": "x", "more": 1}, {"rows": []}):  # their schema is not ours
        assert g._annotate(_answer(body, other), "node-1", "alice", notes).structuredContent == other


@pytest.mark.skipif(not WIN, reason="reads a Windows process")
def test_reserved_memory_of_a_process_is_read_and_grows(tmp_path):
    before = g.process_reserved_gb(os.getpid())
    block = bytearray(300 * 1024 * 1024)
    grown = g.process_reserved_gb(os.getpid()) - before  # 0.29 GiB, both readings rounded to 0.1
    assert 0 <= before < 20 and 0.15 < grown < 0.45 and len(block)
    assert g.process_reserved_gb(0) is None


def test_config_load_validates_clients(tmp_path):
    clients = tmp_path / "clients.json"
    _write_clients(clients, [("remote:s1", "tok-s1")])
    base = {"workspace_root": str(tmp_path / "w"), "child": {"command": "python"}, "clients_file": "clients.json",
            "clients": [{"name": "local", "token_sha256": g.token_digest("tok-l")}], "max_solidworks": 3}
    path = tmp_path / "gateway.json"
    path.write_text(json.dumps(base), encoding="utf-8")
    loaded = g.GatewayConfig.load(path)
    assert [c.name for c in loaded.clients] == ["local", "remote:s1"] and loaded.max_solidworks == 3
    assert loaded.solidworks_memory_warn_gb == 10
    path.write_text(json.dumps({**base, "solidworks_memory_warn_gb": 0}), encoding="utf-8")
    assert g.GatewayConfig.load(path).solidworks_memory_warn_gb == 0
    for wrong in (-1, "nan", "inf"):
        path.write_text(json.dumps({**base, "solidworks_memory_warn_gb": wrong}), encoding="utf-8")
        with pytest.raises(ValueError, match="solidworks_memory_warn_gb"):
            g.GatewayConfig.load(path)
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
def test_two_clients_are_isolated_over_http(running_gateway, monkeypatch):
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
    monkeypatch.setattr(g, "process_reserved_gb", lambda pid: 12.5)
    heavy = asyncio.run(_session_calls(url, "tok-a", [("whoami", {})]))[1][1]
    assert heavy["client"] == "alice" and heavy["solidworks_memory_warning"]["process_id"] == 4242
    light = asyncio.run(_session_calls(url, "tok-b", [("whoami", {})]))[1][1]
    assert "solidworks_memory_warning" not in light  # another client's process is not its business
    monkeypatch.undo()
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


class RawClient:
    """MCP over plain HTTP: one connection per request, which a test can cut at any moment."""

    def __init__(self, url, token):
        import http.client
        from urllib.parse import urlsplit
        self.http, self.parts, self.session = http.client, urlsplit(url), None
        self.headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json",
                        "Accept": "application/json, text/event-stream"}
        conn, response = self.post({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {
            "protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": {"name": "t", "version": "1"}}})
        self.headers["Mcp-Session-Id"] = response.getheader("Mcp-Session-Id")
        self.capabilities = self.answer(conn, response)["result"]["capabilities"]
        conn, response = self.post({"jsonrpc": "2.0", "method": "notifications/initialized"})
        conn.close()

    def post(self, message, key=None):
        conn = self.http.HTTPConnection(self.parts.hostname, self.parts.port, timeout=60)
        conn.request("POST", self.parts.path, body=json.dumps(message),
                     headers={**self.headers, **({"Idempotency-Key": key} if key else {})})
        return conn, conn.getresponse()

    @staticmethod
    def answer(conn, response):
        with contextlib.closing(conn):
            for line in response:
                if line.startswith(b"data:") and line[5:].strip():
                    return json.loads(line[5:])

    def start(self, ident, name, arguments=None, key=None):
        return self.post({"jsonrpc": "2.0", "id": ident, "method": "tools/call",
                          "params": {"name": name, "arguments": arguments or {}}}, key)

    def call(self, ident, name, arguments=None, key=None):
        message = self.answer(*self.start(ident, name, arguments, key))
        assert message["id"] == ident
        return json.loads(message["result"]["content"][0]["text"])


def test_a_repeat_with_the_key_of_a_call_gets_its_answer_and_does_not_run_it_again(running_gateway):
    _gw, url = running_gateway
    client = RawClient(url, "tok-a")
    assert client.capabilities["experimental"]["idempotentCalls"]["header"] == "Idempotency-Key"
    conn, _response = client.start(1, "add_line", {"seconds": 2}, key="k1")
    time.sleep(0.7)
    conn.close()                                                         # the tunnel broke during the call
    assert client.call(2, "add_line", {"seconds": 2}, key="k1")["lines"] == 1    # still running: the same call is awaited
    assert client.call(3, "add_line", {"seconds": 2}, key="k1")["lines"] == 1    # finished: its answer
    assert client.call(4, "add_line", key="k2")["lines"] == 2            # a key the gateway has not seen: an ordinary call
    assert client.call(5, "add_line")["lines"] == 3                      # without a key nothing is remembered for a repeat
    assert client.call(6, "add_line")["lines"] == 4
    assert client.call(7, "add_line", {"seconds": 1}, key="k1")["error_code"] == "GATEWAY_CALL_KEY_REUSED"
    assert RawClient(url, "tok-b").call(1, "add_line", {"seconds": 2}, key="k1")["lines"] == 1   # keys are per client


def test_last_calls_are_shown_to_their_client(running_gateway):
    _gw, url = running_gateway
    client = RawClient(url, "tok-a")
    client.call(1, "add_line")
    conn, _response = client.start(2, "slow", {"seconds": 3})
    time.sleep(0.7)
    running = client.call(3, "node_status")["your_last_calls"]
    assert [(c["tool"], c["outcome"]) for c in running] == [("add_line", "ok"), ("slow", "running")]
    conn.close()
    RawClient(url, "tok-a").call(1, "whoami")
    after = client.call(4, "node_status")["your_last_calls"]
    assert [(c["tool"], c["outcome"]) for c in after] == [("add_line", "ok"), ("slow", "ok"), ("whoami", "ok")]
    assert after[1]["seconds"] >= 3
    assert "your_last_calls" not in RawClient(url, "tok-b").call(1, "node_status")


def test_cancelling_a_call_that_cannot_be_interrupted_leaves_the_session_alive(running_gateway, monkeypatch):
    gw, url = running_gateway
    tool = gw.gateway_tool
    monkeypatch.setattr(gw, "gateway_tool", lambda *args: (time.sleep(1), tool(*args))[1])
    client = RawClient(url, "tok-a")
    long_call = client.start(1, "add_line", {"seconds": 3}, key="k1")
    status, _response = client.start(2, "node_status")
    client.post({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 2}})[0].close()
    assert json.loads(client.answer(*long_call)["result"]["content"][0]["text"])["lines"] == 1
    status.close()
    assert client.call(3, "node_status")["your_last_calls"][0]["outcome"] == "ok"


def test_restart_server_frees_a_client_from_a_call_of_a_lost_session(running_gateway):
    _gw, url = running_gateway
    lost = RawClient(url, "tok-a")
    before = lost.call(1, "whoami")["child_pid"]
    lost.start(2, "slow", {"seconds": 50}, key="k")[0].close()              # its bridge was killed: no DELETE
    time.sleep(0.5)
    client, started = RawClient(url, "tok-a"), time.monotonic()
    waiting = client.start(9, "add_line")
    time.sleep(0.3)
    assert client.call(1, "restart_server")["server_ended"] is True
    assert "was not sent" in client.answer(*waiting)["result"]["content"][0]["text"]
    assert client.call(2, "whoami")["child_pid"] != before and time.monotonic() - started < 20
    ended = [c for c in client.call(3, "node_status")["your_last_calls"] if c["tool"] == "slow"]
    assert [c["outcome"] for c in ended] == ["error"] and "check the document" in ended[0]["message"]
    assert RawClient(url, "tok-b").call(1, "restart_server")["server_ended"] is False    # only one's own server


def test_a_new_server_knows_its_process_before_solidworks_answers_again(running_gateway):
    gw, url = running_gateway
    client = RawClient(url, "tok-a")
    workspace = Path(client.call(1, "whoami")["workspace"])
    gw.leases.claim(4242, "alice")
    (workspace / "busy.flag").write_text("")                                # a dialog is open, a call hangs in it
    client.call(2, "restart_server")
    assert client.call(3, "whoami")["pid_env"] == "4242"                    # attached by COM or not, it is the client's process
    assert client.call(4, "node_status")["your_server_rebound"]["ok"] is False
    assert client.call(5, "solidworks_recover")["process_id"] == 4242       # not held up by another attempt to attach
    client.call(6, "whoami")
    assert client.call(7, "node_status")["your_server_rebound"] == {"process_id": 4242, "ok": True}    # tried again


def test_listing_tools_ends_when_the_server_is_ended_meanwhile(running_gateway):
    gw, url = running_gateway
    client = RawClient(url, "tok-a")
    gw.tools_cache = None
    listing = client.post({"jsonrpc": "2.0", "id": 1, "method": "tools/list"})
    client.call(2, "restart_server")
    assert client.answer(*listing)["id"] == 1                               # an error or, from a new server, the list


def test_an_mcp_session_outlives_the_longest_call(monkeypatch, tmp_path):
    """The library ends a session without requests after half an hour, together with the call that still runs in it."""
    from mcp.server import streamable_http_manager
    seen = {}
    monkeypatch.setattr(streamable_http_manager, "StreamableHTTPSessionManager", lambda **options: seen.update(options))
    g.build_app(g.Gateway(g.GatewayConfig(clients=[], workspace_root=str(tmp_path), child_command="x", child_args=[])))
    assert g.KEPT_KEYS_SECONDS - 3600 > seen["session_idle_timeout"] > 86400     # a known session never meets a forgotten key


def test_a_running_call_stays_in_the_list_and_the_last_to_finish_is_the_last_to_leave():
    async def main():
        calls, go = g.Calls(), asyncio.Event()

        async def slow():
            await go.wait()
            return g._json_result({"status": "error", "message": "no"})

        async def quick():
            return g._json_result({"status": "ok"})

        task = asyncio.create_task(calls.run("alice", "slow", "render", {}, slow))
        await asyncio.sleep(0)
        for i in range(12):
            await calls.run("alice", f"q{i}", "workspace_upload", {}, quick)
        assert [c["outcome"] for c in calls.last("alice")] == ["running"] + ["ok"] * g.LAST_CALLS
        go.set()
        await task
        assert [(c["tool"], c["outcome"]) for c in calls.last("alice")][0] == ("render", "error")
        assert len(calls.last("alice")) == g.LAST_CALLS
        again = await calls.run("alice", "slow", "render", {}, quick)     # many calls finished meanwhile: still there
        assert g._json_object(again)["message"] == "no"

    asyncio.run(main())


def test_answers_are_kept_for_a_while_and_a_key_longer(monkeypatch):
    calls, ran = g.Calls(), []

    async def run():
        ran.append(1)
        return g._json_result({"status": "ok", "n": len(ran)})

    async def main():
        for i in range(3):
            await calls.run("alice", f"k{i}", "add_line", {}, run)
        assert g._json_object(await calls.run("alice", "k0", "add_line", {}, run))["n"] == 1
        monkeypatch.setattr(g, "KEPT_ANSWERS_BYTES", 2 * calls.keyed["alice", "k0"].size() + 1)
        calls.forget_old()
        with pytest.raises(g.GuardError, match="GATEWAY_ANSWER_NOT_KEPT.*outcome: ok"):
            await calls.run("alice", "k0", "add_line", {}, run)
        monkeypatch.setattr(g, "KEPT_ANSWERS_BYTES", 1)
        calls.forget_old()                                                # the newest answer is kept whatever its size
        assert [r.result is None for r in calls.keyed.values()] == [True, True, False]
        record = calls.keyed["alice", "k2"]
        record.finished -= g.KEPT_ANSWERS_SECONDS + 1
        calls.forget_old()
        with pytest.raises(g.GuardError, match="GATEWAY_ANSWER_NOT_KEPT"):
            await calls.run("alice", "k2", "add_line", {}, run)
        record.result = g._json_result({})
        record.finished -= g.KEPT_KEYS_SECONDS
        calls.forget_old()
        assert ("alice", "k2") not in calls.keyed and record.result is None

    asyncio.run(main())
    assert len(ran) == 3


def test_a_cancelled_call_is_not_run_again_by_its_key():
    calls, started = g.Calls(), []

    async def main():
        import anyio

        async def run():
            started.append(1)
            await anyio.sleep(30)

        async with anyio.create_task_group() as tg:
            tg.start_soon(calls.run, "alice", "k", "slow", {}, run)
            await anyio.sleep(0.05)
            tg.cancel_scope.cancel()
        with pytest.raises(g.GuardError, match="GATEWAY_CALL_CUT_OFF"):
            await calls.run("alice", "k", "slow", {}, run)

    asyncio.run(main())
    assert len(started) == 1 and calls.last("alice")[0]["outcome"] == "cut off"


def _failing_launch(gw, name, wait=0, kind=2010):
    return {"params": {"launch_new_instance": True, "launch_mode": "executable", "version": kind, "wait_seconds": wait,
                       "startup_receipt_path": str(Path(gw.config.workspace_root, "alice", name))}}


@pytest.fixture
def python_as_solidworks(running_gateway, monkeypatch):
    """The fake SOLIDWORKS of the echo child is a Python process."""
    gw, _url = running_gateway
    gw.leases._create_time = g.process_create_time
    monkeypatch.setattr(g, "SOLIDWORKS_IMAGE", Path(sys.executable).name.lower())
    monkeypatch.setattr(g, "window_titles", lambda _pid: ["SOLIDWORKS Premium 2026"])


@pytest.mark.skipif(not WIN, reason="Windows processes")
def test_failed_launch_stays_with_its_client_and_can_be_closed(running_gateway, python_as_solidworks, monkeypatch):
    gw, url = running_gateway
    out = asyncio.run(_session_calls(url, "tok-a", [
        ("solidworks_connect", _failing_launch(gw, "r1.json")), ("node_status", {}),
        ("solidworks_connect", _failing_launch(gw, "r2.json"))]))
    assert "close_failed_launch" in out[0]
    assert out[1][1]["error_code"] == "SW_EXECUTABLE_LAUNCH_UNCERTAIN"
    pid = out[1][1]["your_failed_launch"]["process_id"]
    assert out[2][1]["your_failed_launch"]["process_id"] == pid == out[2][1]["your_process_id"]
    assert out[3][1]["error_code"] == "GATEWAY_FAILED_LAUNCH_STILL_RUNNING"
    other = asyncio.run(_session_calls(url, "tok-b", [("close_failed_launch", {"process_id": pid})]))
    assert other[1][0] is True and other[1][1]["error_code"] == "GATEWAY_NOT_A_FAILED_LAUNCH"
    for titles, code in ((["SOLIDWORKS Premium 2026 - Part1"], "GATEWAY_PROCESS_HAS_DOCUMENT"), (None, "GATEWAY_STATE_UNKNOWN")):
        monkeypatch.setattr(g, "window_titles", lambda _pid, t=titles: t)
        refused = asyncio.run(_session_calls(url, "tok-a", [("close_failed_launch", {"process_id": pid})]))
        assert refused[1][1]["error_code"] == code and g.process_create_time(pid) is not None
    monkeypatch.setattr(g, "window_titles", lambda _pid: [])
    closed = asyncio.run(_session_calls(url, "tok-a", [("close_failed_launch", {"params": {"process_id": pid}}), ("node_status", {})]))
    assert closed[1][1]["status"] == "ok" and closed[1][1]["process_exit_verified"] is True
    assert g.process_create_time(pid) is None and "your_failed_launch" not in closed[2][1]


def test_process_still_being_taken_down_is_reported_as_closed(tmp_path, monkeypatch):
    gw = g.Gateway(config(tmp_path))
    gw.leases._create_time = lambda pid: 1.0
    gw.leases.claim(77, "alice", failed_launch=True)
    monkeypatch.setattr(g, "window_titles", lambda _pid: [])
    monkeypatch.setattr(g, "end_process", lambda pid, created: False)
    out = gw.close_failed_launch("alice", 77)
    assert out["status"] == "ok" and out["process_exit_verified"] is False and "launch again" in out["message"]
    assert gw.leases.of_client("alice") is None


@pytest.mark.skipif(not WIN, reason="Windows processes")
def test_receipt_naming_a_foreign_process_gives_nothing(running_gateway, python_as_solidworks):
    import os
    import subprocess
    gw, url = running_gateway
    foreign = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    os.environ["ECHO_FOREIGN_PID"] = str(foreign.pid)
    try:
        out = asyncio.run(_session_calls(url, "tok-a", [
            ("solidworks_connect", _failing_launch(gw, "r1.json", kind=2011)), ("close_failed_launch", {"process_id": foreign.pid}),
            ("node_status", {})]))
        assert "your_failed_launch" not in out[1][1] and out[2][1]["error_code"] == "GATEWAY_NOT_A_FAILED_LAUNCH"
        assert out[3][1]["your_process_id"] is None and "launch_in_progress" not in out[3][1] and foreign.poll() is None
    finally:
        os.environ.pop("ECHO_FOREIGN_PID")
        foreign.kill()


@pytest.mark.skipif(not WIN, reason="Windows processes")
def test_failed_launch_that_is_attached_after_all_is_an_ordinary_one(running_gateway, python_as_solidworks):
    gw, url = running_gateway
    for attach in (("solidworks_connect", "params"), ("work_in", None)):  # a connect, or any answer from that process
        pid = asyncio.run(_session_calls(url, "tok-a", [("solidworks_connect", _failing_launch(gw, "r1.json"))]))[1][1]["your_failed_launch"]["process_id"]
        try:
            args = {"params": {"process_id": pid}} if attach[1] else {"process_id": pid}
            looked = asyncio.run(_session_calls(url, "tok-a", [("look_at", {"process_id": pid})]))
            assert looked[1][1]["process_id"] == pid == gw.leases.failed_launch_of("alice")  # seen, not attached
            out = asyncio.run(_session_calls(url, "tok-a", [(attach[0], args), ("close_failed_launch", {"process_id": pid})]))
            assert out[1][1]["status"] == "ok" and gw.leases.owner_of(pid) == "alice"
            assert out[2][1]["error_code"] == "GATEWAY_NOT_A_FAILED_LAUNCH" and g.process_create_time(pid) is not None
        finally:
            g.end_process(pid, g.process_create_time(pid))


@pytest.mark.skipif(not WIN, reason="Windows processes")
def test_hung_launch_is_shown_and_can_be_ended(running_gateway, python_as_solidworks, monkeypatch):
    gw, url = running_gateway

    async def scenario():
        first = asyncio.create_task(_session_calls(url, "tok-a", [("solidworks_connect", _failing_launch(gw, "r1.json", kind=2012))]))
        for _ in range(300):  # until the first launch has started its process
            if Path(gw.config.workspace_root, "alice", "r1.json").exists():
                break
            await asyncio.sleep(0.1)
        started = time.monotonic()
        second = await _session_calls(url, "tok-a", [("solidworks_connect", _failing_launch(gw, "r2.json")), ("node_status", {})])
        took = time.monotonic() - started
        pid = second[2][1]["launch_in_progress"]["process_id"]
        early = await _session_calls(url, "tok-a", [("close_failed_launch", {"process_id": pid})])
        monkeypatch.setattr(g, "STUCK_LAUNCH_MARGIN_SECONDS", 0.0)
        ended = await _session_calls(url, "tok-a", [("close_failed_launch", {"process_id": pid})])
        return second, took, early, ended, await asyncio.wait_for(first, 20)

    second, took, early, ended, first = asyncio.run(scenario())
    assert second[1][1]["error_code"] == "GATEWAY_LAUNCH_IN_PROGRESS" and took < 5
    assert early[1][1]["error_code"] == "GATEWAY_LAUNCH_IN_PROGRESS" and ended[1][1]["status"] == "ok"
    assert first[1][1]["error_code"] == "SW_EXECUTABLE_LAUNCH_UNCERTAIN" and "your_failed_launch" not in first[1][1]
    assert not gw.launching and gw.leases.launch_of("alice") is None and gw.leases.of_client("alice") is None


@pytest.mark.skipif(not WIN, reason="Windows processes")
def test_end_process_refuses_a_reused_number_or_another_program(monkeypatch):
    import subprocess
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
    try:
        created = g.process_create_time(proc.pid)
        with pytest.raises(g.GuardError) as e:
            g.end_process(proc.pid, created)  # a Python, not SLDWORKS.exe
        assert e.value.code == "GATEWAY_PROCESS_CHANGED"
        monkeypatch.setattr(g, "SOLIDWORKS_IMAGE", Path(sys.executable).name.lower())
        with pytest.raises(g.GuardError):
            g.end_process(proc.pid, created - 100)
        assert proc.poll() is None
        assert g.end_process(proc.pid, created) is True
    finally:
        proc.kill()


_PRIORITIES = """
import ctypes, subprocess, sys
from ctypes import wintypes as w
k, nt, me = ctypes.WinDLL("kernel32"), ctypes.WinDLL("ntdll"), w.HANDLE(-1)
def read():
    disk, memory = w.ULONG(), w.ULONG()
    nt.NtQueryInformationProcess(me, 33, ctypes.byref(disk), 4, None)
    k.GetProcessInformation(me, 0, ctypes.byref(memory), 4)
    return [k.GetPriorityClass(me), disk.value, memory.value]
if sys.argv[1] == "read":
    print(read())
else:
    disk, memory = w.ULONG(1), w.ULONG(2)
    nt.NtSetInformationProcess(me, 33, ctypes.byref(disk), 4)
    k.SetProcessInformation(me, 0, ctypes.byref(memory), 4)
    print(read())
    if sys.argv[1] == "leave":
        sys.path.insert(0, sys.argv[2])
        import client_gateway
        print(client_gateway.leave_background_priority())
    print(subprocess.run([sys.executable, __file__, "read"], capture_output=True, text=True).stdout.strip())
"""


@pytest.mark.skipif(not WIN, reason="Windows process priorities")
@pytest.mark.parametrize("mode, expected", [
    ("stay", ["[16384, 1, 2]", "[16384, 1, 2]"]),            # what a scheduled task hands down to its children
    ("leave", ["[16384, 1, 2]", "[]", "[32, 2, 5]"])])
def test_processes_started_by_the_gateway_leave_the_background_priority(tmp_path, mode, expected):
    import subprocess
    script = tmp_path / "priorities.py"
    script.write_text(_PRIORITIES, encoding="utf-8")
    run = subprocess.run([sys.executable, str(script), mode, str(Path(g.__file__).parent)], capture_output=True, text=True,
                         timeout=60, creationflags=subprocess.BELOW_NORMAL_PRIORITY_CLASS)
    assert run.stdout.split("\n")[:-1] == expected, run.stderr


def test_leaving_the_background_priority_does_nothing_elsewhere(monkeypatch):
    monkeypatch.setattr(g.sys, "platform", "linux")
    assert g.leave_background_priority() == []
