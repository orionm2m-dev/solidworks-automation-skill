"""@brief 旋转方向（中心线起点→终点的右手定则、reverse_direction）与旋转特征自身包围盒的离线测试。"""
import json
import math
import sys
from contextlib import contextmanager
from pathlib import Path

import pytest

from scripts import sw_revolve
from scripts.sw_revolve import axis_segment, revolve_feature_box, sketch_frame, sweep_box

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "mcp-server"))
import server  # noqa: E402

MM = 0.001
# 草图到模型变换的 ArrayData：[0:3] 草图 X、[3:6] 草图 Y、[6:9] 法向、[9:12] 平移、[12] 比例。
FRONT = [1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0, 1, 0, 0, 0]
RIGHT = [0, 0, -1, 0, 1, 0, 1, 0, 0, 0, 0, 0, 1, 0, 0, 0]  # 右视基准面：草图 X = 模型 -Z
SIN40, COS40 = math.sin(math.radians(40)), math.cos(math.radians(40))


def verts(points):
    return [(p[0] * MM, p[1] * MM, p[2] if len(p) == 3 else 0.0) for p in points]


def mm(box):
    return [round(v / MM, 6) for v in box]


def m(box):
    return [v * MM for v in box]


LUG = verts([[10, 0], [20, 0], [20, 8], [10, 8]])  # 截面 R10..R20、高 8，绕草图 Y 轴


def test_front_plane_sketch_y_turns_from_plus_x_toward_minus_z():
    p1, p2 = axis_segment("sketch_y", LUG)
    assert p1[1] < p2[1]  # 中心线由 -Y 画向 +Y
    assert mm(sweep_box(LUG, p1, p2, math.radians(90), FRONT)) == pytest.approx([0, 0, -20, 20, 8, 0], abs=1e-9)
    assert mm(sweep_box(LUG, p2, p1, math.radians(90), FRONT)) == pytest.approx([0, 0, 0, 20, 8, 20], abs=1e-9)
    assert mm(sweep_box(LUG, p1, p2, 2 * math.pi, FRONT)) == pytest.approx([-20, 0, -20, 20, 8, 20], abs=1e-9)


def test_right_plane_axis_towards_minus_sketch_x_turns_from_plus_y_toward_minus_x():
    # 现场记录：右视基准面，轴 [[0, y], [-5, y]]（模型 +Z），轮廓在轴上方 —— 从 +Y 转向 -X。
    profile = verts([[-20, 15], [-10, 15], [-10, 25], [-20, 25]])
    p1, p2 = axis_segment("points", profile, [(0.0, 0.010), (-0.005, 0.010)])
    box = mm(sweep_box(profile, p1, p2, math.radians(40), RIGHT))
    assert box == pytest.approx([-15 * SIN40, 10 + 5 * COS40, 10, 0, 25, 20], abs=1e-6)
    reverse = mm(sweep_box(profile, p2, p1, math.radians(40), RIGHT))
    assert reverse == pytest.approx([0, 10 + 5 * COS40, 10, 15 * SIN40, 25, 20], abs=1e-6)


def test_sweep_box_uses_the_exact_arc_extreme():
    # 顶边是向上凸的半圆（圆心 (15, 10)、半径 5），顶点只到 y = 10，弧顶在 y = 15。
    dome = verts([[10, 0], [20, 0], [20, 10, 1.0], [10, 10]])
    p1, p2 = axis_segment("sketch_y", dome)
    assert mm(sweep_box(dome, p1, p2, 2 * math.pi, FRONT)) == pytest.approx([-20, 0, -20, 20, 15, 20], abs=1e-9)
    # 200°：z 由 0 到 -20 再回到 +20·sin 20°。
    assert mm(sweep_box(dome, p1, p2, math.radians(200), FRONT)) == pytest.approx(
        [-20, 0, -20, 20, 15, 20 * math.sin(math.radians(20))], abs=1e-6)


def test_sketch_frame_rejects_bad_transform():
    with pytest.raises(ValueError):
        sketch_frame([1, 0, 0, 1, 0, 0, 0, 0, 1, 0, 0, 0, 1])  # 两轴重合
    with pytest.raises(ValueError):
        sketch_frame([1, 0, 0])
    assert sketch_frame(FRONT)[3] == 1.0


# 已有 360° 圆环（R10..R20、高 0..5），再在同一半径上合并一个 40° 凸耳（高到 8）：
# 内外圆柱面与底面并成整圈的面并归到新特征，只看面盒就是整个圆环。
EXPECTED = [10 * COS40, 0, -20 * SIN40, 20, 8, 0]
OPPOSITE = [10 * COS40, 0, 0, 20, 8, 20 * SIN40]
MERGED = [[-10, 0, -10, 10, 8, 10], [-20, 0, -20, 20, 8, 20], [-20, 0, -20, 20, 0, 20]]
OWN = [[10 * COS40, 8, -20 * SIN40, 20, 8, 0],           # 顶面扇形
       [10 * COS40, 5, -20 * SIN40, 20 * COS40, 8, -10 * SIN40],  # 40° 处端面
       [10, 5, 0, 20, 8, 0]]                              # 草图平面上的起始端面


def mirrored(box):
    return [box[0], box[1], -box[5], box[3], box[4], -box[2]]


def test_merged_faces_are_limited_to_the_swept_solid():
    faces = [m(b) for b in MERGED + OWN]
    box, source, check = revolve_feature_box(faces, m(EXPECTED), m(OPPOSITE))
    assert mm(box) == pytest.approx(EXPECTED, abs=1e-6)
    assert (source, check) == ("faces_in_sweep", "matches_rule")
    assert server._union_box_mm(faces) == pytest.approx([-20, 0, -20, 20, 8, 20])  # 旧算法：整个圆环


def test_faces_on_the_other_side_pick_the_opposite_sweep():
    faces = [m(mirrored(b)) for b in MERGED + OWN]
    box, source, check = revolve_feature_box(faces, m(EXPECTED), m(OPPOSITE))
    assert mm(box) == pytest.approx(OPPOSITE, abs=1e-6)
    assert check == "opposite_to_rule"


def test_feature_box_fallbacks():
    start_cap = [m(OWN[2])]
    box, source, check = revolve_feature_box(start_cap, m(EXPECTED), m(OPPOSITE))
    assert mm(box) == pytest.approx(OWN[2]) and check == "undetermined"
    box, source, check = revolve_feature_box([], m(EXPECTED), m(OPPOSITE))
    assert mm(box) == pytest.approx(EXPECTED) and (source, check) == ("sweep", "undetermined")
    box, source, check = revolve_feature_box([m(b) for b in MERGED], None)
    assert mm(box) == pytest.approx([-20, 0, -20, 20, 8, 20]) and (source, check) == ("faces", None)
    box, source, check = revolve_feature_box([m(b) for b in MERGED], m(EXPECTED))  # 360°：不核对方向
    assert check is None and source == "faces_in_sweep"
    assert revolve_feature_box([], None) == (None, "faces", None)


# ---- 工具层：假 SolidWorks 对象 ----

class FakeBody:
    def GetBodyBox(self):
        return tuple(m([-20, 0, -20, 20, 8, 20]))


class FakeFace:
    def __init__(self, box):
        self._box = tuple(m(box))

    def GetBox(self):
        return self._box

    def GetBody(self):
        return FakeBody()


class FakeFeature:
    def __init__(self, boxes):
        self.Name = "Revolve2"
        self._faces = [FakeFace(b) for b in boxes]

    def GetFaces(self):
        return self._faces


class FakeTransform:
    def __init__(self, data):
        self.ArrayData = tuple(data)

    def Inverse(self):
        return FakeTransform(self.ArrayData)


class FakeSketch:
    def __init__(self, data):
        self.ModelToSketchTransform = FakeTransform(data)


class FakeSketchManager:
    def __init__(self, active):
        self.AddToDB = False
        self.ActiveSketch = active
        self.centerlines = []

    def CreateCenterLine(self, *args):
        self.centerlines.append(args)
        return object()


class FakeFeatureManager:
    def __init__(self, feature):
        self.feature = feature
        self.revolves = []

    def FeatureRevolve2(self, *args):
        self.revolves.append(args)
        return self.feature


class FakeModel:
    def __init__(self, feature, active_sketch):
        self.SketchManager = FakeSketchManager(active_sketch)
        self.FeatureManager = FakeFeatureManager(feature)


def _member(obj, name, *args):
    member = getattr(obj, name)
    if args:
        return member(*args)
    return member() if callable(member) else member


class Ref:
    def __init__(self, sketch_obj):
        self.sketch = sketch_obj

    def __str__(self):
        return "Sketch3"


def _run(monkeypatch, model, sketch_obj, **kwargs):
    @contextmanager
    def fake_sketch(_model, plane_name):
        yield Ref(sketch_obj)

    server._load_automation_modules()
    monkeypatch.setattr(server, "_run_locked", lambda op, fmt: json.dumps(op()))
    monkeypatch.setattr(server, "_active_part_required", lambda params: (None, model))
    monkeypatch.setattr(server, "sketch", fake_sketch)
    monkeypatch.setattr(server, "sketch_profile", lambda _model, profile: None)
    monkeypatch.setattr(server, "get_com_member", _member)
    monkeypatch.setattr(server, "_model_summary", lambda _model: {})
    monkeypatch.setattr(sw_revolve, "_ensure_sketch_selected", lambda _model, ref: None)
    params = dict(plane_name="Front Plane", profile_points_mm=[[10, 0], [20, 0], [20, 8], [10, 8]],
                  axis="sketch_y", angle_deg=40)
    params.update(kwargs)
    return json.loads(server.solidworks_sketch_and_revolve(server.SolidWorksSketchAndRevolveInput(**params)))


def test_tool_reports_own_box_body_box_and_direction(monkeypatch):
    model = FakeModel(FakeFeature(MERGED + OWN), None)
    result = _run(monkeypatch, model, FakeSketch(FRONT))

    assert model.SketchManager.centerlines == [pytest.approx((0, -0.005, 0, 0, 0.013, 0))]
    assert model.FeatureManager.revolves[0][4] is False  # ReverseDir 不用，方向只由中心线定
    assert result["axis_mm"] == [[0, -5], [0, 13]] and "reverse_direction" not in result
    assert result["feature_box_mm"] == pytest.approx(EXPECTED, abs=1e-6)
    assert result["feature_box_source"] == "faces_in_sweep" and result["direction_check"] == "matches_rule"
    assert result["body_box_mm"] == pytest.approx([-20, 0, -20, 20, 8, 20])


def test_tool_reverse_direction_draws_the_centerline_the_other_way(monkeypatch):
    model = FakeModel(FakeFeature([mirrored(b) for b in MERGED + OWN]), None)
    result = _run(monkeypatch, model, FakeSketch(FRONT), reverse_direction=True)

    assert model.SketchManager.centerlines == [pytest.approx((0, 0.013, 0, 0, -0.005, 0))]
    assert model.FeatureManager.revolves[0][4] is False
    assert result["axis_mm"] == [[0, 13], [0, -5]] and result["reverse_direction"] is True
    assert result["feature_box_mm"] == pytest.approx(OPPOSITE, abs=1e-6)
    assert result["direction_check"] == "matches_rule"


def test_tool_points_axis_order_and_reverse_are_equivalent(monkeypatch):
    profile = [[-20, 15], [-10, 15], [-10, 25], [-20, 25]]
    given = _run(monkeypatch, FakeModel(FakeFeature([]), None), FakeSketch(RIGHT), plane_name="Right Plane",
                 profile_points_mm=profile, axis="points", axis_points_mm=[[0, 10], [-5, 10]])
    reversed_ = _run(monkeypatch, FakeModel(FakeFeature([]), None), FakeSketch(RIGHT), plane_name="Right Plane",
                     profile_points_mm=profile, axis="points", axis_points_mm=[[-5, 10], [0, 10]],
                     reverse_direction=True)
    assert given["axis_mm"] == reversed_["axis_mm"] == [[0, 10], [-5, 10]]
    assert given["feature_box_mm"] == reversed_["feature_box_mm"]
    assert given["feature_box_mm"] == pytest.approx([-15 * SIN40, 10 + 5 * COS40, 10, 0, 25, 20], abs=1e-6)
    assert given["feature_box_source"] == "sweep" and given["body_box_mm"] is None


def test_tool_without_sketch_transform_keeps_the_face_box(monkeypatch):
    model = FakeModel(FakeFeature(MERGED + OWN), None)
    result = _run(monkeypatch, model, None, angle_deg=360)

    assert result["feature_box_mm"] == pytest.approx([-20, 0, -20, 20, 8, 20])
    assert result["feature_box_source"] == "faces" and "direction_check" not in result
