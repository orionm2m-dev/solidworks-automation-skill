"""Offline Renderer housekeeping: whose renderer, leftovers and orphans closed, busy refused, one render per PC."""
import sys
import threading
import time
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import sw_visualize_renderer as r  # noqa: E402

SW_A = r.Proc(100, 1, "SLDWORKS.exe", 1000.0)
SW_B = r.Proc(200, 1, "SLDWORKS.exe", 1100.0)


def test_classify_mine_orphans_and_busy():
    mine = r.Proc(11, 100, "OfflineRenderer.exe", 1500.0)
    other = r.Proc(12, 200, "OfflineRenderer.exe", 1600.0)
    orphan_dead_parent = r.Proc(13, 300, "OfflineRenderer.exe", 1700.0)        # SOLIDWORKS 300 is gone
    orphan_reused_pid = r.Proc(14, 200, "OfflineRenderer.exe", 1050.0)         # older than the current PID 200
    noise = r.Proc(15, 100, "notepad.exe", 1500.0)
    state = r.classify_renderers([SW_A, SW_B, mine, other, orphan_dead_parent, orphan_reused_pid, noise], 100)
    assert state["mine"] == [mine]
    assert state["busy"] == [other]
    assert state["orphans"] == [orphan_dead_parent, orphan_reused_pid]


def test_prepare_refuses_another_live_render_and_closes_leftovers(monkeypatch):
    other = r.Proc(12, 200, "OfflineRenderer.exe", 1600.0)
    monkeypatch.setattr(r, "list_processes", lambda: [SW_A, SW_B, other])
    with pytest.raises(r.RendererError) as e:
        r.prepare(100)
    assert e.value.code == "VISUALIZE_RENDERER_BUSY"

    orphan = r.Proc(13, 300, "OfflineRenderer.exe", 1700.0)  # left by a SOLIDWORKS that was killed
    leftover = r.Proc(11, 100, "OfflineRenderer.exe", 1500.0)
    closed = []
    monkeypatch.setattr(r, "list_processes", lambda: [SW_A, orphan, leftover])
    monkeypatch.setattr(r, "terminate", lambda proc, wait_seconds=15.0: closed.append(proc.pid) or True)
    report = r.prepare(100)
    assert sorted(closed) == [11, 13] and {x["reason"] for x in report} == {"own leftover", "orphan"}

    monkeypatch.setattr(r, "terminate", lambda proc, wait_seconds=15.0: False)
    with pytest.raises(r.RendererError) as e:
        r.prepare(100)
    assert e.value.code == "VISUALIZE_RENDERER_STUCK"


def test_watchdog_closes_own_renderer_on_timeout(monkeypatch):
    mine = r.Proc(11, 100, "OfflineRenderer.exe", 1500.0)
    other = r.Proc(12, 200, "OfflineRenderer.exe", 1600.0)
    monkeypatch.setattr(r, "list_processes", lambda: [SW_A, SW_B, mine, other])
    monkeypatch.setattr(r, "terminate", lambda proc, wait_seconds=15.0: True)
    with r.Watchdog(100, 0.05) as dog:
        time.sleep(0.3)
    assert dog.fired and dog.closed == [11]  # never another client's renderer
    with r.Watchdog(100, 5) as quiet:
        pass
    assert not quiet.fired


def test_close_own_after_render(monkeypatch):
    mine = r.Proc(11, 100, "OfflineRenderer.exe", 1500.0)
    monkeypatch.setattr(r, "list_processes", lambda: [SW_A, mine])
    monkeypatch.setattr(r, "terminate", lambda proc, wait_seconds=15.0: True)
    assert r.close_own(100, grace_seconds=0) == [11]
    monkeypatch.setattr(r, "list_processes", lambda: [SW_A])
    assert r.close_own(100, grace_seconds=0) == []


@pytest.mark.skipif(sys.platform != "win32", reason="Windows named mutex")
def test_one_render_per_pc():
    held, out = threading.Event(), {}

    def holder():
        with r.RenderLock(5):
            held.set()
            time.sleep(1.5)

    t = threading.Thread(target=holder)
    t.start()
    held.wait(5)
    with pytest.raises(r.RendererError) as e:
        with r.RenderLock(0.2):
            pass
    assert e.value.code == "VISUALIZE_RENDERER_BUSY"
    started = time.monotonic()
    with r.RenderLock(5):
        out["waited"] = time.monotonic() - started
    t.join()
    assert out["waited"] > 0.5  # waited for the other render instead of colliding with it


@pytest.mark.skipif(sys.platform != "win32", reason="Windows process list")
def test_process_list_and_terminate_refuse_a_changed_pid(monkeypatch):
    assert isinstance(r.list_processes(), list)
    ghost = r.Proc(999999, 1, "OfflineRenderer.exe", 1.0)
    assert r.terminate(ghost) is True  # already gone
    monkeypatch.setattr(r, "list_processes", lambda: [r.Proc(4242, 1, "notepad.exe", 5.0)])
    assert r.terminate(r.Proc(4242, 1, "OfflineRenderer.exe", 5.0)) is False  # PID now something else


def test_tool_wrapper_reports_housekeeping(monkeypatch):
    from scripts import sw_visualize_render as v
    calls = []
    monkeypatch.setattr(r, "prepare", lambda pid: calls.append(("prepare", pid)) or [{"pid": 13, "closed": True}])
    monkeypatch.setattr(r, "close_own", lambda pid: calls.append(("close_own", pid)) or [])
    monkeypatch.setattr(v, "_render", lambda sw, model, **kw: calls.append(("render", kw["timeout_seconds"])) or {"status": "ok"})
    report = v.run_visualize_render(object(), object(), process_id=100, timeout_seconds=90, queue_wait_seconds=1,
                                    expected_document_path="C:\\x.SLDPRT", output_dir="C:\\o", job_name="j")
    assert calls == [("prepare", 100), ("render", 90), ("close_own", 100)]
    assert report["stale_renderers_closed"] == [{"pid": 13, "closed": True}] and report["leftover_renderer_closed"] == []
