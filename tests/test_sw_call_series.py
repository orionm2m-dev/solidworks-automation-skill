"""CommandInProgress: стоит, пока идёт вызов инструмента, и снят после него при любом исходе (без SolidWorks)."""
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
import server  # noqa: E402


class SolidWorks:
    """Помнит каждую запись признака; refuse — запись не проходит (процесс завершился)."""

    def __init__(self, pid=11, refuse=False):
        self.__dict__.update(GetProcessID=pid, refuse=refuse, written=[], exits=0)

    def __setattr__(self, name, value):
        assert name == "CommandInProgress"
        self.written.append(value)
        if self.refuse:
            raise RuntimeError("RPC server is unavailable")


@pytest.fixture
def bound(monkeypatch):
    def bind(*sessions):
        queue = list(sessions)
        server._load_automation_modules()
        for name, value in {"_connect_solidworks_backend": lambda **_k: ((queue.pop(0) if len(queue) > 1 else queue[0]), False),
                            "_selected_process_id": None, "_coinitialize": lambda: None,
                            "solidworks_operation_lock": lambda *_a, **_k: nullcontext()}.items():
            monkeypatch.setattr(server, name, value)
        return sessions[0]

    monkeypatch.setenv("SOLIDWORKS_MCP_PROCESS_ID", "0")  # сервер меняет переменную, после теста она вернётся
    monkeypatch.delenv("SOLIDWORKS_MCP_CALL_SERIES", raising=False)
    monkeypatch.setattr(server, "_runtime_identity", SimpleNamespace(assert_current=lambda: {}))
    yield bind
    assert server._call_series == {}


def call(operation):
    return json.loads(server._run_locked(operation, server.ResponseFormat.JSON))


def test_flag_is_set_once_per_tool_call_and_taken_off_after_it(bound):
    sw, during = bound(SolidWorks()), []

    def op():
        server.connect_solidworks()
        server.connect_solidworks()
        during.extend(sw.written)
        return {"status": "ok"}

    assert call(op)["status"] == "ok"
    assert during == [True] and sw.written == [True, False]
    call(op)
    assert sw.written == [True, False, True, False]


def test_flag_is_taken_off_when_the_tool_fails(bound):
    sw = bound(SolidWorks())

    def op():
        server.connect_solidworks()
        raise RuntimeError("boom")

    assert call(op)["status"] == "error"
    assert sw.written == [True, False]


def test_every_process_of_one_call_is_released(bound):
    first, second = SolidWorks(11), SolidWorks(12)
    bound(first, second)

    def op():
        server.connect_solidworks()
        server.connect_solidworks(process_id=12)
        return {"status": "ok"}

    assert call(op)["status"] == "ok"
    assert first.written == second.written == [True, False]


def test_refused_flag_does_not_change_the_answer(bound):
    sw = bound(SolidWorks(refuse=True))
    assert call(lambda: server.connect_solidworks() and {"status": "ok"})["status"] == "ok"
    assert sw.written == [True, False]


@pytest.mark.parametrize("value, written", [("0", []), (" 0 ", []), ("1", [True, False]), ("", [True, False])])
def test_switch(bound, monkeypatch, value, written):
    sw = bound(SolidWorks())
    monkeypatch.setenv("SOLIDWORKS_MCP_CALL_SERIES", value)
    call(lambda: server.connect_solidworks() and {"status": "ok"})
    assert sw.written == written


def test_connection_outside_a_tool_call_leaves_the_flag_alone(bound):
    sw = bound(SolidWorks())
    server.connect_solidworks()
    assert sw.written == []


def test_exit_tool_takes_the_flag_off_before_exit(bound, monkeypatch):
    from scripts import sw_exit_empty
    sw, seen = bound(SolidWorks()), []
    monkeypatch.setattr(server, "_selected_process_id", 11)
    monkeypatch.setattr(sw_exit_empty, "exit_empty_session", lambda *_a, **_k: seen.extend(sw.written) or {"process_exit_verified": True})
    answer = json.loads(server.solidworks_exit_empty_session(server.SolidWorksExitEmptySessionInput(process_id=11)))
    assert answer["process_exit_verified"] and seen == [True, False] == sw.written
