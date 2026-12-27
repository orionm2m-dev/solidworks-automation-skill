"""What solidworks_open_document reports about load codes and components without a file (no SOLIDWORKS needed).

The states, codes and paths below repeat what SOLIDWORKS 2026 answered for the same situations."""
import pytest

pytest.importorskip("pythoncom", reason="the shared COM reader needs pywin32")

from scripts import sw_open_report  # noqa: E402
from scripts.sw_open_report import forget_closed, report_open  # noqa: E402

TOP = r"C:\w\top.SLDASM"
LOST = {"errors": 2, "warnings": 0, "reused": False}
CLEAN = {"errors": 0, "warnings": 0, "reused": False}
REUSED = {"errors": 0, "warnings": 0, "reused": True}


class Component:
    def __init__(self, name, path=r"C:\w\plate.SLDPRT", state=2):
        self.Name2, self.GetPathName, self.state = name, path, state

    def GetSuppression(self):
        if self.state is None:
            raise RuntimeError("RPC_E_CALL_REJECTED")
        return self.state


class Assembly:
    GetPathName = TOP

    def __init__(self, *components):
        self.components = components

    def GetComponents(self, top_level_only):
        assert top_level_only is False
        return self.components or None


@pytest.fixture(autouse=True)
def forget():
    sw_open_report._loaded.clear()


def ask(assembly, load, *files, **kwargs):
    return report_open(assembly, TOP, 2, load, exists=lambda path: path in files, **kwargs)


def test_lost_files_are_named_once_with_what_to_do():
    assembly = Assembly(Component("plate-1"), Component("sub-1/bolt-1", r"C:\w\bolt.SLDPRT", 0), Component("sub-1/bolt-2", r"c:\W\BOLT.sldprt", 0))
    fields, notes = ask(assembly, LOST)
    assert fields["components"] == {"components": 3, "suppressed": 2, "missing_files": 2, "missing_count": 2, "missing": [
        {"name": "sub-1/bolt-1", "path": r"C:\w\bolt.SLDPRT"}, {"name": "sub-1/bolt-2", "path": r"c:\W\BOLT.sldprt"}]}
    assert fields["load_errors"]["code"] == 2 and "already_open" not in fields and len(notes) == 1
    assert notes[0].startswith("2 of 3 components were not loaded") and "sub-1/bolt-1, sub-1/bolt-2" in notes[0]
    assert "discard_unsaved_changes=true" in notes[0] and "open it again" in notes[0]  # a plain close is refused: marked as changed


def test_a_deliberately_suppressed_component_with_an_outdated_path_is_no_loss():
    """A moved assembly keeps the old path of a suppressed component; SOLIDWORKS gives no error code for it."""
    assembly = Assembly(Component("plate-1"), Component("bolt-1", r"D:\old\bolt.SLDPRT", 0))
    assert ask(assembly, CLEAN) == ({"components": {"components": 2, "suppressed": 1, "missing_files": 0}}, [])
    assembly.components += (Component("nut-1", r"D:\old\nut.SLDPRT", 0),)  # now a third one is really lost
    fields, _ = ask(assembly, LOST, r"C:\w\bolt.SLDPRT")
    assert [item["name"] for item in fields["components"]["missing"]] == ["nut-1"]


def test_an_open_assembly_does_not_pick_up_files_added_later():
    plate, bolt_file = r"C:\w\plate.SLDPRT", r"C:\w\bolt.SLDPRT"
    bolt = Component("bolt-1", bolt_file, 0)
    assembly = Assembly(Component("plate-1"), bolt, Component("spare-1", state=0))
    first = ask(assembly, LOST, plate)
    fields, notes = ask(assembly, REUSED, plate)  # nothing has changed: the same answer, not a clean one
    assert fields.pop("already_open") is True and (fields, notes) == first and fields["components"]["missing_files"] == 1
    fields, notes = ask(assembly, REUSED, plate, bolt_file)  # the file is back, the document is the same
    assert (fields["components"]["missing_files"], fields["components"]["not_loaded"]) == (0, [{"name": "bolt-1", "path": bolt_file}])
    assert len(notes) == 1 and "is not reloaded" in notes[0] and "save your own changes" in notes[0]
    bolt.state = 2  # resolved by hand, or closed and opened again
    fields, notes = ask(assembly, REUSED, plate, bolt_file)
    assert notes == [] and "load_errors" not in fields
    bolt.state = 0  # now suppressed on purpose: the old loss is over
    assert ask(assembly, REUSED, plate, bolt_file)[1] == []


BOLT = {"name": "bolt-1", "path": r"C:\w\bolt.SLDPRT"}
SUB = r"C:\w\sub.SLDASM"


def damaged():
    return Assembly(Component("plate-1"), Component(*BOLT.values(), 0))


def test_an_assembly_loaded_by_something_else_is_not_called_clean():
    """A restarted server, a copy made by Save As, another tool: nobody saw the load code."""
    fields, notes = report_open(damaged(), SUB, 2, REUSED, exists=lambda _p: False)
    assert fields["components"]["missing_files"] is None and fields["components"]["suppressed_without_file"] == [BOLT]
    assert len(notes) == 1 and "unknown" in notes[0] and "on purpose" in notes[0]
    fields, notes = report_open(damaged(), SUB, 2, REUSED, exists=lambda _p: True)
    assert fields["components"] == {"components": 2, "suppressed": 1, "missing_files": None} and notes == []


def test_a_loss_is_seen_in_every_assembly_of_the_same_process():
    """SOLIDWORKS 2026 gives no error code for a parent assembly when its damaged subassembly is already in memory."""
    report_open(damaged(), SUB, 2, LOST, 7, exists=lambda _p: False)
    top = Assembly(Component("sub-1/plate-1"), Component("sub-1/bolt-1", BOLT["path"], 0), Component("spare-1", r"D:\old\spare.SLDPRT", 0))
    fields, notes = report_open(top, TOP, 2, CLEAN, 7, exists=lambda _p: False)
    assert [item["name"] for item in fields["components"]["missing"]] == ["sub-1/bolt-1"] and len(notes) == 1
    fields, notes = report_open(top, TOP, 2, REUSED, 7, exists=lambda path: path == BOLT["path"])
    assert [item["name"] for item in fields["components"]["not_loaded"]] == ["sub-1/bolt-1"] and len(notes) == 1
    assert report_open(top, TOP, 2, CLEAN, 8, exists=lambda _p: False)[1] == []  # another SOLIDWORKS process


def test_a_closed_document_is_forgotten():
    """Closed, then loaded again by a parent assembly: neither the old clean result nor the old loss is valid."""
    report_open(Assembly(Component("plate-1")), SUB, 2, CLEAN, 7)
    forget_closed(7, lambda _path: True)
    assert report_open(damaged(), SUB, 2, REUSED, 7, exists=lambda _p: False)[0]["components"]["missing_files"] == 0
    asked = []
    forget_closed(7, asked.append)
    assert asked == [r"c:\w\sub.sldasm"]
    assert report_open(damaged(), SUB, 2, REUSED, 7, exists=lambda _p: False)[0]["components"]["missing_files"] is None
    report_open(damaged(), SUB, 2, LOST, 7, exists=lambda _p: False)
    forget_closed(7, lambda path: 1 / 0)  # an unreadable session is not trusted either
    assert report_open(damaged(), SUB, 2, REUSED, 7, exists=lambda _p: True)[1] == []


def test_only_suppressed_state_counts_as_suppressed():
    states = Assembly(*(Component(f"p-{state}", state=state) for state in (0, 1, 2, 3, 4)))  # 1 and 4 are lightweight: shown and measured
    assert ask(states, CLEAN) == ({"components": {"components": 5, "suppressed": 1, "missing_files": 0}}, [])


def test_a_check_cut_by_the_time_limit_says_so():
    lost = Assembly(*(Component(f"p-{i}", rf"\\old\p{i}.SLDPRT", 0) for i in range(9)))
    ticks = iter([0.0, 1.0, 99.0])
    fields, notes = ask(lost, LOST, clock=lambda: next(ticks))
    assert (fields["components"]["components_checked"], fields["components"]["missing_files"]) == (2, 2)
    assert "only 2 of 9 components were checked" in notes[1]
    fields, notes = ask(lost, REUSED)  # enough time now: the rest is found too
    assert fields["components"]["missing_files"] == 9 and len(notes) == 1
    ticks = iter([0.0, 1.0, 99.0])
    fields, notes = ask(lost, CLEAN, clock=lambda: next(ticks))  # nothing was lost: a large assembly is no reason to warn
    assert fields["components"]["components_checked"] == 2 and notes == []


def test_what_could_not_be_read_is_not_passed_as_checked():
    fields, notes = ask(Assembly(Component("bad-1", state=None)), CLEAN)
    assert fields["components"]["unreadable"] == 1 and notes == ["1 component(s) could not be read"]
    fields, notes = report_open(object(), TOP, 2, CLEAN)
    assert fields["components"]["components"] is None and "not checked" in notes[0]
    assert ask(Assembly(), CLEAN) == ({"components": {"components": 0, "suppressed": 0, "missing_files": 0}}, [])


def test_load_codes_of_parts_and_drawings():
    assert report_open(object(), r"C:\w\p.SLDPRT", 1, CLEAN) == ({}, [])
    fields, notes = report_open(object(), r"C:\w\p.SLDPRT", 1, {"warnings": 2 | 32})
    assert notes == [] and "ReadOnly" in fields["load_warnings"]["names"] and "NeedsRegen" in fields["load_warnings"]["names"]
    assert report_open(object(), "", 3, {"warnings": 1048576})[1] == ["SOLIDWORKS reports missing external references"]
    fields, notes = report_open(object(), r"C:\w\d.SLDDRW", 3, LOST)
    assert notes == [f"SOLIDWORKS opened the document but reported: {fields['load_errors']['names']}"]
    repeated = report_open(object(), r"c:\W\d.slddrw", 3, REUSED)  # still the same unhealthy load
    assert repeated == ({"already_open": True, **fields}, notes)


def test_a_loss_the_component_list_does_not_explain_is_still_reported():
    fields, notes = ask(Assembly(Component("plate-1")), LOST)
    assert fields["components"]["missing_files"] == 0 and "FileNotFound" in notes[0]
