"""Draft tools: source checks, journal, execution against a fake application, runner isolation and timeout."""
import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import sw_drafts as d  # noqa: E402

GOOD = "def run(ctx):\n    return {'ok': True}\n"


def test_load_source_checks(tmp_path):
    assert d.load_source(GOOD, None) == GOOD
    path = tmp_path / "draft.py"
    path.write_text(GOOD, encoding="utf-8")
    assert d.load_source(None, str(path)) == GOOD
    cases = [((None, None), "DRAFT_SOURCE_REQUIRED"), ((GOOD, str(path)), "DRAFT_SOURCE_REQUIRED"),
             (("def run(ctx):\n  return {", None), "DRAFT_SYNTAX_ERROR"), (("x = 1\n", None), "DRAFT_NO_RUN"),
             (("#" * (d.MAX_CODE_BYTES + 1) + "\ndef run(ctx): pass", None), "DRAFT_TOO_LARGE"),
             ((None, str(tmp_path / "missing.py")), "DRAFT_SOURCE_REQUIRED")]
    for args, code in cases:
        with pytest.raises(d.DraftError) as e:
            d.load_source(*args)
        assert e.value.code == code


def test_journal_keeps_source_and_clips_large_values(tmp_path):
    draft_id = d.journal({"purpose": "measure the part box", "params": {"x": 1}, "result": {"big": "y" * 10000}}, GOOD, tmp_path)
    again = d.journal({"purpose": "second run"}, GOOD, tmp_path)
    assert draft_id == again and (tmp_path / "code" / f"{draft_id}.py").read_text(encoding="utf-8") == GOOD
    rows = [json.loads(line) for line in (tmp_path / "runs.jsonl").read_text(encoding="utf-8").splitlines()]
    assert [r["purpose"] for r in rows] == ["measure the part box", "second run"]
    assert isinstance(rows[0]["result"], str) and len(rows[0]["result"]) <= d.MAX_JOURNAL_TEXT + 1


class FakeModel:
    def __init__(self, title="Part1", path=""):
        self._title, self._path = title, path

    def GetTitle(self):
        return self._title

    def GetPathName(self):
        return self._path

    def GetPartBox(self, visible):
        return (0.0, 0.0, 0.0, 0.02, 0.01, 0.005)


class FakeSw:
    def __init__(self, model):
        self.ActiveDoc = model


def _request(tmp_path, code, document=None, params=None):
    draft = tmp_path / "draft.py"
    draft.write_text(code, encoding="utf-8")
    return {"process_id": 4242, "params": params or {}, "document": document, "draft": str(draft),
            "result": str(tmp_path / "result.json")}


def test_execute_passes_context_and_collects_logs(tmp_path):
    code = ("def run(ctx):\n"
            "    box = ctx.get(ctx.model, 'GetPartBox', True)\n"
            "    print('printed line')\n"
            "    ctx.log('width', ctx.params['w'])\n"
            "    return {'dx_mm': (box[3] - box[0]) * 1000, 'mm': ctx.mm(5), 'pid': ctx.process_id}\n")
    seen = []
    logs = []
    result = d.execute(_request(tmp_path, code, {"title": "Part1", "path": ""}, {"w": 3}),
                       lambda pid: seen.append(pid) or FakeSw(FakeModel()), logs)
    assert seen == [4242] and result["status"] == "ok"
    assert result["result"] == {"dx_mm": 20.0, "mm": 0.005, "pid": 4242}
    assert logs == ["width 3", "printed line"]


def test_execute_refuses_a_changed_document_and_wraps_plain_values(tmp_path):
    logs = []
    changed = d.execute(_request(tmp_path, GOOD, {"title": "Part1", "path": ""}), lambda pid: FakeSw(FakeModel("Part2")), logs)
    assert changed["error_code"] == "DRAFT_DOCUMENT_CHANGED"
    plain = d.execute(_request(tmp_path, "def run(ctx):\n    return 7\n"), lambda pid: FakeSw(None), logs)
    assert plain == {"status": "ok", "result": {"value": 7}}


@pytest.mark.skipif(sys.platform != "win32", reason="the runner attaches through the Windows ROT")
def test_runner_never_attaches_to_another_process(tmp_path):
    # No SOLIDWORKS has this PID: the runner must fail on the exact moniker and never fall back to another instance.
    result = d.run_draft(GOOD, process_id=999999, params={}, timeout_seconds=120, document=None, base=tmp_path)
    assert result["status"] == "error" and result["error_code"] == "DRAFT_FAILED"
    assert "SW_PROCESS_NOT_FOUND" in result["message"] or "999999" in result["message"]


@pytest.mark.skipif(sys.platform != "win32", reason="Windows runner")
def test_runner_is_stopped_on_timeout(tmp_path):
    result = d.run_draft(GOOD, process_id=999999, params={}, timeout_seconds=0.01, document=None, base=tmp_path)
    assert result["error_code"] == "DRAFT_TIMEOUT"
    assert not any((tmp_path / "tmp").iterdir())  # request folder removed
