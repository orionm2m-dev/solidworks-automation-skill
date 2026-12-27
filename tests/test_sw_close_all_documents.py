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

PART, SUB, TOP, OTHER, DRW = (rf"C:\job\{name}" for name in ("p.SLDPRT", "sub.SLDASM", "top.SLDASM", "other.SLDASM", "top.SLDDRW"))


class Document:
    def __init__(self, path, changed=False, uses=(), shown=True, can_save=True, title="Part1"):
        self.path, self.changed, self.uses, self.Visible, self.can_save = path, changed, uses, shown, can_save
        self.title = ntpath.splitext(ntpath.basename(path))[0] if path else title  # расширений в заголовке нет

    def GetPathName(self):
        return self.path

    def GetTitle(self):
        return self.title

    def GetSaveFlag(self):
        return self.changed

    def GetDependencies2(self, traverse, search, read_only):
        assert (traverse, search, read_only) == (True, False, False)
        return tuple(item for path in self.uses for item in (ntpath.basename(path), path)) or None


class SolidWorks:
    """Замеры на SolidWorks 2026: закрытие уносит скрытые ссылки и ничего не сохраняет, а закрытое окно детали,
    нужной открытой сборке, снимает с неё пометку об изменениях."""

    def __init__(self, *documents):
        self.documents, self.log, self.after_save = list(documents), [], {}

    def GetDocuments(self):
        return tuple(self.documents) or None

    def _close(self, documents):
        for document in documents:
            document.Visible = document.changed = False
        used = {path for d in self.documents if d.Visible for path in d.uses}
        self.documents = [d for d in self.documents if d.Visible or d.path in used]

    def CloseAllDocuments(self, include_unsaved):
        self.log.append(("close all", include_unsaved))
        self._close([d for d in self.documents if d.Visible and (include_unsaved or not d.changed)])
        return True

    def CloseDoc(self, name):
        self.log.append(("close", name))
        self._close([d for d in self.documents if name in (d.path, d.title)][:1])

    def save(self, document, *_args):
        self.log.append(("save", document.path))
        if isinstance(document.can_save, Exception):
            raise document.can_save
        document.changed = document.changed and not document.can_save
        for path in self.after_save.pop(document.path, ()):
            next(d for d in self.documents if d.path == path).changed = True
        return document.can_save


@pytest.fixture()
def session(monkeypatch):
    def make(*documents):
        sw = SolidWorks(*documents)
        server._load_automation_modules()
        monkeypatch.setattr(sw_connect, "save_document", sw.save)
        monkeypatch.setattr(sw_connect, "os", SimpleNamespace(path=ntpath))
        monkeypatch.setattr(server, "connect_solidworks", lambda **_k: (sw, None))
        monkeypatch.setattr(server, "_run_locked", lambda op, fmt: json.dumps(op()))
        monkeypatch.setattr(server, "_active_model_required", lambda params: (sw, sw.documents[0]))
        monkeypatch.setattr(server, "_forget_closed_documents", lambda _sw: None)
        return sw
    return make


def close(**params):
    return json.loads(server.solidworks_close_documents(server.SolidWorksCloseDocumentsInput(**params)))


def paths(sw):
    return [d.path for d in sw.documents]


# --- всё сразу -------------------------------------------------------------------------------------------------------

def test_changed_document_left_open_is_reported(session):
    sw = session(Document(PART), Document(TOP, changed=True), Document("", changed=True))
    result = close(close_all=True)
    assert result == {"closed": "all", "status": "incomplete", "closed_paths": [PART], "still_open": [TOP, "Part1"], "discarded_paths": []}
    assert sw.log == [("close all", False)]


def test_close_all_refuses_when_a_hidden_change_would_vanish(session):
    sw = session(Document(TOP, uses=(SUB, PART)), Document(SUB, shown=False), Document(PART, changed=True, shown=False))
    with pytest.raises(ValueError, match="nothing was closed.*p.SLDPRT.*save_changes=True"):
        close(close_all=True)
    assert sw.log == []
    assert close(close_all=True, discard_unsaved_changes=True)["discarded_paths"] == [PART] and sw.documents == []


def test_close_all_keeps_hidden_change_used_by_a_document_that_stays(session):
    sw = session(Document(TOP, uses=(PART,)), Document(OTHER, changed=True, uses=(PART,)), Document(PART, changed=True, shown=False))
    result = close(close_all=True)
    assert result["still_open"] == [OTHER, PART] and result["closed_paths"] == [TOP] and paths(sw) == [OTHER, PART]


def test_close_all_saves_only_under_named_directories(session):
    sw = session(Document(PART, changed=True))
    with pytest.raises(ValueError, match="needs allowed_document_roots"):
        close(close_all=True, save_changes=True)
    assert sw.log == []
    sw = session(Document(DRW, changed=True, uses=(TOP,)), Document(TOP, changed=True, uses=(PART,)), Document(PART, changed=True, shown=False))
    result = close(close_all=True, save_changes=True, allowed_document_roots=["C:\\job"])
    assert result["status"] == "ok" and result["saved_paths"] == [PART, TOP, DRW] and result["discarded_paths"] == []
    assert sw.log == [("save", PART), ("save", TOP), ("save", DRW), ("close all", False)]
    sw = session(Document(PART, changed=True), Document(r"C:\library\bolt.SLDPRT", changed=True, shown=False))
    with pytest.raises(ValueError, match="outside.*bolt"):
        close(close_all=True, save_changes=True, allowed_document_roots=["C:\\job"])
    assert sw.log == []


def test_never_saved_document_blocks_discarding(session):
    sw = session(Document(PART), Document("", changed=True))
    with pytest.raises(ValueError, match="Never-saved.*Part1"):
        close(close_all=True, discard_unsaved_changes=True)
    assert sw.log == []


def test_save_and_discard_exclude_each_other(session):
    sw = session(Document(PART, changed=True))
    for extra in ({"close_all": True}, {"paths": [PART]}, {}):
        with pytest.raises(ValueError, match="exclude each other"):
            close(save_changes=True, discard_unsaved_changes=True, **extra)
    assert sw.log == []


# --- активный документ -----------------------------------------------------------------------------------------------

@pytest.mark.parametrize(("changed", "save", "expected", "log"), [
    (False, False, {}, [("close", PART)]),
    (False, True, {}, [("close", PART)]),
    (True, False, {"discarded_unsaved_changes": True}, [("close", PART)]),
    (True, True, {"saved": True}, [("save", PART), ("close", PART)]),
])
def test_active_document_reports_the_fate_of_its_changes(session, changed, save, expected, log):
    sw = session(Document(PART, changed=changed))
    assert close(save_changes=save) == {"status": "ok", "closed": "p", **expected}
    assert sw.log == log


def test_active_document_stays_open_when_it_cannot_be_saved(session):
    for reason, text in ((False, "read-only"), (RuntimeError("busy"), "busy")):
        sw = session(Document(PART, changed=True, can_save=reason))
        with pytest.raises(RuntimeError, match=f"not saved.*{text}.*nothing was closed"):
            close(save_changes=True)
        assert paths(sw) == [PART]
    sw = session(Document("", changed=True))
    with pytest.raises(ValueError, match="never been saved"):
        close(save_changes=True)
    assert sw.log == [] and sw.documents
    assert close() == {"status": "ok", "closed": "Part1", "discarded_unsaved_changes": True} and not sw.documents


def test_part_used_by_an_open_assembly_keeps_its_changes_in_memory(session):
    sw = session(Document(PART, changed=True), Document(TOP, uses=(PART,)))
    result = close()
    assert result["status"] == "warn" and result["still_loaded"] is True and "discarded_unsaved_changes" not in result
    assert "no longer marks them" in result["warnings"][0] and paths(sw) == [PART, TOP]
    sw = session(Document(PART), Document(TOP, uses=(PART,)))
    assert close() == {"status": "ok", "closed": "p", "still_loaded": True}


def test_hidden_changes_that_go_with_the_active_assembly(session):
    """Компонент перенесён в подсборку, сохранена только верхняя сборка: закрытие потеряло бы подсборку."""
    documents = lambda: (Document(TOP, changed=True, uses=(SUB, PART)), Document(SUB, changed=True, shown=False), Document(PART, shown=False))
    sw = session(*documents())
    with pytest.raises(ValueError, match="nothing was closed.*sub.SLDASM"):
        close(save_changes=True)
    assert sw.log == []
    sw = session(*documents())
    result = close()
    assert result["status"] == "warn" and result["discarded_paths"] == [SUB] and "lost" in result["warnings"][0]
    sw = session(*documents())
    result = close(paths=[TOP, SUB], save_changes=True)
    assert result["status"] == "ok" and set(result["saved_paths"]) == {TOP, SUB} and sw.documents == []


# --- перечисленные документы ------------------------------------------------------------------------------------------

def test_listed_documents_take_hidden_changes_only_with_consent(session):
    documents = lambda: (Document(TOP, uses=(PART,)), Document(PART, changed=True, shown=False))
    for option in ({}, {"save_changes": True}):
        sw = session(*documents())
        with pytest.raises(ValueError, match="nothing was closed.*p.SLDPRT"):
            close(paths=[TOP], **option)
        assert sw.log == []
    sw = session(*documents())
    result = close(paths=[TOP], discard_unsaved_changes=True)
    assert result["status"] == "ok" and result["discarded_paths"] == [PART] and sw.documents == []


def test_document_changed_again_by_saving_another_is_saved_again(session):
    sw = session(Document(TOP, changed=True, uses=(SUB,)), Document(SUB, changed=True))
    sw.after_save[SUB] = [TOP]
    result = close(paths=[TOP, SUB], save_changes=True)
    assert result["saved_paths"] == [TOP, SUB] and [name for name, _path in sw.log] == ["save", "save", "save", "close", "close"]


def test_document_that_never_becomes_clean_is_not_closed(session, monkeypatch):
    sw = session(Document(PART, changed=True))
    monkeypatch.setattr(sw_connect, "save_document", lambda _document: True)
    with pytest.raises(RuntimeError, match="Still changed after saving.*nothing was closed; already saved: .*p.SLDPRT"):
        close(paths=[PART], save_changes=True)
    assert sw.log == []


def test_saving_stops_at_the_first_failure(session):
    sw = session(Document(DRW, changed=True), Document(TOP, changed=True, can_save=False), Document(PART, changed=True))
    with pytest.raises(RuntimeError, match="top.SLDASM was not saved.*nothing was closed; already saved: .*p.SLDPRT"):
        close(paths=[DRW, TOP, PART], save_changes=True)
    assert sw.log == [("save", PART), ("save", TOP)] and len(sw.documents) == 3


def test_discarded_change_that_stays_in_memory_is_not_called_discarded(session):
    session(Document(PART, changed=True), Document(TOP, uses=(PART,)))
    result = close(paths=[PART], discard_unsaved_changes=True)
    assert result["status"] == "incomplete" and result["still_open"] == result["changes_in_memory"] == [PART]
    assert result["discarded_paths"] == []


def test_same_name_part_and_assembly_are_told_apart(session):
    sw = session(Document(r"C:\job\a.SLDASM", changed=True), Document(r"C:\job\a.SLDPRT"))
    assert close(paths=[r"C:\job\a.SLDPRT"])["status"] == "ok" and paths(sw) == [r"C:\job\a.SLDASM"]
