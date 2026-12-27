"""What solidworks_open_document reports about load codes and components without a file (no SOLIDWORKS needed).

The states, codes and paths below repeat what SOLIDWORKS 2026 answered for the same situations."""
import pytest

pytest.importorskip("pythoncom", reason="the shared COM reader needs pywin32")

from scripts import sw_open_report  # noqa: E402
from scripts.sw_open_report import report_open  # noqa: E402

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
    sw_open_report._lost_at_load.clear()


def ask(assembly, load, *files, **kwargs):
    return report_open(assembly, TOP, 2, load, exists=lambda path: path in files, **kwargs)


def test_lost_files_are_named_once_with_what_to_do():
    assembly = Assembly(Component("plate-1"), Component("sub-1/bolt-1", r"C:\w\bolt.SLDPRT", 0), Component("sub-1/bolt-2", r"c:\W\BOLT.sldprt", 0))
    fields, notes = ask(assembly, LOST)
    assert fields["components"] == {"components": 3, "suppressed": 2, "missing_files": 2, "missing": [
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
    bolt = Component("bolt-1", r"C:\w\bolt.SLDPRT", 0)
    assembly = Assembly(Component("plate-1"), bolt, Component("spare-1", state=0))
    ask(assembly, LOST, r"C:\w\plate.SLDPRT")
    fields, notes = ask(assembly, REUSED, r"C:\w\plate.SLDPRT", r"C:\w\bolt.SLDPRT")  # the file is back, the document is the same
    assert fields["already_open"] is True and fields["components"]["not_loaded"] == ["bolt-1"]
    assert len(notes) == 1 and "was not reloaded" in notes[0] and "save your own changes" in notes[0]
    bolt.state = 2  # closed and opened again
    assert ask(assembly, CLEAN)[1] == [] and ask(assembly, REUSED)[1] == []


def test_only_suppressed_state_counts_as_suppressed():
    states = Assembly(*(Component(f"p-{state}", state=state) for state in (0, 1, 2, 3, 4)))  # 1 and 4 are lightweight: shown and measured
    assert ask(states, CLEAN) == ({"components": {"components": 5, "suppressed": 1, "missing_files": 0}}, [])


def test_a_check_cut_by_the_time_limit_says_so():
    lost = Assembly(*(Component(f"p-{i}", rf"\\old\p{i}.SLDPRT", 0) for i in range(9)))
    ticks = iter([0.0, 1.0, 99.0])
    fields, notes = ask(lost, LOST, clock=lambda: next(ticks))
    assert (fields["components"]["components_checked"], fields["components"]["missing_files"]) == (2, 2)
    assert "only 2 of 9 components were checked" in notes[1]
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


def test_a_loss_the_component_list_does_not_explain_is_still_reported():
    fields, notes = ask(Assembly(Component("plate-1")), LOST)
    assert fields["components"]["missing_files"] == 0 and "FileNotFound" in notes[0]
