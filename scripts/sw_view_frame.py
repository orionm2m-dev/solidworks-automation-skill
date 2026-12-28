"""Framing of the pictures written by IModelDoc2.SaveBMP.

SOLIDWORKS fits a view into the visible part of its window, beside the feature tree, while SaveBMP writes a frame around the centre of
the whole window. A box zoomed with ViewZoomTo2 therefore came out up to 10 % beside the middle of the frame and could be cut off.
Measured on SOLIDWORKS 2026, parallel projection and perspective: the centre of the frame is the point -Translation3 / Scale2 of the
view, and at Scale2 = 1 the frame shows a sheet of 279.4 x 215.9 mm, enlarged on the longer side to the proportions of the picture.
In perspective the camera touches the sphere around the model from outside, so nothing in the model is drawn larger than that."""
import math
from itertools import product

SHEET_M = (0.2794, 0.2159)
MARGIN = 0.02


def shown_at_scale_one(width, height):
    """Metres of the model a picture or window of this many pixels shows at Scale2 = 1."""
    pixels_per_metre = min(width / SHEET_M[0], height / SHEET_M[1])
    return width / pixels_per_metre, height / pixels_per_metre


def box_scale(region, width, height):
    """Scale2 at which the region (x and y extents in view coordinates, metres) fills the picture but for a small margin."""
    shown = shown_at_scale_one(width, height)
    return (1 - MARGIN) * min(shown[i] / (region[i + 3] - region[i]) for i in (0, 1))


def fitted_scale(scale, centre, region, window, width, height):
    """Scale2 for the whole model: the one of zoom-to-fit, reduced only where the picture is narrower than the window.

    region: the model in view coordinates or None when its size is unknown; zoom-to-fit keeps the model inside the window in any case."""
    shown, limit = shown_at_scale_one(width, height), shown_at_scale_one(*window)
    factor = 1.0
    for i in (0, 1):
        needed = limit[i]
        if region is not None:
            needed = min(needed, 2 * max(abs(region[i] - centre[i]), abs(region[i + 3] - centre[i])) * scale / (1 - MARGIN))
        if needed > shown[i]:
            factor = min(factor, shown[i] / needed)
    return scale * factor


def view_region(utility, box_m, orientation):
    """Extents of a model box in the coordinates of the view with this orientation (Orientation3)."""
    from scripts.sw_cam_feature_sketch import _point

    points = [_point(utility, list(corner), orientation) for corner in product(*[(box_m[i], box_m[i + 3]) for i in range(3)])]
    return [min(p[i] for p in points) for i in range(3)] + [max(p[i] for p in points) for i in range(3)]


def _translation(view):
    from scripts.sw_cam_feature_sketch import _numbers

    return _numbers(view.Translation3.ArrayData, 3, "view translation")


def _apply(view, utility, scale, centre):
    from scripts.sw_cam_feature_sketch import _call_method as call, _double_array

    wanted = [-scale * centre[0], -scale * centre[1], 0.0]
    view.Scale2 = scale
    view.Translation3 = call(utility, "CreateVector", _double_array(wanted))
    got = _translation(view)
    if abs(float(view.Scale2) - scale) > 1e-4 * scale or any(abs(got[i] - wanted[i]) > 1e-4 for i in (0, 1)):
        raise RuntimeError("SOLIDWORKS did not take the scale and place of the view: the picture would be framed wrongly")
    return {"scale": scale, "centre_view_mm": [round(q * 1000, 4) + 0.0 for q in centre]}


def math_utility(sw):
    """IMathUtility of the application, or None: a preview can also be saved without exact framing."""
    from scripts.sw_cam_feature_sketch import _call_method

    try:
        return _call_method(sw, "GetMathUtility")
    except Exception:  # noqa: BLE001 - the caller falls back to the framing of SOLIDWORKS
        return None


def _model_box(model, call):
    """Approximate box of the model in metres; None when SOLIDWORKS gives none."""
    try:
        raw = call(model, "GetPartBox", True) if call(model, "GetType") == 1 else call(model, "GetBox", 0)
        box = [float(q) for q in raw]
    except Exception:  # noqa: BLE001 - only narrows the frame; without it the size of the window is used
        return None
    if len(box) != 6 or not all(math.isfinite(q) for q in box) or any(box[i] > box[i + 3] for i in range(3)):
        return None
    return box if max(box[i + 3] - box[i] for i in range(3)) > 1e-9 else None  # zeros: a document without solid geometry


def frame_box(model, utility, box_mm, width, height):
    """Put a model box into the middle of the picture that SaveBMP will write; the orientation must be set before."""
    from scripts.sw_cam_feature_sketch import _call_method as call

    view = model.ActiveView
    region = view_region(utility, [q / 1000.0 for q in box_mm], view.Orientation3)
    if any(region[i] >= region[i + 3] for i in (0, 1)):
        raise ValueError("Degenerate projected zoom region")
    call(model, "ViewZoomTo2", *region)  # close to the final view; scale and place are then set exactly
    frame = _apply(view, utility, box_scale(region, width, height), [(region[i] + region[i + 3]) / 2 for i in (0, 1)])
    return {**frame, "view_box_native_m": region}


def frame_model(model, utility, width, height):
    """Put the whole model into the middle of the picture that SaveBMP will write; the orientation must be set before."""
    from scripts.sw_cam_feature_sketch import _call_method as call

    view = model.ActiveView
    call(model, "ViewZoomTo2", -0.01, -0.01, -0.01, 0.01, 0.01, 0.01)
    beside = _translation(view)  # the origin is in the middle of the visible part of the window now
    call(model, "ViewZoomtofit2")
    scale, place = float(view.Scale2), _translation(view)
    if not math.isfinite(scale) or scale <= 0:
        raise RuntimeError("SOLIDWORKS gave no scale of the view")
    centre = [(beside[i] - place[i]) / scale for i in (0, 1)]
    box = _model_box(model, call)
    region = view_region(utility, box, view.Orientation3) if box is not None else None
    left, top, right, bottom = [float(q) for q in call(view, "GetVisibleBox")]
    return _apply(view, utility, fitted_scale(scale, centre, region, (right - left, bottom - top), width, height), centre)
