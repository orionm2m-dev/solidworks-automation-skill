"""Закрытие документов: что сохранено, что потеряно и что осталось открытым (без SolidWorks)."""
import json
import ntpath
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sw_connect = pytest.importorskip("scripts.sw_connect", reason="нужен pywin32")

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
import server  # noqa: E402

PART, ASM, DRW = r"C:\job\a.SLDPRT", r"C:\job\b.SLDASM", r"C:\job\c.SLDDRW"


class Document:
    def __init__(self, path, changed=False, can_save=True, title="Part1"):
        self.path, self.changed, self.can_save = path, changed, can_save
        self.title = path.rsplit("\\", 1)[-1] if path else title

    def GetPathName(self):
        return self.path

    def GetTitle(self):
        return self.title

    def GetSaveFlag(self):
        return self.changed


class SolidWorks:
    """Как SolidWorks 2026: CloseAllDocuments(False) возвращает True, но изменённые документы не закрывает."""

    def __init__(self, *documents):
        self.documents, self.log = list(documents), []

    def GetDocuments(self):
        return tuple(self.documents) or None

    def CloseAllDocuments(self, include_unsaved):
        self.log.append(("close all", include_unsaved))
        self.documents = [] if include_unsaved else [d for d in self.documents if d.changed]
        return True

    def CloseDoc(self, title):
        self.log.append(("close", title))
        self.documents = [d for d in self.documents if d.title != title]


@pytest.fixture()
def session(monkeypatch):
    def make(*documents):
        sw = SolidWorks(*documents)

        def save(document, *_args):
            sw.log.append(("save", document.title))
            document.changed = document.changed and not document.can_save
            return document.can_save

        server._load_automation_modules()
        for module in (sw_connect, server):
            monkeypatch.setattr(module, "save_document", save)
        monkeypatch.setattr(server, "_run_locked", lambda op, fmt: json.dumps(op()))
        monkeypatch.setattr(server, "_active_model_required", lambda params: (sw, sw.documents[0]))
        monkeypatch.setattr(server, "_forget_closed_documents", lambda _sw: None)
        return sw
    return make


def close(**params):
    return json.loads(server.solidworks_close_documents(server.SolidWorksCloseDocumentsInput(**params)))


def test_changed_document_left_open_is_reported(session):
    sw = session(Document(PART), Document(ASM, changed=True), Document("", changed=True))
    result = close(close_all=True)
    assert result["status"] == "incomplete" and result["still_open"] == [ASM, "Part1"]
    assert result["closed_paths"] == [PART] and result["saved_paths"] == result["discarded_paths"] == []
    assert sw.log == [("close all", False)]


def test_save_changes_really_saves_parts_before_assemblies_and_drawings(session):
    sw = session(Document(DRW, changed=True), Document(ASM, changed=True), Document(PART, changed=True))
    result = close(close_all=True, save_changes=True)
    assert result["status"] == "ok" and result["saved_paths"] == [PART, ASM, DRW] and result["discarded_paths"] == []
    assert sw.log == [("save", "a.SLDPRT"), ("save", "b.SLDASM"), ("save", "c.SLDDRW"), ("close all", False)]


def test_nothing_is_closed_when_one_document_cannot_be_saved(session):
    sw = session(Document(PART, changed=True), Document(ASM, changed=True, can_save=False))
    with pytest.raises(RuntimeError, match="nothing was closed.*b.SLDASM.*saved before that.*a.SLDPRT"):
        close(close_all=True, save_changes=True)
    assert [d.title for d in sw.documents] == ["a.SLDPRT", "b.SLDASM"] and ("close all", False) not in sw.log


def test_discard_is_explicit_and_listed(session):
    sw = session(Document(PART), Document(ASM, changed=True))
    result = close(close_all=True, discard_unsaved_changes=True)
    assert result["status"] == "ok" and result["discarded_paths"] == [ASM] and sw.log == [("close all", True)]


@pytest.mark.parametrize("option", ["save_changes", "discard_unsaved_changes"])
def test_never_saved_document_blocks_saving_and_discarding(session, option):
    sw = session(Document(PART), Document("", changed=True))
    with pytest.raises(ValueError, match="Never-saved.*Part1"):
        close(close_all=True, **{option: True})
    assert sw.log == []


def test_save_and_discard_exclude_each_other(session):
    sw = session(Document(PART, changed=True))
    for extra in ({"close_all": True}, {"paths": [PART]}, {}):
        with pytest.raises(ValueError, match="exclude each other"):
            close(save_changes=True, discard_unsaved_changes=True, **extra)
    assert sw.log == []


@pytest.mark.parametrize(("changed", "save", "expected", "log"), [
    (False, False, {}, [("close", "a.SLDPRT")]),
    (False, True, {}, [("close", "a.SLDPRT")]),
    (True, False, {"discarded_unsaved_changes": True}, [("close", "a.SLDPRT")]),
    (True, True, {"saved": True}, [("save", "a.SLDPRT"), ("close", "a.SLDPRT")]),
])
def test_active_document_reports_the_fate_of_its_changes(session, changed, save, expected, log):
    sw = session(Document(PART, changed=changed))
    assert close(save_changes=save) == {"status": "ok", "closed": "a.SLDPRT", **expected}
    assert sw.log == log


def test_active_document_stays_open_when_it_cannot_be_saved(session):
    sw = session(Document(PART, changed=True, can_save=False))
    with pytest.raises(RuntimeError, match="stays open"):
        close(save_changes=True)
    sw = session(Document("", changed=True))
    with pytest.raises(ValueError, match="never been saved"):
        close(save_changes=True)
    assert sw.log == [] and sw.documents


def test_scoped_and_listed_closing_save_too(session, monkeypatch):
    monkeypatch.setattr(sw_connect, "os", SimpleNamespace(path=ntpath))
    sw = session(Document(PART, changed=True), Document(ASM))
    scoped = sw_connect.close_all_documents_scoped(sw, ["C:\\"], save_changes=True)
    assert scoped["saved_paths"] == [PART] and scoped["discarded_paths"] == [] and sw.log[-1] == ("close all", False)
    sw = session(Document(PART, changed=True), Document(ASM, changed=True))
    listed = sw_connect.close_documents_by_paths(sw, [PART], save_changes=True)
    assert listed["saved_paths"] == [PART] and listed["discarded_paths"] == [] and listed["status"] == "ok"
    assert [d.title for d in sw.documents] == ["b.SLDASM"] and sw.documents[0].changed
