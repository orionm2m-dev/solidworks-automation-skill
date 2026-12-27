"""Ось вращения из названного эскиза (без SolidWorks)."""
import math
from types import SimpleNamespace

import pytest

sw_part = pytest.importorskip("scripts.sw_part", reason="нужен pywin32")


class Segment:
    def __init__(self, log, name, kind=0, construction=False):
        self.log, self.name, self.kind, self.ConstructionGeometry = log, name, kind, construction

    def GetType(self):
        return self.kind

    def Select4(self, append, data):
        self.log.append((self.name, append, data.Mark))
        return True


class Feature:
    def __init__(self, log, name, segments=(), kind="ProfileFeature"):
        self.log, self.Name, self.segments, self.kind = log, name, segments, kind

    def GetTypeName2(self):
        return self.kind

    def GetSpecificFeature2(self):
        return SimpleNamespace(GetSketchSegments=lambda: tuple(self.segments) or None)

    def Select2(self, append, mark):
        self.log.append((self.Name, append, mark))
        return True


class Model:
    def __init__(self, axis_segments, log):
        self.features = {f.Name: f for f in (Feature(log, "Profile"), Feature(log, "Axis", axis_segments), Feature(log, "Plane", kind="RefPlane"))}
        self.SelectionManager = SimpleNamespace(CreateSelectData=lambda: SimpleNamespace(Mark=None))
        self.FeatureManager = SimpleNamespace(FeatureRevolve2=lambda *args: log.append(("revolve", args[8])) or "feature")

    def FeatureByName(self, name):
        return self.features.get(name)


@pytest.fixture()
def log(monkeypatch):
    monkeypatch.setattr(sw_part, "_ensure_sketch_selected", lambda _model, name: name)
    return []


@pytest.mark.parametrize("others", [
    [],
    [("side", 0, False), ("rim", 1, False)],      # осевая и другая геометрия
])
def test_centerline_is_selected_before_the_profile(log, others):
    segments = [Segment(log, *other) for other in others] + [Segment(log, "center", construction=True)]
    assert sw_part.revolve_boss(Model(segments, log), "Profile", math.pi, "Axis") == "feature"
    assert log == [("center", False, 16), ("Profile", True, 0), ("revolve", math.pi)]


def test_the_only_ordinary_line_serves_as_the_axis(log):
    segments = [Segment(log, "line"), Segment(log, "arc", kind=1, construction=True)]
    assert sw_part.revolve_boss(Model(segments, log), "Profile", math.pi, "Axis") == "feature"
    assert log[0] == ("line", False, 16)


@pytest.mark.parametrize(("segments", "name", "text"), [
    ([("a", 0, True), ("b", 0, True)], "Axis", "2 centerlines and 0 other lines"),
    ([("a", 0, False), ("b", 0, False)], "Axis", "0 centerlines and 2 other lines"),
    ([], "Axis", "0 centerlines and 0 other lines"),
    ([("a", 0, True)], "Plane", "Axis sketch not found: Plane"),
    ([("a", 0, True)], "Nothing", "Axis sketch not found: Nothing"),
])
def test_unclear_axis_is_refused_before_the_revolve(log, segments, name, text):
    with pytest.raises(ValueError, match=text):
        sw_part.revolve_boss(Model([Segment(log, *item) for item in segments], log), "Profile", math.pi, name)
    assert log == []


def test_without_axis_name_only_the_profile_is_used(log):
    assert sw_part.revolve_boss(Model([], log), "Profile", math.pi) == "feature"
    assert log == [("revolve", math.pi)]
