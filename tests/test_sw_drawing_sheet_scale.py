"""Sheet scale in 2D drawing tools: sheet-sketch geometry is in sheet-scale units, the sheet scale is kept when the first
model view is inserted, reference geometry (origins, axes, coordinate systems) is hidden. No COM: fakes only."""
import sys
import types
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))


@pytest.fixture()
def m(monkeypatch):
    """The module with a COM-free scripts.sw_connect (the real one installs pywin32 on import)."""
    def get_com_member(obj, name, *args):
        member = getattr(obj, name)
        if args:
            return member(*args)
        return member() if callable(member) else member
    fake = types.ModuleType("scripts.sw_connect")
    fake.get_com_member = get_com_member
    monkeypatch.setitem(sys.modules, "scripts.sw_connect", fake)
    from scripts import sw_drawing_2d
    return sw_drawing_2d


class Point:
    def __init__(self, x_mm, y_mm):
        self.X, self.Y = x_mm / 1000, y_mm / 1000


class Line:
    """A sheet-sketch line stored in sketch coordinates (metres)."""
    def __init__(self, a, b):
        self.a, self.b = a, b
        self.Layer, self.Width, self.Style, self.Color, self.ConstructionGeometry = "", 0, 0, 0, False

    def GetType(self):
        return 0

    def GetStartPoint2(self):
        return Point(self.a[0] * 1000, self.a[1] * 1000)

    def GetEndPoint2(self):
        return Point(self.b[0] * 1000, self.b[1] * 1000)


class Sheet:
    def __init__(self, scale=(1.0, 20.0)):
        self.props = [12, 13, scale[0], scale[1], True, 0.42, 0.297, False]
        self.calls = []

    def GetProperties2(self):
        return list(self.props)

    def SetProperties2(self, paper, templ, s1, s2, first, w, h, same):
        self.calls.append((paper, templ, s1, s2, first, w, h, same))
        self.props[2], self.props[3] = s1, s2
        return True


def test_scale_from_sheet_properties(m):
    assert m.sheet_scale_from_properties([12, 13, 1.0, 20.0, True, 0.42, 0.297, False]) == pytest.approx(0.05)
    assert m.sheet_scale_from_properties([12, 13, 2.0, 1.0]) == 2.0
    assert m.sheet_scale_from_properties([]) == 1.0          # unreadable: 1:1
    assert m.sheet_scale_from_properties([12, 13, 0, 0]) == 1.0


def test_sheet_sketch_readback_is_in_paper_millimetres(m):
    # A 6 mm cross arm at x 297..303 on a 1:20 sheet lives in the sketch at 5940..6060 mm.
    seg = Line((5.94, 4.0), (6.06, 4.0))
    rec = m._segment_record(seg, 0.05)
    assert rec["points_mm"] == [(297.0, 200.0), (303.0, 200.0)]
    assert m._segment_in_box(seg, (290, 190, 310, 210), 0.05)
    assert not m._segment_in_box(seg, (290, 190, 310, 210))  # unscaled: the old check missed it


def test_placement_error(m):
    assert m.placement_error([([(297.0, 200.0), (303.0, 200.0)], [(297, 200), (303, 200)])]) == 0.0
    # geometry drawn at 1/20 of the requested place (sheet scale ignored)
    assert m.placement_error([([(14.85, 10.0), (15.15, 10.0)], [(297, 200), (303, 200)])]) == pytest.approx(287.85)  # 303 - 15.15
    assert m.placement_error([(None, [(0, 0), (1, 1)])]) is None


def test_set_sheet_scale_keeps_paper_and_format(m):
    sheet = Sheet((1.0, 20.0))
    assert m._set_sheet_scale(sheet, (1, 1)) == [1.0, 1.0]
    assert sheet.calls == [(12, 13, 1.0, 1.0, True, 0.42, 0.297, False)]
    with pytest.raises(ValueError):
        m._set_sheet_scale(sheet, (0, 1))

    class Stubborn(Sheet):
        def SetProperties2(self, *args):
            return False
    with pytest.raises(RuntimeError, match="readback"):
        m._set_sheet_scale(Stubborn((1.0, 20.0)), (1, 1))


def test_sheet_scale_after_first_view(m):
    auto = [12, 13, 1.0, 20.0]
    info = m.sheet_scale_after_views([1.0, 1.0], auto, True, True)
    assert info["restore"] and info["after_insert"] == [1.0, 20.0]
    info = m.sheet_scale_after_views([1.0, 1.0], auto, False, True)  # a view follows the sheet scale: do not touch
    assert "restore" not in info and "warning" in info
    info = m.sheet_scale_after_views([1.0, 1.0], auto, True, False)
    assert "restore" not in info and "warning" in info
    info = m.sheet_scale_after_views([1.0, 20.0], auto, True, True)  # unchanged
    assert "restore" not in info and "warning" not in info


def test_hide_reference_geometry_never_hides_sketches(m):
    class Ext:
        def __init__(self):
            self.state = {}

        def SetUserPreferenceToggle(self, code, option, value):
            self.state[code] = value
            return True

        def GetUserPreferenceToggle(self, code, option):
            return self.state.get(code, True)

    draw = types.SimpleNamespace(Extension=Ext())
    out = m.hide_reference_geometry(draw)
    assert all(v is True for v in out.values()) and out["origins"] and out["coordinate_systems"]
    assert draw.Extension.state[6] is False and draw.Extension.state[13] is False
    assert 196 not in draw.Extension.state  # swDisplaySketches: sheet-sketch lines must print
    assert 198 not in draw.Extension.state  # not "hide all types" (it would hide sketches too)


def test_tool_inputs_take_sheet_scale_and_view_options():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
    import server
    p = server.SolidWorksDrawingNewFromTemplateInput(template_path="C:\\t\\A3.DRWDOT", save_as="C:\\o\\x.SLDDRW", sheet_scale=(1, 1))
    assert p.sheet_scale == (1.0, 1.0)
    with pytest.raises(Exception):
        server.SolidWorksDrawingNewFromTemplateInput(template_path="C:\\t\\A3.DRWDOT", save_as="C:\\o\\x.SLDDRW", sheet_scale=(0, 1))
    a = server.SolidWorksDrawingAddSheetInput(name="S2", template_path="C:\\t\\A3.DRWDOT")
    assert a.scale is None  # template keeps its own scale unless asked
    v = server.SolidWorksDrawingInsertModelViewsInput(model_path="C:\\m\\a.SLDASM", sheet="S1",
                                                      views=[{"named_view": "*Front", "center_mm": [100, 100], "scale": 0.2}])
    assert v.hide_reference_geometry is True and v.keep_sheet_scale is True
