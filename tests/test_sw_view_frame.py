"""Framing of saved pictures: the measured rule and a stand-in for the SOLIDWORKS window that follows it."""
import math
from types import SimpleNamespace as N

import pytest

pytest.importorskip("pythoncom", reason="COM arrays are built with pywin32")

from scripts import sw_view_frame as frame  # noqa: E402

VISIBLE = (261, 124, 1931, 1054)  # beside the feature tree of a 1849 x 1009 window
BESIDE = 0.02786  # sheet metres from the middle of the window to the middle of its visible part
SIZES = [(900, 700), (1600, 700), (700, 900), (1200, 1200), (3200, 2000), (1600, 1000)]


class View:
    def __init__(self, turn=0.0):
        self.Orientation3, self.Scale2, self.Translation3 = turn, 1.0, N(ArrayData=(0.0, 0.0, 0.0))

    def GetVisibleBox(self):
        return VISIBLE


class Model:
    """A part whose view obeys the rule measured on SOLIDWORKS 2026."""

    def __init__(self, box_mm, turn=0.0, box=None):
        self.ActiveView, self.box_mm = View(turn), box_mm
        if box != "unknown":
            self.GetPartBox = lambda exact: [q / 1000 for q in box_mm]

    def GetType(self):
        return 1

    def region(self):
        return frame.view_region(UTILITY, [q / 1000 for q in self.box_mm], self.ActiveView.Orientation3)

    def ViewZoomTo2(self, *region):
        shown = frame.shown_at_scale_one(VISIBLE[2] - VISIBLE[0], VISIBLE[3] - VISIBLE[1])
        scale = min(shown[i] / (region[i + 3] - region[i]) for i in (0, 1))
        middle = [(region[i] + region[i + 3]) / 2 for i in (0, 1)]
        self.ActiveView.Scale2 = scale
        self.ActiveView.Translation3 = N(ArrayData=(BESIDE - scale * middle[0], -scale * middle[1], 0.0))

    def ViewZoomtofit2(self):
        self.ViewZoomTo2(*self.region())
        old, view = self.ActiveView.Scale2, self.ActiveView
        view.Scale2 = 0.9 * old  # zoom-to-fit leaves some room
        x, y, z = view.Translation3.ArrayData
        view.Translation3 = N(ArrayData=(BESIDE + 0.9 * (x - BESIDE), 0.9 * y, z))

    def on_picture(self, width, height, region):
        """Edges of the region in the saved picture, as shares of its width and height from the middle."""
        shown, view = frame.shown_at_scale_one(width, height), self.ActiveView
        return [(view.Scale2 * region[i + 3 * k] + view.Translation3.ArrayData[i]) / shown[i] for i in (0, 1) for k in (0, 1)]


def _turned(point, turn):
    """The model turned about the vertical axis, as an orientation of the view would do."""
    x, y, z = point.value
    c, s = math.cos(turn), math.sin(turn)
    return N(MultiplyTransform=lambda _transform: N(ArrayData=(c * x - s * z, y, s * x + c * z)))


UTILITY = N(CreateVector=lambda q: N(ArrayData=tuple(q.value)))


@pytest.fixture(autouse=True)
def turned_views(monkeypatch):
    monkeypatch.setattr(UTILITY, "CreatePoint", lambda q: N(MultiplyTransform=lambda turn: _turned(q, turn).MultiplyTransform(turn)), raising=False)


@pytest.mark.parametrize("width,height,scale,measured", [
    (900, 700, 1.0, 3.246), (900, 700, 2.0, 6.385), (1600, 700, 2.0, 6.464), (700, 900, 2.0, 5.012), (900, 700, 4.90682, 15.744), (1600, 700, 4.90682, 15.865)])
def test_scale_of_a_saved_picture_is_the_measured_one(width, height, scale, measured):
    pixels_per_mm = scale * width / frame.shown_at_scale_one(width, height)[0] / 1000
    assert pixels_per_mm == pytest.approx(measured, rel=0.012)  # read off the pixels of a small mark


@pytest.mark.parametrize("width,height", SIZES)
@pytest.mark.parametrize("turn", [0.0, 0.6, -1.2])
def test_a_box_fills_the_middle_of_the_picture(width, height, turn):
    model = Model([-100, -100, -5, 100, 100, 0], turn)
    result = frame.frame_box(model, UTILITY, [10, 20, -1, 70, 64, 1], width, height)
    left, right, low, high = model.on_picture(width, height, result["view_box_native_m"])
    assert left == pytest.approx(-right, abs=1e-9) and low == pytest.approx(-high, abs=1e-9)
    assert max(right, high) == pytest.approx(0.49, abs=1e-9)  # the tighter side leaves 1 % on each edge
    assert result["scale"] == model.ActiveView.Scale2


def test_solidworks_own_zoom_cuts_the_same_box():
    model = Model([-100, -100, -5, 100, 100, 0])
    region = frame.view_region(UTILITY, [0.01, 0.02, -0.001, 0.07, 0.064, 0.001], 0.0)
    model.ViewZoomTo2(*region)
    left, right, *_ = model.on_picture(900, 700, region)
    assert right > 0.55 and left > -0.45  # cut off on the right, room on the left


@pytest.mark.parametrize("width,height", SIZES)
@pytest.mark.parametrize("box", [[-100, -30, -5, 100, 30, 0], [-300, -10, -5, 300, 10, 0], [20, -200, 0, 50, 200, 30], [0, 0, 0, 40, 40, 40]])
@pytest.mark.parametrize("known", ["known", "unknown"])
def test_the_whole_model_stays_inside_the_picture_and_in_its_middle(width, height, box, known):
    model = Model(box, 0.4, known)
    model.ViewZoomtofit2()
    fitted = model.ActiveView.Scale2
    result = frame.frame_model(model, UTILITY, width, height)
    left, right, low, high = model.on_picture(width, height, model.region())
    assert left == pytest.approx(-right, abs=1e-6) and low == pytest.approx(-high, abs=1e-6)
    assert max(right, high) <= 0.5 and result["scale"] <= fitted * (1 + 1e-12)
    if known == "known" and max(right, high) < 0.4899:
        assert result["scale"] == pytest.approx(fitted)  # made smaller only where it would not fit


def test_a_box_of_zeros_is_no_size(monkeypatch):
    """SOLIDWORKS answers zeros for a part with sketches only; the picture must still hold what the window showed."""
    model = Model([-300, -10, 0, 300, 10, 0])
    monkeypatch.setattr(model, "GetPartBox", lambda exact: [0.0] * 6)
    frame.frame_model(model, UTILITY, 900, 900)
    left, right, *_ = model.on_picture(900, 900, model.region())
    assert left == pytest.approx(-right, abs=1e-6) and right <= 0.5


def test_math_utility_is_marked_as_a_method_and_optional():
    utility = object()

    class Dynamic:
        """A late-bound object: reading an unmarked method without arguments already runs it."""
        marked = False

        def _FlagAsMethod(self, name):
            self.marked = name == "GetMathUtility"

        @property
        def GetMathUtility(self):
            return (lambda: utility) if self.marked else utility

    assert frame.math_utility(Dynamic()) is utility
    assert frame.math_utility(object()) is None


def test_a_view_that_does_not_take_the_frame_is_an_error():
    class Stubborn(View):
        def __setattr__(self, name, value):
            super().__setattr__(name, 1.0 if name == "Scale2" else value)

    model = Model([0, 0, 0, 10, 10, 10])
    model.ActiveView = Stubborn()
    with pytest.raises(RuntimeError, match="did not take the scale"):
        frame.frame_box(model, UTILITY, [0, 0, 0, 1, 1, 1], 900, 700)
    with pytest.raises(ValueError, match="Degenerate"):
        frame.frame_box(Model([0, 0, 0, 10, 10, 10]), UTILITY, [0, 0, 0, 0, 1, 1], 900, 700)
