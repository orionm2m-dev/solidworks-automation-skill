"""What solidworks_open_document reports about load codes and components without a file (no SOLIDWORKS needed)."""
from scripts.sw_open_report import component_file_report, summarize_open


class Component:
    def __init__(self, name, path, state=2, virtual=False):
        self.Name2, self._path, self._state, self.IsVirtual = name, path, state, virtual

    def GetPathName(self):
        return self._path

    def GetSuppression(self):
        return self._state


class Broken(Component):
    def GetSuppression(self):
        raise RuntimeError("RPC_E_CALL_REJECTED")


class Assembly:
    def __init__(self, components):
        self._components = components

    def GetComponents(self, top_level_only):
        assert top_level_only is False
        return self._components


def test_missing_files_are_told_from_suppressed_and_virtual_components():
    asked = []

    def exists(path):
        asked.append(path)
        return path == r"C:\w\plate.SLDPRT"

    report = component_file_report(Assembly((
        Component("plate-1", r"C:\w\plate.SLDPRT"), Component("plate-2", r"c:\W\PLATE.sldprt", state=0),
        Component("bolt-1", r"C:\w\bolt.SLDPRT", state=0), Component("bolt-2", r"C:\w\bolt.SLDPRT", state=0),
        Component("label^asm-1", r"C:\tmp\label^asm.sldprt", state=0, virtual=True), Broken("bad-1", r"C:\w\plate.SLDPRT"))), exists)
    assert report == {"components": 6, "suppressed": 4, "missing_files": 2, "unreadable": 1, "missing": [
        {"name": "bolt-1", "path": r"C:\w\bolt.SLDPRT"}, {"name": "bolt-2", "path": r"C:\w\bolt.SLDPRT"}]}
    assert len(asked) == 3  # one look per file, however many components use it


def test_a_huge_assembly_is_reported_as_partly_checked():
    ticks = iter([0.0, 1.0, 2.0, 99.0])
    report = component_file_report(Assembly([Component(f"p-{i}", r"C:\w\p.SLDPRT") for i in range(9)]), lambda _p: True, lambda: next(ticks))
    assert (report["components"], report["components_checked"], report["missing_files"]) == (9, 3, 0)


def test_an_empty_or_unreadable_assembly_does_not_break_the_answer():
    assert component_file_report(Assembly(None)) == {"components": 0, "suppressed": 0, "missing_files": 0}
    fields, notes = summarize_open({}, component_file_report(object()))
    assert fields["components"]["components"] is None and "not checked" in notes[0]


def test_only_losses_change_the_status():
    clean = {"components": 2, "suppressed": 1, "missing_files": 0}
    assert summarize_open({"errors": 0, "warnings": 0}, clean) == ({"components": clean}, [])
    fields, notes = summarize_open({"errors": 0, "warnings": 2 | 32})
    assert notes == [] and "ReadOnly" in fields["load_warnings"]["names"] and "NeedsRegen" in fields["load_warnings"]["names"]
    assert summarize_open({"warnings": 1048576})[1] == ["SOLIDWORKS reports missing external references"]
    fields, notes = summarize_open({"errors": 2, "warnings": 0})
    assert fields["load_errors"]["code"] == 2 and "FileNotFound" in notes[0]
    lost = {"components": 12, "suppressed": 12, "missing_files": 12, "missing": [{"name": f"p-{i}", "path": "x"} for i in range(12)]}
    note = summarize_open({}, lost)[1][0]
    assert note.startswith("12 of 12 components have no file on this PC (p-0, p-1, p-2, p-3, p-4)")
