"""solidworks_visualize_render tool wrapper: server queue time and tool total around the render timings."""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT / "mcp-server") not in sys.path:
    sys.path.insert(0, str(ROOT / "mcp-server"))

import server  # noqa: E402
from scripts import sw_visualize_render as render  # noqa: E402
from scripts.sw_visualize_renderer import RendererError  # noqa: E402


@pytest.fixture
def tool(tmp_path, monkeypatch):
    document = tmp_path / "part.SLDPRT"
    document.write_bytes(b"part")
    model = SimpleNamespace()

    def locked(operation, response_format, load_automation=True, **kwargs):
        time.sleep(0.1)  # another tool call of this server holds the SOLIDWORKS lock
        try:
            return server._result(operation(), response_format)
        except Exception as error:
            return server._tool_error(error, response_format)

    monkeypatch.setattr(server, "_run_locked", locked)
    monkeypatch.setattr(server, "_selected_process_id", 731)
    monkeypatch.setattr(server, "_active_model_required", lambda params: (SimpleNamespace(), model))
    monkeypatch.setattr(server, "_model_summary", lambda m: {"path": str(document), "type": 1})
    params = server.SolidWorksVisualizeRenderInput(process_id=731, output_dir=str(tmp_path), job_name="hero",
                                                   expected_document_path=str(document))
    return params


def test_success_adds_server_queue_wait_and_tool_total(tool, monkeypatch):
    def run(sw, model, **kwargs):
        assert kwargs["process_id"] == 731 and "response_format" not in kwargs
        return {"status": "ok", "missing_decal_images": [],
                "timings_seconds": {"render_lock_wait": 0.0, "render": 0.01, "unaccounted": 0.0, "total": 0.01}}

    monkeypatch.setattr(render, "run_visualize_render", run)
    result = json.loads(server.solidworks_visualize_render(tool))
    t = result["timings_seconds"]
    assert list(t) == ["server_queue_wait", "render_lock_wait", "render", "unaccounted", "total", "tool_total"]
    assert t["server_queue_wait"] >= 0.09 and t["tool_total"] >= t["server_queue_wait"]
    assert result["status"] == "ok" and result["document"]["type"] == 1


def test_error_payload_keeps_timings(tool, monkeypatch):
    def run(sw, model, **kwargs):
        exc = RendererError("VISUALIZE_TIMEOUT", "render did not finish in 60 s")
        exc.timings_seconds = {"render_lock_wait": 0.0, "render": 60.0, "total": 60.1}
        raise exc

    monkeypatch.setattr(render, "run_visualize_render", run)
    result = json.loads(server.solidworks_visualize_render(tool))
    assert result["status"] == "error" and result["error_code"] == "VISUALIZE_TIMEOUT"
    t = result["timings_seconds"]
    assert list(t) == ["server_queue_wait", "render_lock_wait", "render", "total", "tool_total"]
    assert t["render"] == 60.0 and t["server_queue_wait"] >= 0.09


def test_errors_without_timings_are_unchanged():
    payload = json.loads(server._tool_error(ValueError("bad"), server.ResponseFormat.JSON))
    assert "timings_seconds" not in payload and payload["status"] == "error"


def test_zoom_box_is_refused_at_once_with_a_specific_suggestion(tmp_path, monkeypatch):
    def must_not_run(*args, **kwargs):
        raise AssertionError("an unsupported zoom box must not wait for the SOLIDWORKS lock")

    monkeypatch.setattr(server, "_run_locked", must_not_run)
    document = tmp_path / "part.SLDPRT"
    document.write_bytes(b"part")
    params = server.SolidWorksVisualizeRenderInput(process_id=731, output_dir=str(tmp_path), job_name="hero",
                                                   expected_document_path=str(document),
                                                   zoom_box_mm=[0, 0, 0, 10, 10, 10])
    result = json.loads(server.solidworks_visualize_render(params))
    assert result["status"] == "error" and result["error_code"] == "VISUALIZE_FRAMING_UNSUPPORTED"
    assert "solidworks_render_view" in result["suggestion"]
