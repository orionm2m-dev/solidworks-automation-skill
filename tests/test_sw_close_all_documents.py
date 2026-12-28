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
    def __init__(self, path, changed=False, uses=(), shown=True, can_save=True, title="Part1", suppressed=()):
        self.path, self.changed, self.uses, self.Visible, self.can_save = path, changed, uses, shown, can_save
        self.suppressed = suppressed
        self.title = ntpath.splitext(ntpath.basename(path))[0] if path else title  # расширений в заголовке нет

    def GetPathName(self):
        return self.path

    def GetTitle(self):
        return self.title

    def GetSaveFlag(self):
        return self.changed

    def SetSaveFlag(self):
        self.changed = True

    def GetType(self):
        return 3 if self.path.endswith(".SLDDRW") else 2 if self.path.endswith(".SLDASM") or self.uses else 1

    def GetComponents(self, top_level_only):
        assert top_level_only is False
        return [SimpleNamespace(GetPathName=lambda path=path: path, GetSuppression2=lambda path=path: 0 if path in self.suppressed else 2)
                for path in self.uses]

    def GetDependencies2(self, traverse, search, read_only):
        assert (search, read_only) == (False, False)
        uses = self.uses if traverse else self.uses[:1]       # первой в поддельном чертеже стоит модель его вида
        return tuple(item for path in uses for item in (ntpath.basename(path), path)) or None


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
        used = {path for d in self.documents if d.Visible for path in d.uses if path not in d.suppressed}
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
    sw = session(Document(TOP, uses=(SUB, PART)), Document(SUB, shown=False, uses=(PART,)), Document(PART, changed=True, shown=False))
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
    assert "stay in memory" in result["warnings"][0] and paths(sw) == [PART, TOP]
    assert sw.documents[0].changed and not sw.documents[0].Visible      # пометка, снятая закрытием окна, возвращена
    with pytest.raises(ValueError, match="nothing was closed.*p.SLDPRT"):
        close(paths=[TOP], save_changes=True)
    result = close(close_all=True, save_changes=True, allowed_document_roots=["C:\\job"])
    assert result["saved_paths"] == [PART] and sw.documents == []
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
    assert result["discarded_paths"] == [] and result["untouched_count"] == 0


# --- перечисленные документы ------------------------------------------------------------------------------------------

def test_listed_documents_take_hidden_changes_only_with_consent(session):
    documents = lambda: (Document(TOP, uses=(PART,)), Document(PART, changed=True, shown=False))
    for option in ({}, {"save_changes": True}):
        sw = session(*documents())
        advice = "save the documents you need with solidworks_save_document" if option else "or pass discard_unsaved_changes=True, which drops"
        with pytest.raises(ValueError, match=f"nothing was closed.*p.SLDPRT.*{advice}"):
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
    assert result["discarded_paths"] == [] and "were not discarded" in result["warnings"][0]


def test_same_name_part_and_assembly_are_told_apart(session):
    sw = session(Document(r"C:\job\a.SLDASM", changed=True), Document(r"C:\job\a.SLDPRT"))
    assert close(paths=[r"C:\job\a.SLDPRT"])["status"] == "ok" and paths(sw) == [r"C:\job\a.SLDASM"]


def test_drawing_takes_its_hidden_changed_assembly(session):
    sw = session(Document(DRW, uses=(TOP, PART)), Document(TOP, changed=True, shown=False, uses=(PART,)), Document(PART, shown=False))
    with pytest.raises(ValueError, match="nothing was closed.*top.SLDASM"):
        close(paths=[DRW])
    assert sw.log == []


def test_changed_part_with_its_own_window_stays_open(session):
    sw = session(Document(TOP, uses=(PART,)), Document(PART, changed=True))
    result = close(paths=[TOP])
    assert result["status"] == "ok" and result["untouched_count"] == 1 and paths(sw) == [PART] and sw.documents[0].changed


@pytest.mark.parametrize(("holder", "suppressed", "refused"), [(OTHER, (), False), ("", (), False), (OTHER, (PART,), True), ("", (PART,), True)])
def test_another_assembly_holds_the_part_only_when_not_suppressed(session, holder, suppressed, refused):
    sw = session(Document(TOP, uses=(PART,)), Document(holder, uses=(PART,), suppressed=suppressed), Document(PART, changed=True, shown=False))
    if refused:
        with pytest.raises(ValueError, match="nothing was closed.*p.SLDPRT"):
            close(paths=[TOP])
        assert sw.log == []
    else:
        result = close(paths=[TOP])
        assert result["status"] == "ok" and result["discarded_paths"] == [] and paths(sw) == [holder, PART]


def test_loss_that_was_not_foreseen_is_still_reported(session, monkeypatch):
    monkeypatch.setattr(Document, "GetDependencies2", lambda *_args: None)
    documents = lambda: (Document(TOP, uses=(PART,)), Document(PART, changed=True, shown=False))
    for request in ({}, {"save_changes": True}, {"paths": [TOP]}, {"close_all": True}):
        session(*documents())
        result = close(**request)
        assert result["status"] == "warn" and result["discarded_paths"] == [PART] and "lost" in result["warnings"][0]


def test_document_without_readable_window_state_is_treated_as_hidden(session):
    sw = session(Document(TOP, uses=(PART,)), Document(PART, changed=True, shown=False))
    del sw.documents[1].Visible
    with pytest.raises(ValueError, match="nothing was closed.*p.SLDPRT"):
        close(paths=[TOP])


def test_hidden_document_changed_by_saving_stops_the_close(session):
    sw = session(Document(TOP, changed=True, uses=(PART,)), Document(PART, shown=False))
    sw.after_save[TOP] = [PART]
    with pytest.raises(ValueError, match="nothing was closed.*p.SLDPRT.*already saved: .*top.SLDASM"):
        close(save_changes=True)
    assert sw.log == [("save", TOP)]


def test_never_saved_document_with_a_shared_title_is_not_closed(session):
    sw = session(Document("", changed=True), Document(r"C:\job\Part1.SLDASM", changed=True))
    with pytest.raises(ValueError, match="also called Part1"):
        close()
    assert sw.log == [] and len(sw.documents) == 2


def test_never_saved_documents_are_closed_by_title(session):
    sw = session(Document(PART, changed=True), Document("", changed=True), Document("", title="Part2"))
    result = close(never_saved_titles=["Part1"])                                  # не активный: активна деталь PART
    assert (result["status"], result["closed_never_saved"], sw.log) == ("ok", ["Part1"], [("close", "Part1")])
    assert [d.title for d in sw.documents] == ["p", "Part2"] and sw.documents[0].changed


@pytest.mark.parametrize("params, reason", [
    ({"never_saved_titles": ["Part2", "Part1"]}, "Nothing was closed: 2 open documents are called Part1"),
    ({"never_saved_titles": ["Part2", "p"]}, "Nothing was closed: 1 open documents are called p.*Never saved now: .*Part2"),
    ({"never_saved_titles": ["Part2", "Part2"]}, "duplicates"),
    ({"never_saved_titles": ["Part2"], "close_all": True, "allowed_document_roots": ["C:\\job"]}, "combined only with"),
    ({"never_saved_titles": ["Part2"], "save_changes": True}, "combined only with"),
    ({"close_all": True, "save_changes": True, "allowed_document_roots": ["C:\\job"]},
     r"\['Part1', 'Part2'\].*never_saved_titles in a separate call"),
])
def test_a_refusal_closes_nothing(session, params, reason):
    sw = session(Document(PART, changed=True), Document("", changed=True), Document("", title="Part2"),
                 Document(r"C:\job\Part1.SLDASM"))
    with pytest.raises(ValueError, match=reason):
        close(**params)
    assert sw.log == [] and len(sw.documents) == 4


def test_hidden_changes_are_not_lost_with_a_never_saved_assembly(session):
    sw = session(Document("", uses=[PART], title="Assem1"), Document(PART, changed=True, shown=False))
    with pytest.raises(ValueError, match="nothing was closed.*p.SLDPRT"):
        close(never_saved_titles=["Assem1"])
    assert sw.log == []
    result = close(never_saved_titles=["Assem1"], discard_unsaved_changes=True)
    assert (result["status"], result["discarded_paths"], sw.documents) == ("ok", [PART], [])


def test_never_saved_documents_are_reported_as_they_are_after_closing(session, monkeypatch):
    drawing, part = Document("", uses=["part"], title="Draw1"), Document("", changed=True)
    part.GetPathName, part.path, drawing.GetType = lambda: "", "part", lambda: 3
    sw = session(part, drawing)
    result = close(never_saved_titles=["Part1"])                                  # чертёж держит деталь в памяти
    assert (result["status"], result["closed_never_saved"], result["still_open"]) == ("incomplete", [], ["Part1"])
    assert "only the windows" in result["warnings"][0]
    with pytest.raises(ValueError, match=r"Nothing was closed: .*no window.*\['Part1'\]"):
        close(never_saved_titles=["Draw1"])                                       # деталь ушла бы вместе с чертежом
    result = close(never_saved_titles=["Draw1"], discard_unsaved_changes=True)
    assert result["status"] == "warn" and result["closed_never_saved"] == ["Draw1"] and "['Part1']" in result["warnings"][0]
    part.Visible = drawing.Visible = True
    sw = session(part, drawing)
    result = close(never_saved_titles=["Part1", "Draw1"])                         # чертёж закрывается первым
    assert (result["status"], sw.log) == ("ok", [("close", "Draw1"), ("close", "Part1")])
    part.Visible = drawing.Visible = True
    sw = session(part, drawing)
    monkeypatch.setattr(sw, "CloseDoc", lambda _title: None)
    result = close(never_saved_titles=["Draw1"])
    assert (result["status"], result["warnings"]) == ("incomplete", ["SOLIDWORKS did not close ['Draw1']: repeat the call"])


def test_virtual_parts_go_with_their_never_saved_assembly(session):
    virtual = r"C:\Temp\VC~~\Assem1\Part7^Assem1.SLDPRT"
    session(Document("", uses=[virtual], title="Assem1"), Document(virtual, changed=True, shown=False))
    result = close(never_saved_titles=["Assem1"])                                 # они хранятся только в этой сборке
    assert (result["status"], result["closed_never_saved"], result["discarded_paths"]) == ("ok", ["Assem1"], [])


def test_document_that_did_not_close_is_not_called_closed(session, monkeypatch):
    sw = session(Document(PART, changed=True))
    monkeypatch.setattr(sw, "CloseDoc", lambda _name: None)
    with pytest.raises(RuntimeError, match="did not close .*p.SLDPRT; already saved: .*p.SLDPRT"):
        close(save_changes=True)


def test_error_while_closing_does_not_hide_what_was_done(session, monkeypatch):
    sw = session(Document(TOP, changed=True), Document(PART, changed=True))
    plain = sw.CloseDoc

    def busy(name):
        if name == PART:
            raise RuntimeError("Call was rejected by callee")
        plain(name)

    monkeypatch.setattr(sw, "CloseDoc", busy)
    result = close(paths=[TOP, PART], save_changes=True)
    assert result["status"] == "incomplete" and result["closed_paths"] == [TOP] and result["still_open"] == [PART]
    assert result["saved_paths"] == [PART, TOP] and "rejected" in result["errors"][0]


def test_mark_that_cannot_be_restored_does_not_hide_the_answer(session, monkeypatch):
    def busy(_document):
        raise RuntimeError("Call was rejected by callee")
    monkeypatch.setattr(Document, "SetSaveFlag", busy)
    documents = lambda: (Document(PART, changed=True), Document(OTHER, uses=(PART,)), Document(TOP, changed=True))
    session(*documents())
    result = close(paths=[TOP, PART], discard_unsaved_changes=True)
    assert result["closed_paths"] == result["discarded_paths"] == [TOP] and result["changes_in_memory"] == [PART]
    assert "could not be marked as unsaved again (Call was rejected" in result["warnings"][1]
    session(*documents())
    result = close()
    assert result["status"] == "warn" and result["still_loaded"] and "could not be marked" in result["warnings"][1]


@pytest.mark.parametrize(("suppressed", "refused"), [((), False), ((PART,), True)])
def test_drawing_holds_a_part_only_through_its_loaded_assembly(session, suppressed, refused):
    sw = session(Document(TOP, uses=(PART,)), Document(DRW, uses=(OTHER, PART), suppressed=suppressed),
                 Document(OTHER, uses=(PART,), shown=False, suppressed=suppressed), Document(PART, changed=True, shown=False))
    if refused:
        with pytest.raises(ValueError, match="nothing was closed.*p.SLDPRT"):
            close(paths=[TOP])
        assert sw.log == []
    else:
        assert close(paths=[TOP])["discarded_paths"] == [] and paths(sw) == [DRW, OTHER, PART]


def test_drawing_holds_the_part_it_shows(session):
    sw = session(Document(TOP, uses=(PART,)), Document(DRW, uses=(PART,)), Document(PART, changed=True, shown=False))
    assert close(paths=[TOP])["status"] == "ok" and paths(sw) == [DRW, PART]


def test_refusal_names_everything_that_discarding_would_drop(session):
    session(Document(TOP, uses=(PART,)), Document(PART, changed=True, shown=False), Document(OTHER, changed=True))
    with pytest.raises(ValueError, match="drops the changes of every document it closes, here also .*other.SLDASM"):
        close(close_all=True)


@pytest.mark.parametrize("request_", [{}, {"paths": [TOP]}])
def test_virtual_part_is_saved_with_its_assembly(session, monkeypatch, request_):
    virtual = r"C:\temp\Copy of p^top.SLDPRT"
    sw = session(Document(TOP, changed=True, uses=(virtual,)), Document(virtual, changed=True, shown=False))
    plain = sw.save

    def save(document):
        sw.documents[1].changed = False          # замер: сохранение сборки снимает пометку виртуальной детали
        return plain(document)

    monkeypatch.setattr(sw_connect, "save_document", save)
    assert close(save_changes=True, **request_)["status"] == "ok" and sw.documents == []
    sw = session(Document(TOP, changed=True, uses=(virtual,)), Document(virtual, changed=True, shown=False))
    with pytest.raises(ValueError, match="nothing was closed.*already saved: .*top.SLDASM"):
        close(save_changes=True, **request_)     # пометка осталась и после сохранения сборки
