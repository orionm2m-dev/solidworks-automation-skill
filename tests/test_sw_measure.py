"""测量工具回归测试。

重点锁定真机实测发现的单位缺陷：``GetPartBox(True)`` 返回**米**，
``IFeatureManager`` 各接口也一律用米；只有把单位搞对，包围盒读数才有意义。
"""
from pathlib import Path
import sys
import types

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))

sys.modules.setdefault(
    "sw_preflight",
    types.SimpleNamespace(
        import_com_dependencies=lambda: (
            types.SimpleNamespace(VT_DISPATCH=9, VT_BYREF=16384, VT_I4=3),
            types.SimpleNamespace(),
            lambda *args: None,
        )
    ),
)


def fake_get_com_member(obj, attr_name, *args):
    """测试用 COM 成员读取器，兼容属性/方法两种形态。"""
    member = getattr(obj, attr_name)
    if args:
        return member(*args)
    if callable(member):
        try:
            return member()
        except TypeError:
            return member
    return member


sys.modules.setdefault(
    "sw_connect",
    types.SimpleNamespace(
        get_com_member=fake_get_com_member,
        create_empty_dispatch_variant=lambda: None,
        mm=lambda value: value / 1000.0,
        deg=lambda value: value * 3.141592653589793 / 180.0,
    ),
)

import sw_measure  # noqa: E402


class FakeMassProperty:
    """质量属性替身。SW2024 SP5 实测没有 Status 成员。"""

    def __init__(self, mass_kg=0.036, volume_m3=3.6e-05, area_m2=0.0139,
                 center_m=(0.05, 0.03, -0.003), has_status=False):
        self._mass = mass_kg
        self._volume = volume_m3
        self._area = area_m2
        self._center = center_m
        if has_status:
            self.Status = 1
        self.override_calls = []

    def Mass(self):
        return self._mass

    def Volume(self):
        return self._volume

    def SurfaceArea(self):
        return self._area

    def CenterOfMass(self):
        return list(self._center)

    def GetMomentOfInertia(self, _frame):
        return [1e-05] * 9

    def SetOverrideMass(self, enabled):
        self.override_calls.append(enabled)


class FakeModel:
    """文档替身。"""

    def __init__(self, box_m=None, material=None, mass_property=None, box_raises=False,
                 density_kg_m3=1000.0):
        self._box_m = box_m
        self.MaterialIdName = material
        self._mass_property = mass_property or FakeMassProperty()
        self._box_raises = box_raises
        self._density = density_kg_m3
        self.preference_writes = []
        self.Extension = types.SimpleNamespace(CreateMassProperty=lambda: self._mass_property)

    def GetPartBox(self, use_system_units=True):
        if self._box_raises:
            raise RuntimeError("no geometry")
        return list(self._box_m or [])

    def GetUserPreferenceDoubleValue(self, preference):
        """读取双精度偏好项（swMaterialPropertyDensity=7）。"""
        assert preference == 7, f"只支持密度偏好项，收到 {preference}"
        return self._density

    def SetUserPreferenceDoubleValue(self, preference, value):
        """写入双精度偏好项。"""
        self.preference_writes.append((preference, float(value)))
        self._density = float(value)
        return True


# ------------------------------------------------------------ 包围盒单位

def test_bounding_box_meters_are_converted_to_mm():
    """@brief GetPartBox(True) 返回米，必须换算为毫米。

    真机实测：100x60x6 mm 的板返回 [0,0,-0.006, 0.1,0.06,0]。
    若漏掉换算，这里的断言会得到 0.1 / 0.06 / 0.006。
    """
    model = FakeModel(box_m=[0.0, 0.0, -0.006, 0.1, 0.06, 0.0])

    result = sw_measure.collect_bounding_box(model)

    assert result["size_mm"] == pytest.approx([100.0, 60.0, 6.0])
    assert result["min_corner_mm"] == pytest.approx([0.0, 0.0, -6.0])
    assert result["max_corner_mm"] == pytest.approx([100.0, 60.0, 0.0])
    assert result["errors"] == []


def test_bounding_box_diagonal_uses_mm():
    """@brief 对角线长度按毫米计算。"""
    model = FakeModel(box_m=[0.0, 0.0, 0.0, 0.003, 0.004, 0.0])

    result = sw_measure.collect_bounding_box(model)

    assert result["diagonal_mm"] == pytest.approx(5.0)


def test_bounding_box_missing_geometry_reports_error():
    """@brief 无几何时报告错误而不是返回零点。"""
    result = sw_measure.collect_bounding_box(FakeModel(box_raises=True))

    assert result["size_mm"] is None
    assert result["errors"]


def test_bounding_box_short_array_reports_error():
    """@brief 坐标不足 6 个时报告错误。"""
    result = sw_measure.collect_bounding_box(FakeModel(box_m=[0.0, 0.0, 0.0]))

    assert result["size_mm"] is None
    assert any("6 个坐标" in item for item in result["errors"])


# ------------------------------------------------------------ 精确包围盒（极值点）

A45 = 0.5 ** 0.5


class FakeCylinderBody:
    """Cylinder body in its own coordinates: GetExtremePoint answers analytically, like IBody2 does."""

    def __init__(self, start, end, radius, fail=False):
        self.start, self.end, self.radius, self.fail = list(start), list(end), radius, fail
        self.calls = 0

    def GetExtremePoint(self, x, y, z):
        self.calls += 1
        if self.fail:
            return (False, 0.0, 0.0, 0.0)
        d = [x, y, z]
        axis = [self.end[i] - self.start[i] for i in range(3)]
        length = sum(v * v for v in axis) ** 0.5
        u = [v / length for v in axis]
        cap = self.end if sum(d[i] * axis[i] for i in range(3)) >= 0 else self.start
        along = sum(d[i] * u[i] for i in range(3))
        perp = [d[i] - along * u[i] for i in range(3)]
        norm = sum(v * v for v in perp) ** 0.5
        offset = [self.radius * v / norm for v in perp] if norm > 1e-12 else [0.0, 0.0, 0.0]
        return (True, *[cap[i] + offset[i] for i in range(3)])


class FakeBodyPart(FakeModel):
    """Part with solid and sheet bodies, plus graphics bodies that SOLIDWORKS 2026 returns only for swAllBodies
    without the visibility filter; GetPartBox stays approximate (too large) on purpose."""

    def __init__(self, bodies, box_m=None, sheets=(), graphics=0, **kwargs):
        super().__init__(box_m=box_m or [-1.0, -1.0, -1.0, 1.0, 1.0, 1.0], **kwargs)
        self._bodies, self._sheets, self._graphics = bodies, list(sheets), graphics
        self.body_calls = []

    def GetType(self):
        return 1

    def GetBodies2(self, body_type, visible_only):
        self.body_calls.append((body_type, visible_only))
        solids = list(self._bodies or [])
        found = {0: solids, 1: self._sheets,
                 -1: solids + self._sheets + ([] if visible_only else [object()] * self._graphics)}[body_type]
        return tuple(found) or None


class FakeBoxComponent:
    def __init__(self, name, bodies=(), rows=((1, 0, 0), (0, 1, 0), (0, 0, 1)), translation=(0, 0, 0),
                 suppression=2, envelope=False, children=(), box_m=(0, 0, 0, 0, 0, 0), sheets=(), document=None):
        self.Name2 = name
        self._bodies, self._suppression, self._envelope = list(bodies), suppression, envelope
        self._sheets, self._document = list(sheets), document
        self._children, self._box = list(children), None if box_m is None else list(box_m)
        data = [float(v) for row in rows for v in row] + [float(v) for v in translation] + [1.0, 0.0, 0.0, 0.0]
        self.Transform2 = types.SimpleNamespace(ArrayData=data)

    def GetSuppression2(self):
        return self._suppression

    def IsEnvelope(self):
        return self._envelope

    def GetChildren(self):
        return tuple(self._children)

    def GetBodies2(self, body_type):
        assert self._suppression not in (0, 1, 4), "bodies of a suppressed or lightweight component were read"
        return tuple({0: self._bodies, 1: self._sheets}[body_type]) or None

    def GetModelDoc2(self):
        return self._document

    def GetBox(self, include_ref_planes, include_sketches):
        return None if self._box is None else list(self._box)


class FakeBoxAssembly:
    def __init__(self, components, box_m=(-9, -9, -9, 9, 9, 9)):
        self._components, self._box = components, list(box_m)

    def GetType(self):
        return 2

    def GetComponents(self, top_level_only):
        assert top_level_only is False
        return tuple(self._components)

    def GetBox(self, options):
        return list(self._box)


def test_part_box_is_exact_on_a_tilted_cylinder():
    """GetPartBox overstates tilted round geometry; the extreme points of the body give the true box."""
    body = FakeCylinderBody([0, 0, 0], [0.05 * A45, 0, 0.05 * A45], 0.025)
    model = FakeBodyPart([body])

    result = sw_measure.collect_bounding_box(model)

    r = 25 * A45
    assert result["min_corner_mm"] == pytest.approx([-r, -25, -r], abs=1e-6)
    assert result["max_corner_mm"] == pytest.approx([50 * A45 + r, 25, 50 * A45 + r], abs=1e-6)
    assert (result["method"], result["exact"], result["bodies_measured"]) == ("extreme_points", True, 1)
    assert model.body_calls == [(0, True), (1, True), (-1, False), (0, False), (1, False)]
    assert body.calls == 6
    assert result["errors"] == []


def test_assembly_box_maps_component_bodies_to_assembly_coordinates():
    """Bodies of a component come in part coordinates (checked on a live assembly): rotated 45 deg about Y, moved to
    (100, 50, 20) mm, a 25 mm cylinder 50 mm long gives this box, measured live as well."""
    body = FakeCylinderBody([0, 0, 0], [0, 0, -0.05], 0.025)
    component = FakeBoxComponent("bb_cyl-1", [body], rows=((A45, 0, -A45), (0, 1, 0), (A45, 0, A45)),
                              translation=(0.1, 0.05, 0.02))

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([component]))

    assert result["min_corner_mm"] == pytest.approx([46.967, 25.0, -33.033], abs=1e-3)
    assert result["max_corner_mm"] == pytest.approx([117.6777, 75.0, 37.6777], abs=1e-3)
    assert (result["method"], result["exact"], result["components_measured"]) == ("extreme_points", True, 1)


def test_assembly_box_skips_suppressed_envelopes_subassemblies_and_empty_parts():
    """A component without geometry must not pull its origin into the box."""
    real = FakeBoxComponent("plate-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.004], 0.01)])
    components = [
        real,
        FakeBoxComponent("suppressed-1", suppression=0, box_m=(-5, -5, -5, 5, 5, 5)),
        FakeBoxComponent("envelope-1", [FakeCylinderBody([0, 0, 0], [0, 0, 1], 1)], envelope=True),
        FakeBoxComponent("sub-1", children=[real], box_m=(-7, -7, -7, 7, 7, 7)),
        FakeBoxComponent("empty-1", box_m=None),  # SOLIDWORKS 2026: no bodies and no GetBox for an empty part
    ]

    result = sw_measure.collect_bounding_box(FakeBoxAssembly(components))

    assert result["min_corner_mm"] == pytest.approx([-10.0, -10.0, 0.0])
    assert result["max_corner_mm"] == pytest.approx([10.0, 10.0, 4.0])
    assert result["exact"] is True and result["components_measured"] == 1


def test_assembly_lightweight_component_falls_back_to_its_approximate_box():
    exact = FakeBoxComponent("a-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.01)])
    light = FakeBoxComponent("b-1", suppression=1, box_m=(0.0, 0.0, 0.0, 0.05, 0.02, 0.01))

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([exact, light]))

    assert result["max_corner_mm"] == pytest.approx([50.0, 20.0, 10.0])
    assert (result["method"], result["exact"], result["approximate_components_count"]) == ("mixed", False, 1)
    assert result["approximate_components"][0].startswith("b-1: lightweight")


def test_assembly_out_of_time_uses_component_boxes():
    component = FakeBoxComponent("a-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.01)],
                              box_m=(-0.011, -0.011, -0.001, 0.011, 0.011, 0.011))
    result = {"errors": []}

    box = sw_measure._exact_assembly_box_m(FakeBoxAssembly([component]), result, time_budget_s=-1.0)

    assert box == pytest.approx([-0.011, -0.011, -0.001, 0.011, 0.011, 0.011])
    assert result["components_measured"] == 0 and result["approximate_components_count"] == 1


def test_part_box_falls_back_when_an_extreme_point_fails():
    model = FakeBodyPart([FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.01, fail=True)],
                         box_m=[0.0, 0.0, 0.0, 0.1, 0.06, 0.006])

    result = sw_measure.collect_bounding_box(model)

    assert result["size_mm"] == pytest.approx([100.0, 60.0, 6.0])
    assert (result["method"], result["exact"]) == ("approximate", False)
    assert "GetExtremePoint" in result["exact_error"]
    assert "bodies_measured" not in result


def test_part_without_solid_bodies_uses_part_box():
    result = sw_measure.collect_bounding_box(FakeBodyPart(None, box_m=[0.0, 0.0, 0.0, 0.01, 0.02, 0.03]))

    assert result["size_mm"] == pytest.approx([10.0, 20.0, 30.0])
    assert (result["method"], result["exact"]) == ("approximate", False)
    assert "exact_error" not in result


class FakeBrokenComponent(FakeBoxComponent):
    def GetBodies2(self, body_type):
        raise RuntimeError("RPC_E_CALL_REJECTED")

    def GetBox(self, include_ref_planes, include_sketches):
        raise RuntimeError("no box")


class FakeNoSuppressionComponent(FakeBoxComponent):
    """Neither GetSuppression2 nor GetSuppression answers: the envelope and subassembly checks still apply."""

    def GetSuppression2(self):
        raise RuntimeError("member not found")

    def GetSuppression(self):
        raise RuntimeError("member not found")


def test_assembly_component_without_any_box_makes_the_box_inexact():
    """A component that gives neither exact extents nor GetBox is missing from the box: never exact=true."""
    good = FakeBoxComponent("plate-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.004], 0.01)])

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([good, FakeBrokenComponent("bracket-1")]))

    assert result["max_corner_mm"] == pytest.approx([10.0, 10.0, 4.0])
    assert (result["method"], result["exact"], result["omitted_components_count"]) == ("mixed", False, 1)
    assert result["omitted_components"][0].startswith("bracket-1: RPC_E_CALL_REJECTED")
    assert result["errors"] == ["1 component(s) gave no box and are left out of it (see omitted_components)"]


def test_assembly_filters_work_when_suppression_state_is_unknown():
    real = FakeBoxComponent("plate-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.004], 0.01)])
    components = [
        real,
        FakeNoSuppressionComponent("envelope-1", [FakeCylinderBody([0, 0, 0], [0, 0, 1], 1)], envelope=True),
        FakeNoSuppressionComponent("sub-1", children=[real], box_m=(-7, -7, -7, 7, 7, 7)),
    ]

    result = sw_measure.collect_bounding_box(FakeBoxAssembly(components))

    assert result["max_corner_mm"] == pytest.approx([10.0, 10.0, 4.0])
    assert result["exact"] is True and result["components_measured"] == 1


def test_part_with_many_bodies_stops_at_the_time_limit(monkeypatch):
    """A part with thousands of bodies must not hold SOLIDWORKS for minutes: past the limit it falls back."""
    clock = [0.0]
    monkeypatch.setattr(sw_measure.time, "monotonic", lambda: clock[0])

    class SlowBody(FakeCylinderBody):
        def GetExtremePoint(self, x, y, z):
            clock[0] += 10.0
            return super().GetExtremePoint(x, y, z)

    bodies = [SlowBody([0, 0, 0], [0, 0, 0.01], 0.01) for _ in range(3)]
    model = FakeBodyPart(bodies, box_m=[0.0, 0.0, 0.0, 0.02, 0.02, 0.01])

    result = sw_measure.collect_bounding_box(model)

    assert (result["method"], result["exact"]) == ("approximate", False)
    assert "time limit" in result["exact_error"]
    assert [body.calls for body in bodies] == [6, 6, 0]
    assert "bodies_measured" not in result


def test_multibody_component_stops_at_the_time_limit(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(sw_measure.time, "monotonic", lambda: clock[0])

    class SlowBody(FakeCylinderBody):
        def GetExtremePoint(self, x, y, z):
            clock[0] += 10.0
            return super().GetExtremePoint(x, y, z)

    bodies = [SlowBody([0, 0, 0], [0, 0, 0.01], 0.01) for _ in range(3)]
    component = FakeBoxComponent("pcb-1", bodies, box_m=(-0.02, -0.02, 0.0, 0.02, 0.02, 0.01))

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([component]))

    assert (result["method"], result["exact"], result["approximate_components_count"]) == ("component_boxes", False, 1)
    assert result["approximate_components"][0].startswith("pcb-1: time limit")
    assert result["max_corner_mm"] == pytest.approx([20.0, 20.0, 10.0])


def test_assembly_component_with_unknown_state_and_no_bodies_uses_its_box():
    """Probably lightweight (no bodies loaded): it must not vanish from an "exact" box."""
    good = FakeBoxComponent("plate-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.004], 0.01)])
    unknown = FakeNoSuppressionComponent("bracket-1", box_m=(0.0, 0.0, 0.0, 0.05, 0.01, 0.01))

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([good, unknown]))

    assert result["max_corner_mm"] == pytest.approx([50.0, 10.0, 10.0])
    assert (result["method"], result["exact"]) == ("mixed", False)
    assert result["approximate_components"] == ["bracket-1: suppression state unknown and no bodies"]


def test_surface_bodies_are_measured_exactly_beside_solids():
    """A STEP that knitted only partly: one small solid and a large surface; the surface counts (sheet bodies answer
    GetExtremePoint, checked live)."""
    solid = FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.005)
    sheet = FakeCylinderBody([0, 0, 0], [0, 0, 0.5], 0.2)
    component = FakeBoxComponent("import-1", [solid], sheets=[sheet], box_m=(-1, -1, -1, 1, 1, 1))

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([component]))

    assert result["max_corner_mm"] == pytest.approx([200.0, 200.0, 500.0])
    assert (result["exact"], result["bodies_measured"]) == (True, 2)


def test_part_surface_bodies_count_too():
    model = FakeBodyPart([FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.005)],
                         sheets=[FakeCylinderBody([0, 0, 0], [0, 0, 0.5], 0.2)])

    result = sw_measure.collect_bounding_box(model)

    assert result["size_mm"] == pytest.approx([400.0, 400.0, 500.0])
    assert (result["method"], result["exact"], result["bodies_measured"]) == ("extreme_points", True, 2)


def test_part_with_graphics_body_falls_back_to_part_box():
    """An STL graphics body next to a solid cannot be measured exactly: the whole part is approximate."""
    model = FakeBodyPart([FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.005)], graphics=1,
                         box_m=[0.0, 0.0, 0.0, 0.25, 0.05, 0.05])

    result = sw_measure.collect_bounding_box(model)

    assert result["size_mm"] == pytest.approx([250.0, 50.0, 50.0])
    assert (result["method"], result["exact"]) == ("approximate", False)
    assert "graphics or mesh" in result["exact_error"]


def test_component_with_graphics_body_beside_a_solid_uses_its_box():
    document = FakeBodyPart([FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.005)], graphics=1)
    component = FakeBoxComponent("ref-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.005)], document=document,
                                 box_m=(0.0, 0.0, 0.0, 0.25, 0.05, 0.05))

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([component]))

    assert result["max_corner_mm"] == pytest.approx([250.0, 50.0, 50.0])
    assert result["approximate_components"] == ["ref-1: graphics or mesh bodies besides solid or surface bodies"]


def test_assembly_component_with_graphics_body_only_uses_its_box():
    """A part imported from STL reports no bodies of any type (checked live), but has a component box."""
    good = FakeBoxComponent("plate-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.004], 0.01)])
    mesh = FakeBoxComponent("stl_part-1", box_m=(0.2, 0.0, 0.0, 0.25, 0.05, 0.05))

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([good, mesh]))

    assert result["max_corner_mm"] == pytest.approx([250.0, 50.0, 50.0])
    assert (result["method"], result["exact"]) == ("mixed", False)
    assert result["approximate_components"] == ["stl_part-1: no solid or surface bodies (graphics or mesh)"]


def test_part_with_only_a_graphics_body_says_why():
    result = sw_measure.collect_bounding_box(FakeBodyPart(None, graphics=1, box_m=[0.0, 0.0, 0.0, 0.05, 0.05, 0.05]))

    assert (result["method"], result["exact"]) == ("approximate", False)
    assert "only graphics or mesh bodies" in result["exact_error"]


def test_documents_without_a_path_are_checked_for_each_component():
    """Never-saved documents have no path to cache by; each component's own document is checked."""
    clean = FakeBoxComponent("a-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.005)],
                             document=FakeBodyPart([object()]))
    mixed = FakeBoxComponent("b-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.005)],
                             document=FakeBodyPart([object()], graphics=1), box_m=(0.0, 0.0, 0.0, 0.9, 0.01, 0.01))

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([clean, mixed]))

    assert result["max_corner_mm"] == pytest.approx([900.0, 10.0, 10.0])
    assert result["approximate_components"] == ["b-1: graphics or mesh bodies besides solid or surface bodies"]
    assert result["components_measured"] == 1


def test_document_is_not_read_after_the_time_limit():
    document = FakeBodyPart([object()])
    component = FakeBoxComponent("a-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.01], 0.005)], document=document,
                                 box_m=(0.0, 0.0, 0.0, 0.01, 0.01, 0.01))
    result = {"errors": []}

    sw_measure._exact_assembly_box_m(FakeBoxAssembly([component]), result, time_budget_s=-1.0)

    assert document.body_calls == []
    assert result["approximate_components"] == ["a-1: time limit for exact measurement reached"]


@pytest.mark.parametrize("bad_box", ["raise", [0.2, 0.0, 0.0, float("nan"), 0.05, 0.05], [0.2, 0.0, 0.0, 0.25]])
def test_graphics_component_with_a_bad_box_is_reported_as_omitted(bad_box):
    """Only None (empty part) means "no geometry"; an error or a broken box must not vanish silently."""
    calls = []

    class BadBox(FakeBoxComponent):
        def GetBox(self, include_ref_planes, include_sketches):
            calls.append(1)
            if bad_box == "raise":
                raise RuntimeError("RPC_E_CALL_REJECTED")
            return list(bad_box)

    good = FakeBoxComponent("plate-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.004], 0.01)])

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([good, BadBox("stl_part-1")]))

    assert result["exact"] is False
    assert result["omitted_components"][0].startswith("stl_part-1: ")
    assert len(calls) == 1


def test_suppression_state_falls_back_to_get_suppression():
    class OldApi(FakeBoxComponent):
        def GetSuppression2(self):
            raise RuntimeError("member not found")

        def GetSuppression(self):
            return 0

    real = FakeBoxComponent("plate-1", [FakeCylinderBody([0, 0, 0], [0, 0, 0.004], 0.01)])

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([real, OldApi("off-1", box_m=(-5, -5, -5, 5, 5, 5))]))

    assert result["max_corner_mm"] == pytest.approx([10.0, 10.0, 4.0])
    assert result["exact"] is True


def test_failed_assembly_box_keeps_the_reasons(monkeypatch):
    assembly = FakeBoxAssembly([FakeBrokenComponent("bracket-1")])
    monkeypatch.setattr(assembly, "GetBox", lambda options: None)

    result = sw_measure.collect_bounding_box(assembly)

    assert result["size_mm"] is None
    assert result["omitted_components_count"] == 1
    assert "exact_error" not in result


def test_empty_components_stay_out_after_the_time_limit(monkeypatch):
    """Past the limit, a component without bodies is still skipped, not replaced by its origin-sized box."""
    clock = [0.0]
    monkeypatch.setattr(sw_measure.time, "monotonic", lambda: clock[0])

    class SlowBody(FakeCylinderBody):
        def GetExtremePoint(self, x, y, z):
            clock[0] += 20.0
            return super().GetExtremePoint(x, y, z)

    first = FakeBoxComponent("plate-1", [SlowBody([0.5, 0, 0], [0.5, 0, 0.004], 0.01)])
    skeleton = FakeBoxComponent("skeleton-1", box_m=None)
    late = FakeBoxComponent("plate-2", [FakeCylinderBody([0.6, 0, 0], [0.6, 0, 0.004], 0.01)],
                            box_m=(0.59, -0.01, 0.0, 0.61, 0.01, 0.004))

    result = sw_measure.collect_bounding_box(FakeBoxAssembly([first, skeleton, late]))

    assert result["min_corner_mm"] == pytest.approx([490.0, -10.0, 0.0])
    assert result["approximate_components"] == ["plate-2: time limit for exact measurement reached"]
    assert "omitted_components" not in result  # the skeleton is skipped before any time check


def test_assembly_where_no_component_gives_a_box_uses_the_assembly_box():
    result = sw_measure.collect_bounding_box(
        FakeBoxAssembly([FakeBrokenComponent("bracket-1")], box_m=(0.0, 0.0, 0.0, 0.04, 0.03, 0.02)))

    assert result["size_mm"] == pytest.approx([40.0, 30.0, 20.0])
    assert (result["method"], result["exact"]) == ("approximate", False)
    assert "omitted_components" not in result and "omitted_components_count" not in result
    assert "no component could be measured" in result["exact_error"]
    assert result["errors"] == []


def test_late_bound_wrapper_is_made_once_per_body(monkeypatch):
    """pywin32 path: one DumbDispatch per body (its member lookup is cached on the wrapper), six calls."""
    made = []

    class Variant:
        def __init__(self, vartype, value):
            assert vartype == 16384 | 5, "out arguments must be VT_BYREF | VT_R8"
            self.value = value

    class Wrapper:
        def __init__(self, ole, name):
            made.append(name)

        def GetExtremePoint(self, x, y, z, ox, oy, oz):
            ox.value, oy.value, oz.value = x * 0.01, y * 0.02, z * 0.03
            return True

    pythoncom = types.SimpleNamespace(VT_BYREF=16384, VT_R8=5)
    client = types.ModuleType("win32com.client")
    client.VARIANT = Variant
    client.dynamic = types.SimpleNamespace(DumbDispatch=Wrapper)
    monkeypatch.setitem(sys.modules, "pythoncom", pythoncom)
    monkeypatch.setitem(sys.modules, "win32com", types.ModuleType("win32com"))
    monkeypatch.setitem(sys.modules, "win32com.client", client)
    body = types.SimpleNamespace(_oleobj_=object())

    box = sw_measure._exact_body_box_m(body)

    assert made == ["Body"]
    assert box == pytest.approx([-0.01, -0.02, -0.03, 0.01, 0.02, 0.03])


# ------------------------------------------------------------ 质量属性

def test_mass_properties_converted_to_engineering_units():
    """@brief 质量转克、体积转 mm³、表面积转 mm²、质心转 mm。"""
    model = FakeModel(mass_property=FakeMassProperty(), material="Alloy Steel")

    result = sw_measure.collect_mass_properties(model)

    assert result["mass_g"] == pytest.approx(36.0)
    assert result["volume_mm3"] == pytest.approx(36000.0)
    assert result["surface_area_mm2"] == pytest.approx(13900.0)
    assert result["center_of_mass_mm"] == pytest.approx([50.0, 30.0, -3.0])
    assert result["material"] == "Alloy Steel"
    assert result["material_assigned"] is True
    assert result["errors"] == []


def test_mass_properties_warns_when_material_missing():
    """@brief 未分配材料时给出提醒，但不当作执行错误。"""
    model = FakeModel(material=None)

    result = sw_measure.collect_mass_properties(model)

    assert result["material_assigned"] is False
    assert result["errors"] == []
    assert any("未分配材料" in item for item in result["warnings"])


def test_missing_status_member_is_not_an_error():
    """@brief SW2024 SP5 没有 IMassProperty.Status，缺失不应记为错误。

    旧实现用通用 read() 读取 Status，每次测量都会带一条无意义告警。
    """
    model = FakeModel(mass_property=FakeMassProperty(has_status=False))

    result = sw_measure.collect_mass_properties(model)

    assert not any("Status" in item for item in result["errors"])
    assert result["status"] is None


def test_status_reported_when_present():
    """@brief 有 Status 成员时正常读取。"""
    model = FakeModel(mass_property=FakeMassProperty(has_status=True))

    result = sw_measure.collect_mass_properties(model)

    assert result["status"] == "calculated"


def test_density_derived_from_mass_over_volume():
    """@brief 未传密度时，由质量/体积反算，用于核对材料是否选对。"""
    model = FakeModel(mass_property=FakeMassProperty(mass_kg=7.85, volume_m3=0.001))

    result = sw_measure.collect_mass_properties(model)

    assert result["density_kg_m3"] == pytest.approx(7850.0)
    assert result["implied_density_kg_m3"] == pytest.approx(7850.0)


def test_density_set_through_user_preference():
    """@brief 密度通过 swMaterialPropertyDensity(7) 偏好项设置。

    IMassProperty.Density 是只读属性、SetOverrideMass 不存在——真机实测都不可用。
    """
    model = FakeModel(mass_property=FakeMassProperty(mass_kg=0.2826, volume_m3=3.6e-05))

    result = sw_measure.collect_mass_properties(model, density_kg_m3=7850.0)

    assert result["density_overridden"] is True
    assert model.preference_writes == [(7, 7850.0)]
    assert result["density_kg_m3"] == pytest.approx(7850.0)
    assert result["previous_density_kg_m3"] == pytest.approx(1000.0)
    # 反算密度与请求值一致，不应报错
    assert result["errors"] == []


def test_density_mismatch_is_flagged():
    """@brief 密度设置未生效时（反算值不符）必须报错，不能静默给出错误质量。"""
    # 请求 7850，但模型仍按 1000 计算
    model = FakeModel(mass_property=FakeMassProperty(mass_kg=0.036, volume_m3=3.6e-05))

    result = sw_measure.collect_mass_properties(model, density_kg_m3=7850.0)

    assert any("密度设置可能未生效" in item for item in result["errors"])


def test_mass_property_creation_failure_is_reported():
    """@brief CreateMassProperty 失败时结构化报告，不抛裸异常。"""

    class BrokenModel:
        MaterialIdName = None

        class Extension:
            @staticmethod
            def CreateMassProperty():
                raise RuntimeError("no body")

    result = sw_measure.collect_mass_properties(BrokenModel())

    assert result["mass_g"] is None
    assert any("质量属性对象失败" in item for item in result["errors"])


# ------------------------------------------------------------ 干涉检查

class FakeInterference:
    """干涉检查对象替身。"""

    def __init__(self, count=0, fail_on=None):
        self.count = count
        self.fail_on = fail_on
        self.TreatSubAssembliesAsComponents = None
        self.TreatCoincidenceAsInterference = None
        self.done_called = False

    def Done(self):
        self.done_called = True
        if self.fail_on == "done":
            raise RuntimeError("assembly busy")

    def GetInterferenceCount(self):
        if self.fail_on == "count":
            raise RuntimeError("count unavailable")
        return self.count

    def GetInterferences(self):
        assert not self.done_called
        if self.fail_on == "calculate":
            raise RuntimeError("calculation failed")
        return [types.SimpleNamespace(Volume=1e-07, Components=[])
                for _ in range(self.count)]


class FakeAssembly:
    """装配体替身。"""

    def __init__(self, count=0, fail_on=None):
        self.InterferenceDetectionManager = FakeInterference(count, fail_on)

    def ClearSelection2(self, all_selections):
        assert all_selections


def test_interference_clean_assembly():
    """@brief 零干涉时通过，但仍要求人工复核。"""
    result = sw_measure.inspect_interference(FakeAssembly(count=0))

    assert result["status"] == "pass"
    assert result["interference_count"] == 0
    assert result["severity"] == "none"
    assert result["manual_review_required"] is True


def test_interference_reports_volumes_in_mm3():
    """@brief 干涉体积换算为 mm³ 并据此分级。"""
    result = sw_measure.inspect_interference(FakeAssembly(count=2))

    assert result["status"] == "warn"
    assert result["interference_count"] == 2
    assert result["items"][0]["volume_mm3"] == pytest.approx(100.0)
    assert result["severity"] == "major"


def test_interference_options_are_forwarded():
    """@brief 选项必须真正传给 SolidWorks。"""
    assembly = FakeAssembly(count=0)

    sw_measure.inspect_interference(
        assembly,
        treat_subassemblies_as_components=True,
        treat_coincidence_as_interference=True,
    )

    assert assembly.InterferenceDetectionManager.TreatSubAssembliesAsComponents is True
    assert assembly.InterferenceDetectionManager.TreatCoincidenceAsInterference is True
    assert assembly.InterferenceDetectionManager.IgnoreHiddenBodies is False
    assert assembly.InterferenceDetectionManager.done_called


@pytest.mark.parametrize("failure", ["count", "calculate", "done"])
def test_interference_api_failures_never_report_zero(failure):
    """计算、数量或结束失败均不得伪造零干涉通过。"""
    assembly = FakeAssembly(count=2, fail_on=failure)
    result = sw_measure.inspect_interference(assembly)
    assert result["status"] == "blocked"
    assert result["interference_count"] is None
    assert assembly.InterferenceDetectionManager.done_called


def test_interference_array_count_mismatch_is_blocked():
    """空数组与非零计数不一致时拒绝放行。"""
    assembly = FakeAssembly(count=2)
    assembly.InterferenceDetectionManager.GetInterferences = lambda: []
    assert sw_measure.inspect_interference(assembly)["status"] == "blocked"


def test_interference_failure_is_structured():
    """@brief 干涉检查自身报错时返回 blocked 而非崩溃。"""
    result = sw_measure.inspect_interference(FakeAssembly(fail_on="done"))

    assert result["status"] == "blocked"
    assert result["manual_review_required"] is True
    assert result["errors"]


# ------------------------------------------------------------ 配合校核

def test_clearance_fit_detected():
    """@brief 孔大于轴判为间隙配合。"""
    result = sw_measure.check_tolerance_fit(shaft_mm=9.98, hole_mm=10.02, fit="clearance")

    assert result["fit_satisfied"] is True
    assert result["clearance_mm"] == pytest.approx(0.04)


def test_interference_fit_detected():
    """@brief 孔小于轴判为过盈配合。"""
    result = sw_measure.check_tolerance_fit(shaft_mm=10.05, hole_mm=10.0, fit="interference")

    assert result["fit_satisfied"] is True
    assert result["clearance_mm"] == pytest.approx(-0.05)


def test_fit_check_warns_about_nominal_sizes():
    """@brief 结果必须附带"名义尺寸不含公差"的边界说明。"""
    result = sw_measure.check_tolerance_fit(shaft_mm=9.98, hole_mm=10.02)

    assert "GB/T 1800" in result["caveat"] or "ISO 286" in result["caveat"]


def test_fit_requested_but_not_satisfied():
    """@brief 要求间隙配合但实际过盈时明确判定失败。"""
    result = sw_measure.check_tolerance_fit(shaft_mm=10.05, hole_mm=10.0, fit="clearance")

    assert result["fit_satisfied"] is False


def test_a_zero_box_is_reported_as_nothing_to_measure():
    """All components without their files: SOLIDWORKS answers zeros, which must not look like a measured size."""
    empty_assembly = FakeBoxAssembly([FakeBoxComponent("lost-1", box_m=None, suppression=0)], box_m=(0, 0, 0, 0, 0, 0))
    for model in (empty_assembly, FakeBodyPart(None, box_m=[0.0] * 6)):
        result = sw_measure.collect_bounding_box(model)
        assert result["size_mm"] is None and result["min_corner_mm"] is None
        assert (result["exact"], len(result["errors"])) == (False, 1) and "nothing to measure" in result["errors"][0]
        assert ("missing" in result["errors"][0]) == (model is empty_assembly)


def test_a_flat_box_is_still_a_measurement():
    result = sw_measure.collect_bounding_box(FakeBodyPart(None, box_m=[0.0, 0.0, 0.0, 0.01, 0.02, 0.0]))
    assert result["size_mm"] == pytest.approx([10.0, 20.0, 0.0]) and result["errors"] == []
