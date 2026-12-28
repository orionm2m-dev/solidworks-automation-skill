"""CommandInProgress: стоит, пока идёт вызов инструмента, и снят после него при любом исходе (без SolidWorks)."""
import json
import sys
from contextlib import nullcontext
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
import server  # noqa: E402
from scripts import sw_call_series as series  # noqa: E402


GONE, REJECTED = -2147023174, -2147418111      # процесс завершился; открыто меню или окно


class ComError(Exception):
    def __init__(self, hresult):
        super().__init__(hresult, "text", None, None)
        self.hresult = hresult


class SolidWorks:
    """Признак — счётчик, как в SolidWorks 2026: каждая True прибавляет единицу, False убавляет до нуля.
    refuse — код ошибки, times — сколько раз подряд снятие не проходит, left — что оставил прерванный клиент."""

    def __init__(self, pid=11, refuse=None, times=10 ** 6, left=0):
        self.__dict__.update(GetProcessID=pid, refuse=refuse, times=times, written=[], count=left)

    def __getattr__(self, name):
        assert name == "CommandInProgress"
        return self.count > 0

    def __setattr__(self, name, value):
        assert name == "CommandInProgress"
        self.written.append(value)
        if self.refuse and not value and self.written.count(False) <= self.times:
            raise ComError(self.refuse)
        self.__dict__["count"] = max(0, self.count + (1 if value else -1))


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
    monkeypatch.setattr(series.time, "sleep", lambda _s: None)
    monkeypatch.setattr(series, "_paused", False)       # тесты CAM вызывают pause() без _run_locked
    yield bind
    assert (series._active, series._left, series._paused) == ({}, [], False)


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


@pytest.mark.parametrize("left", [1, 3])
def test_marks_left_by_a_stopped_client_are_taken_off_too(bound, left):
    sw = bound(SolidWorks(left=left))
    assert "command_in_progress_left" not in call(_connected)
    assert sw.count == 0 and sw.written == [True] + [False] * (left + 1)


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


def _connected():
    server.connect_solidworks()
    return {"status": "ok"}


def test_finished_process_is_not_asked_again(bound):
    sw = bound(SolidWorks(refuse=GONE))
    answer = call(_connected)
    assert answer["status"] == "ok" and "command_in_progress_left" not in answer
    assert sw.written == [True, False]


def test_busy_solidworks_is_asked_again(bound):
    sw = bound(SolidWorks(refuse=REJECTED, times=3))
    assert "command_in_progress_left" not in call(_connected)
    assert sw.written == [True] + [False] * 4


def test_flag_that_stays_on_is_reported_and_taken_off_by_the_next_call(bound):
    sw = bound(SolidWorks(refuse=REJECTED, times=series.RETRIES))
    answer = call(_connected)
    assert answer["status"] == "ok" and answer["command_in_progress_left"]["process_ids"] == [11]
    assert "command_in_progress_left" not in call(_connected)
    assert sw.count == 0


def test_flag_that_stays_on_is_reported_with_the_error_of_the_tool(bound):
    sw = bound(SolidWorks(refuse=REJECTED))

    def op():
        server.connect_solidworks()
        raise ComError(REJECTED)

    answer = call(op)
    assert answer["status"] == "error" and answer["command_in_progress_left"]["process_ids"] == [11]
    assert sw.written == [True] + [False] * series.RETRIES


def test_flag_that_a_pause_could_not_take_off_is_reported_but_not_tried_again(bound):
    sw = bound(SolidWorks(refuse=REJECTED))

    def op():
        server.connect_solidworks()
        series.pause()
        return {"status": "ok"}

    assert call(op)["command_in_progress_left"]["process_ids"] == [11]
    assert sw.written == [True] + [False] * series.RETRIES


def test_nothing_is_written_after_a_child_process_was_stopped(bound, monkeypatch, tmp_path):
    """Дочерний процесс снят по времени, SolidWorks ещё занят: любая запись ждала бы вместе с ним."""
    import subprocess
    from scripts import sw_native_wire
    sw, at_start = bound(SolidWorks()), []

    def run(*_args, **_kwargs):
        at_start.extend(sw.written)
        raise subprocess.TimeoutExpired("child", 1)

    target = tmp_path / "part.SLDPRT"
    (tmp_path / "SolidWorks.Interop.sldworks.dll").write_bytes(b"")
    monkeypatch.setattr("scripts.sw_connect.get_com_member",
                        lambda _obj, name, *_a: {"ActiveDoc": object(), "GetPathName": str(target), "GetProcessID": 11}[name])
    monkeypatch.setattr("scripts.cad_installation.discover_installation", lambda _n: {"executable": str(tmp_path / "SLDWORKS.exe")})
    monkeypatch.setattr(sw_native_wire.subprocess, "run", run)

    def op():
        server.connect_solidworks()
        try:
            sw_native_wire.invoke_native(sw, str(target), "x")
        except subprocess.TimeoutExpired:
            server.connect_solidworks()                 # повторное подключение в том же вызове признак не возвращает
            raise

    assert call(op)["status"] == "error"
    assert at_start == [True, False] == sw.written


@pytest.mark.parametrize("path, launch", [("sw_drafts.py", "subprocess.Popen(["), ("sw_native_wire.py", "subprocess.run(["),
                                          ("sw_pack_rename.py", "subprocess.run(cmd"), ("sw_frame_cut.py", "subprocess.run(["),
                                          ("sw_delivery.py", "subprocess.run(")])
def test_every_child_process_starts_after_a_pause(path, launch):
    text = (Path(series.__file__).parent / path).read_text(encoding="utf-8")
    parts = text.split(launch)
    assert len(parts) > 1 and all("sw_call_series.pause()" in part[-900:] for part in parts[:-1])


@pytest.mark.parametrize("value, written", [("0", []), (" 0 ", []), ("1", [True, False]), ("", [True, False])])
def test_switch(bound, monkeypatch, value, written):
    sw = bound(SolidWorks())
    monkeypatch.setenv("SOLIDWORKS_MCP_CALL_SERIES", value)
    call(_connected)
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
