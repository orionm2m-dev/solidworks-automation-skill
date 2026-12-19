"""Sketch shapes land on the requested coordinates: no snapping to the origin or an axis, and a mismatch is refused."""
import math
import sys
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / "mcp-server"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

import server  # noqa: E402
from scripts import sw_part  # noqa: E402


class Segment:
    def __init__(self, kind, start=None, end=None, center=None, radius=None, construction=False):
        self._kind, self._start, self._end, self._center, self._radius = kind, start, end, center, radius
        self.ConstructionGeometry = construction

    def GetType(self):
        return self._kind

    def GetStartPoint2(self):
        return SimpleNamespace(X=self._start[0], Y=self._start[1])

    def GetEndPoint2(self):
        return SimpleNamespace(X=self._end[0], Y=self._end[1])

    def GetCenterPoint2(self):
        return SimpleNamespace(X=self._center[0], Y=self._center[1])

    def GetRadius(self):
        return self._radius


class SnappingManager:
    """Snaps like SOLIDWORKS 2026: points within 0.6 mm of an axis move onto it while AutoInference is on."""

    def __init__(self):
        self.AddToDB = False
        self.AutoInference = True
        self.ActiveSketch = self
        self.segments = []

    def GetSketchSegments(self):
        return tuple(self.segments)

    def _snap(self, x, y):
        if self.AutoInference:
            x, y = (0.0 if abs(v) < 0.0006 else v for v in (x, y))
        return x, y

    def _loop(self, points):
        self.segments += [Segment(0, a, b) for a, b in zip(points, points[1:] + points[:1])]

    def CreateCircleByRadius(self, x, y, _z, r):
        self.segments.append(Segment(1, center=self._snap(x, y), radius=r))
        return self.segments[-1]

    def CreateCenterRectangle(self, x, y, _z, x2, y2, _z2):
        x, y = self._snap(x, y)
        w, h = x2 - x, y2 - y
        self._loop([(x - w, y - h), (x + w, y - h), (x + w, y + h), (x - w, y + h)])
        self.segments.append(Segment(0, (x - w, y - h), (x + w, y + h), construction=True))
        return self.segments

    def CreateCornerRectangle(self, x, y, _z, x2, y2, _z2):
        self._loop([(x, y), (x2, y), (x2, y2), (x, y2)])
        return self.segments

    def CreatePolygon(self, x, y, _z, x2, y2, _z2, sides, _inscribed):
        x, y = self._snap(x, y)
        r, a = math.hypot(x2 - x, y2 - y), math.atan2(y2 - y, x2 - x)
        self.segments.append(Segment(1, center=(x, y), radius=r * math.cos(math.pi / sides)))
        self._loop([(x + r * math.cos(a + 2 * math.pi * i / sides), y + r * math.sin(a + 2 * math.pi * i / sides))
                    for i in range(sides)])
        return self.segments

    def CreateSketchSlot(self, _kind, _length, width, x1, y1, _z1, x2, y2, _z2, *_rest):
        (x1, y1), (x2, y2), r = self._snap(x1, y1), self._snap(x2, y2), width / 2
        n = math.hypot(x2 - x1, y2 - y1)
        nx, ny = -(y2 - y1) / n * r, (x2 - x1) / n * r
        self.segments += [Segment(1, center=(x1, y1), radius=r), Segment(1, center=(x2, y2), radius=r),
                          Segment(0, (x1 + nx, y1 + ny), (x2 + nx, y2 + ny)), Segment(0, (x1 - nx, y1 - ny), (x2 - nx, y2 - ny)),
                          Segment(0, (x1, y1), (x2, y2), construction=True)]
        return self


def params(shape, **kw):
    base = dict(shape=shape, center_x_mm=0.4, center_y_mm=0.3, radius_mm=None, inner_radius_mm=None, width_mm=None,
                height_mm=None, corner_x2_mm=None, corner_y2_mm=None, slot_end_x_mm=None, slot_end_y_mm=None, sides=6)
    return SimpleNamespace(**{**base, **kw})


def draw(model, p):
    mm = lambda v: v / 1000.0  # noqa: E731
    if p.shape == "circle":
        sw_part.sketch_circle(model, mm(p.center_x_mm), mm(p.center_y_mm), mm(p.radius_mm))
    elif p.shape == "ring":
        for r in (p.radius_mm, p.inner_radius_mm):
            sw_part.sketch_circle(model, mm(p.center_x_mm), mm(p.center_y_mm), mm(r))
    elif p.shape == "rectangle":
        sw_part.sketch_rectangle(model, mm(p.center_x_mm), mm(p.center_y_mm), mm(p.width_mm), mm(p.height_mm))
    elif p.shape == "corner_rectangle":
        sw_part.sketch_corner_rectangle(model, mm(p.center_x_mm), mm(p.center_y_mm), mm(p.corner_x2_mm), mm(p.corner_y2_mm))
    elif p.shape == "slot":
        sw_part.sketch_slot(model, mm(p.center_x_mm), mm(p.center_y_mm), mm(p.slot_end_x_mm), mm(p.slot_end_y_mm), mm(p.radius_mm))
    else:
        sw_part.sketch_polygon(model, mm(p.center_x_mm), mm(p.center_y_mm), mm(p.radius_mm), p.sides)


SHAPES = [
    params("circle", radius_mm=2.0),
    params("ring", radius_mm=2.0, inner_radius_mm=1.0),
    params("rectangle", width_mm=3.0, height_mm=2.0),
    params("corner_rectangle", corner_x2_mm=-1.8, corner_y2_mm=5.0),
    params("slot", center_x_mm=-1.8, center_y_mm=36.0, slot_end_x_mm=0.4, slot_end_y_mm=36.0, radius_mm=0.3),
    params("slot", center_x_mm=-1.8, center_y_mm=20.0, slot_end_x_mm=0.4, slot_end_y_mm=20.3, radius_mm=0.3),
    params("polygon", radius_mm=2.0),
    params("polygon", radius_mm=2.0, sides=5),
]


@pytest.mark.parametrize("p", SHAPES, ids=lambda p: p.shape)
def test_shapes_next_to_the_axes_are_drawn_where_asked(p):
    model = SimpleNamespace(SketchManager=SnappingManager())
    draw(model, p)
    assert sw_part.sketch_geometry_deviation(model, *server._expected_sketch_geometry(p)) < 1e-9
    assert server._sketch_mismatch(model, p) is None
    assert (model.SketchManager.AddToDB, model.SketchManager.AutoInference) == (False, True)


def test_a_snapped_shape_is_refused():
    class StuckInference(SnappingManager):  # the switch is accepted but has no effect
        def _snap(self, x, y):
            return tuple(0.0 if abs(v) < 0.0006 else v for v in (x, y))

    p = SHAPES[4]
    model = SimpleNamespace(SketchManager=StuckInference())
    draw(model, p)
    error = server._sketch_mismatch(model, p)
    assert error["error_code"] == "SW_SKETCH_GEOMETRY_MISMATCH" and error["deviation_mm"] == 0.4


def test_a_shape_that_was_not_drawn_is_refused():
    model = SimpleNamespace(SketchManager=SnappingManager())
    assert "missing or extra" in server._sketch_mismatch(model, SHAPES[0])["message"]


def test_no_open_sketch_is_refused_unreadable_one_and_profile_are_not_judged():
    closed = SimpleNamespace(SketchManager=SimpleNamespace(ActiveSketch=None))  # a sketch was open: InsertSketch closed it
    assert server._sketch_mismatch(closed, SHAPES[0])["deviation_mm"] is None
    assert server._sketch_mismatch(SimpleNamespace(SketchManager=SimpleNamespace(ActiveSketch=object())), SHAPES[0]) is None
    assert server._sketch_mismatch(SimpleNamespace(SketchManager=SnappingManager()), params("profile")) is None


def test_the_tool_names_the_sketch_and_builds_nothing(monkeypatch):
    class StuckInference(SnappingManager):
        def _snap(self, x, y):
            return tuple(0.0 if abs(v) < 0.0006 else v for v in (x, y))

    @contextmanager
    def fake_sketch(_model, _plane):
        yield "Sketch7"

    def no_feature(*_args, **_kwargs):
        raise AssertionError("a feature was built from a wrong sketch")

    model = SimpleNamespace(SketchManager=StuckInference())
    server._load_automation_modules()
    monkeypatch.setattr(server, "_active_part_required", lambda _params: (None, model))
    monkeypatch.setattr(server, "_run_locked", lambda op, _format, **_kwargs: op())
    monkeypatch.setattr(server, "sketch", fake_sketch)
    monkeypatch.setattr(server, "extrude_boss", no_feature)
    answer = server.solidworks_sketch_and_extrude(server.SolidWorksSketchOnPlaneInput(
        shape="slot", center_x_mm=-1.8, center_y_mm=36, slot_end_x_mm=0.4, slot_end_y_mm=36, radius_mm=0.3, depth_mm=1))
    assert (answer["status"], answer["feature_created"], answer["sketch_name"]) == ("error", False, "Sketch7")


def test_settings_are_restored_after_an_error():
    manager = SnappingManager()
    with pytest.raises(ValueError):
        with sw_part.exact_sketch_entry(SimpleNamespace(SketchManager=manager)):
            assert (manager.AddToDB, manager.AutoInference) == (True, False)
            raise ValueError
    assert (manager.AddToDB, manager.AutoInference) == (False, True)
