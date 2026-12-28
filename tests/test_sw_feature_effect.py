"""Изменил ли элемент деталь: число тел, объём и площадь до и после (без SolidWorks)."""
import json
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from scripts import sw_feature_effect, sw_part, sw_revolve
from scripts.sw_feature_effect import feature_effect, solid_state

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
import server  # noqa: E402


CALL = sw_feature_effect.pythoncom.DISPATCH_METHOD | sw_feature_effect.pythoncom.DISPATCH_PROPERTYGET


def _member(obj, name, *args):
    member = getattr(obj, name)
    return member(*args) if callable(member) else member


class Body:
    """Чтение имени — через сырой IDispatch, как в коде; площадь берётся условно по числу граней."""

    def __init__(self, name, faces, volume_mm3):
        self.Name, self.area, self.volume = name, faces * 1e-4, volume_mm3 * 1e-9

    def GetIDsOfNames(self, name):
        assert name == "Name"
        return 7

    def Invoke(self, dispid, _lcid, flags, want):
        assert (dispid, flags, want) == (7, CALL, True)     # без want pywin32 отдаёт None
        return self.Name


class Feature:
    def __init__(self, faces, name="Boss2"):
        self.Name, self.faces = name, faces

    def GetFaceCount(self):
        return self.faces


class Model:
    def __init__(self, *bodies):
        self.bodies = list(bodies)
        self._oleobj_ = self

    def GetIDsOfNames(self, name):
        assert name == "GetBodies2"
        return 5

    def Invoke(self, dispid, _lcid, flags, want, kind, visible_only):
        assert (dispid, flags, want, kind, visible_only) == (5, CALL, True, 0, False)
        return tuple(self.bodies) or None

    def GetMassProperties(self):
        if self.bodies:
            return (0.0, 0.0, 0.0, sum(body.volume for body in self.bodies), sum(body.area for body in self.bodies)) + (0.0,) * 7
        return None                                     # пустая деталь


@pytest.fixture(autouse=True)
def members(monkeypatch):
    monkeypatch.setattr(sw_feature_effect, "get_com_member", _member)


# До, после, граней у элемента, вливается ли в тела, ожидаемые поля. Числа — замеры на SolidWorks 2026, кроме двух
# придуманных случаев в конце: они проверяют само сравнение.
CASES = {
    "внутри тела": ([("A", 3, 50265.482)], [("B", 3, 50265.482)], 0, True, {"material_changed": False}),
    "свои имена тел, внутри": ([("X", 3, 6283.185), ("Y", 3, 6283.185)], [("X", 3, 6283.185), ("Y", 3, 6283.185)], 0, True,
                               {"material_changed": False}),
    "часть снаружи": ([("A", 3, 50265.482)], [("B", 8, 53799.774)], 5, True, {}),
    "тот же контур, выше": ([("A", 3, 25132.741)], [("B", 3, 37699.112)], 2, True, {}),
    "отверстие заполнено вровень": ([("A", 4, 23561.945)], [("B", 3, 25132.741)], 2, True, {}),
    "первое тело": ([], [("A", 3, 50265.482)], 3, True, {"solid_bodies": {"before": 0, "after": 1}}),
    "не касается": ([("A", 3, 25132.741)], [("B", 3, 785.398), ("A", 3, 25132.741)], 3, True,
                    {"solid_bodies": {"before": 1, "after": 2}}),
    "перемычка через три тела": ([("A", 3, 6283.185), ("B", 3, 6283.185), ("C", 3, 6283.185)], [("D", 13, 19254.922)], 7, True,
                                 {"solid_bodies": {"before": 3, "after": 1}, "merged_bodies": ["A", "B", "C"]}),
    "третье тело не задето": ([("A", 3, 6283.185), ("B", 3, 6283.185), ("C", 3, 6283.185)], [("D", 9, 13000.0), ("C", 3, 6283.185)],
                              5, True, {"solid_bodies": {"before": 3, "after": 2}, "merged_bodies": ["A", "B"]}),
    "мост и отдельное тело": ([("A", 3, 3141.593), ("B", 3, 3141.593)], [("C[2]", 4, 1225.221), ("C[1]", 10, 7508.406)], 8, True, {}),
    "мост и касание третьего": ([("A", 3, 3141.593), ("B", 3, 3141.593), ("C", 3, 3141.593)],
                                [("D[2]", 7, 3754.203), ("D[1]", 10, 7508.406)], 9, True, {"solid_bodies": {"before": 3, "after": 2}}),
    "вырез удалил одно тело и задел другое": ([("A", 3, 6283.185), ("B", 3, 6283.185)], [("C", 4, 6000.0)], 1, False,
                                              {"solid_bodies": {"before": 2, "after": 1}}),
    "вырез удалил тело": ([("A", 3, 6283.185), ("B", 3, 6283.185)], [("A", 3, 6283.185)], 0, False,
                          {"solid_bodies": {"before": 2, "after": 1}}),
    "вырез разделил тело": ([("A", 6, 12000.0)], [("C2", 6, 3918.116), ("C1", 6, 3918.116)], 2, False,
                            {"solid_bodies": {"before": 1, "after": 2}}),
    "придумано: граней у элемента нет, но площадь изменилась": ([("A", 4, 23561.945)], [("B", 3, 23561.945)], 0, True, {}),
    "придумано: вырез без граней ничего не снял": ([("A", 6, 12000.0)], [("A", 6, 12000.0)], 0, False, {"material_changed": False}),
}


@pytest.mark.parametrize("case", CASES)
def test_effect_follows_measured_cases(case):
    before, after, faces, joins, expected = CASES[case]
    state = solid_state(Model(*(Body(*b) for b in before)))
    fields, note = feature_effect(Model(*(Body(*b) for b in after)), Feature(faces), state, joins)
    assert fields == expected
    assert bool(note) == ("material_changed" in expected)
    assert not note or ("inside existing material" in note) == joins


def test_small_real_change_without_own_faces_is_not_called_unchanged():
    state = solid_state(Model(Body("A", 4, 1e6)))
    assert feature_effect(Model(Body("B", 4, 1e6 + 10)), Feature(0), state) == ({}, None)
    assert feature_effect(Model(Body("B", 4, 1e6 + 1e-4)), Feature(0), state)[0] == {"material_changed": False}


def test_small_change_of_a_large_part_is_not_called_unchanged():
    """Плита 2000×1000×10 мм, точно заполненная пустота Ø1×0,7 мм: у бобышки своих граней нет."""
    void = 0.549779
    state = solid_state(Model(Body("A", 4, 2e7 - void)))
    assert feature_effect(Model(Body("B", 4, 2e7)), Feature(0), state) == ({}, None)


def test_bodies_without_mass_properties_give_no_verdict():
    class Unmeasured(Model):
        def GetMassProperties(self):
            return None

    model = Unmeasured(Body("A", 3, 1.0))
    state = solid_state(model)
    assert state == {"names": ["A"], "size": None}
    assert feature_effect(model, Feature(0), state) == ({}, None)
    assert feature_effect(model, Feature(0), {"names": ["A"], "size": (0.0, 0.0)}) == ({}, None)
    joined = feature_effect(Unmeasured(Body("C", 3, 2.0)), Feature(2), solid_state(Unmeasured(Body("A", 3, 1.0), Body("B", 3, 1.0))))
    assert joined == ({"solid_bodies": {"before": 2, "after": 1}, "merged_bodies": ["A", "B"]}, None)
    assert solid_state(Unmeasured()) == {"names": [], "size": (0.0, 0.0)}


def test_unreadable_bodies_give_no_verdict():
    class Broken(Model):
        def Invoke(self, *_args):
            raise RuntimeError("busy")

    assert solid_state(Broken()) is None
    assert feature_effect(Model(Body("A", 3, 1.0)), Feature(0), None) == ({}, None)
    assert feature_effect(Broken(), Feature(0), {"names": ["A"], "size": (1e-9, 3e-4)}) == ({}, None)


class Named(Feature):
    """Тело с автоматическим именем переименовывается вслед за элементом."""

    def __init__(self, faces, bodies):
        super().__init__(faces)
        self.bodies = [body for body in bodies if body.Name == "C"]

    def __setattr__(self, key, value):
        for body in getattr(self, "bodies", []) if key == "Name" else []:
            body.Name = value
        super().__setattr__(key, value)


class Manager:
    """Элемент строится: список тел модели меняется на заданный."""

    def __init__(self, model, after, faces):
        self.model, self.after, self.faces = model, after, faces

    def _build(self, *_args):
        self.model.bodies = [Body(*b) for b in self.after]
        return Named(self.faces, self.model.bodies)

    FeatureRevolve2 = FeatureExtrusion3 = FeatureCut4 = _build


class SketchManager:
    ActiveSketch, AddToDB = None, False

    def CreateCenterLine(self, *_args):
        return object()


def _run(monkeypatch, tool, params, before, after, faces, draw=lambda *_a: None):
    model = Model(*(Body(*b) for b in before))
    model.FeatureManager, model.SketchManager = Manager(model, after, faces), SketchManager()

    @contextmanager
    def fake_sketch(_model, _plane):
        yield "Sketch2"

    server._load_automation_modules()
    for name, value in {"_run_locked": lambda op, fmt: json.dumps(op()), "_active_part_required": lambda params: (None, model),
                        "sketch": fake_sketch, "sketch_profile": draw, "sketch_circle": lambda *_a: None,
                        "get_com_member": _member, "_model_summary": lambda _model: {}, "_sketch_mismatch": lambda *_a: None,
                        "set_feature_appearance": lambda *_a: True,
                        "extrude_cut_midplane": lambda model, *_a: model.FeatureManager.FeatureCut4(),
                        "extrude_midplane": lambda model, *_a: model.FeatureManager.FeatureExtrusion3(),
                        "revolve_boss": lambda model, *_a: model.FeatureManager.FeatureRevolve2(),
                        "extrude_boss": lambda model, *_a, **_k: model.FeatureManager.FeatureExtrusion3()}.items():
        monkeypatch.setattr(server, name, value)
    monkeypatch.setattr(sw_revolve, "_ensure_sketch_selected", lambda _model, ref: None)
    monkeypatch.setattr(sw_part, "extrude_cut_either_direction", lambda model, *_a, **_k: (model.FeatureManager.FeatureCut4(), False))
    return json.loads(tool(params))


REVOLVE = dict(plane_name="Front Plane", profile_points_mm=[[5, 10], [10, 10], [10, 20], [5, 20]], axis="sketch_y", angle_deg=180)


def _tool(name):
    return {
        "revolve": (server.solidworks_sketch_and_revolve, server.SolidWorksSketchAndRevolveInput(**REVOLVE)),
        "existing sketch": (server.solidworks_revolve, server.SolidWorksRevolveInput(sketch_name="Sketch2")),
        "extrude": (server.solidworks_sketch_and_extrude,
                    server.SolidWorksSketchOnPlaneInput(shape="circle", radius_mm=5, depth_mm=10, color="red")),
    }[name]


@pytest.mark.parametrize("name", ["revolve", "existing sketch", "extrude"])
def test_tool_warns_when_the_part_did_not_change(monkeypatch, name):
    result = _run(monkeypatch, *_tool(name), [("A", 3, 50265.482)], [("B", 3, 50265.482)], 0)
    assert result["status"] == "warn" and result["material_changed"] is False and result["feature_created"] is True
    assert "unchanged" in result["warnings"][0]
    assert not {"feature_box_mm", "body_box_mm", "direction_check", "feature_box_source"} & set(result)


@pytest.mark.parametrize("name", ["revolve", "existing sketch", "extrude"])
def test_tool_names_the_joined_bodies(monkeypatch, name):
    result = _run(monkeypatch, *_tool(name), [("A", 3, 6283.185), ("B", 3, 6283.185)], [("C", 9, 13000.0)], 4)
    assert result["status"] == "ok" and result["merged_bodies"] == ["A", "B"] and "warnings" not in result


@pytest.mark.parametrize("name", ["revolve", "extrude"])
def test_cut_that_deletes_one_body_and_trims_another_joins_nothing(monkeypatch, name):
    tool, params = _tool(name)
    result = _run(monkeypatch, tool, params.model_copy(update={"cut": True}), [("A", 3, 6283.185), ("B", 3, 6283.185)], [("C", 4, 6000.0)], 1)
    assert result["status"] == "ok" and result["solid_bodies"] == {"before": 2, "after": 1} and "merged_bodies" not in result


@pytest.mark.parametrize("name", ["revolve", "extrude"])
def test_joined_body_named_as_the_feature_is_not_lost(monkeypatch, name):
    tool, params = _tool(name)
    result = _run(monkeypatch, tool, params.model_copy(update={"feature_name": "A"}),
                  [("A", 3, 6283.185), ("B", 3, 6283.185)], [("C", 9, 13000.0)], 4)
    assert result["feature_name"] == "A" and result["merged_bodies"] == ["A", "B"]


@pytest.mark.parametrize(("name", "extra", "advised"), [
    ("revolve", {}, True), ("extrude", {}, True), ("extrude", {"midplane": True}, False), ("existing sketch", {}, False)])
def test_separate_body_is_advised_only_where_the_tool_takes_it(monkeypatch, name, extra, advised):
    tool, params = _tool(name)
    result = _run(monkeypatch, tool, params.model_copy(update=extra), [("A", 3, 100.0)], [("B", 3, 100.0)], 0)
    assert ("merge=false" in result["warnings"][0]) == advised


def test_revolve_tool_reports_points_moved_to_the_axis(monkeypatch):
    drawn = []
    params = server.SolidWorksSketchAndRevolveInput(**{**REVOLVE, "profile_points_mm": [[-0.0004, 0], [10, 0], [10, 20], [0.0012, 20]]})
    result = _run(monkeypatch, server.solidworks_sketch_and_revolve, params, [], [("A", 3, 6283.185)], 3,
                  draw=lambda _model, vertices: drawn.extend(vertices))
    assert result["moved_to_axis"] == {"profile_points": [0, 3], "max_shift_mm": 0.0012}
    assert [v[0] for v in drawn] == pytest.approx([0, 0.01, 0.01, 0], abs=1e-15)
