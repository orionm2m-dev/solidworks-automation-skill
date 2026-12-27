"""@brief 按轮廓点旋转：同一草图内画闭合轮廓与中心线，检查轮廓不跨越旋转轴，再 FeatureRevolve2。"""
from __future__ import annotations

import math

try:
    from .sw_part import _ensure_sketch_selected, profile_arc_center
except ImportError:
    from sw_part import _ensure_sketch_selected, profile_arc_center

AXIS_SNAP_M = 2e-6  # 比坐标取三位小数（轮廓点与轴点各 0.0005 mm）的误差略大；轴点相距远小于轮廓长度时误差会被放大


def arc_points(x1, y1, x2, y2, bulge, samples=16):
    """@brief 弧段上的采样点（含端点），bulge = tan(θ/4)，>0 逆时针。"""
    cx, cy = profile_arc_center(x1, y1, x2, y2, bulge)
    radius = math.hypot(x1 - cx, y1 - cy)
    start = math.atan2(y1 - cy, x1 - cx)
    sweep = 4.0 * math.atan(bulge)
    return [(cx + radius * math.cos(start + sweep * i / samples), cy + radius * math.sin(start + sweep * i / samples))
            for i in range(samples + 1)]


def profile_points(vertices, samples=16):
    """@brief 轮廓的全部检查点：顶点与每段圆弧上的采样点，附带所属顶点序号。"""
    points = []
    count = len(vertices)
    for index, (x1, y1, bulge) in enumerate(vertices):
        x2, y2, _next = vertices[(index + 1) % count]
        points.append((index, x1, y1))
        if bulge:
            points.extend((index, x, y) for x, y in arc_points(x1, y1, x2, y2, bulge, samples)[1:-1])
    return points


def axis_segment(axis, vertices, axis_points=None, margin=0.005):
    """
    @brief 旋转轴（草图坐标，米）。sketch_x / sketch_y 为过草图原点的坐标轴，长度覆盖轮廓投影并留余量。
    @return ((x1, y1), (x2, y2))
    """
    xs = [x for _i, x, _y in profile_points(vertices)]
    ys = [y for _i, _x, y in profile_points(vertices)]
    if axis == "sketch_x":
        return (min(xs) - margin, 0.0), (max(xs) + margin, 0.0)
    if axis == "sketch_y":
        return (0.0, min(ys) - margin), (0.0, max(ys) + margin)
    if axis == "points":
        if not axis_points or len(axis_points) != 2:
            raise ValueError("axis='points' requires axis_points_mm with two points")
        (x1, y1), (x2, y2) = axis_points
        if math.hypot(x2 - x1, y2 - y1) < 1e-6:
            raise ValueError("axis_points_mm must be two different points")
        return (float(x1), float(y1)), (float(x2), float(y2))
    raise ValueError(f"unknown axis {axis!r}")


def _axis_chains(vertices, along, on_axis):
    """
    @brief 轮廓中连续、同向、两端都属于 on_axis 的直线边。
    @param along 各顶点沿轴的位置；短于 1 µm 的边不算。
    @return [(顶点序号列表, 起止位置的小值, 大值)]
    """
    count = len(vertices)

    def direction(index):
        following = (index + 1) % count
        step = along[following] - along[index]
        if vertices[index][2] or index not in on_axis or following not in on_axis or abs(step) < 1e-6:
            return 0
        return 1 if step > 0 else -1

    directions = [direction(index) for index in range(count)]
    chains = []
    for index in range(count):
        if directions[index] and directions[index - 1] != directions[index]:
            chain = [index]
            while directions[chain[-1]] == directions[index]:
                chain.append((chain[-1] + 1) % count)
            chains.append((chain, *sorted((along[chain[0]], along[chain[-1]]))))
    return chains


def _apart(chain, others):
    return all(chain[1] > other[2] + 1e-6 or chain[2] < other[1] - 1e-6 for other in others)


def snap_to_axis(vertices, p1, p2, tolerance=AXIS_SNAP_M):
    """
    @brief 轮廓中沿旋转轴的直线边：两端离轴不超过 tolerance 时精确移到轴上，圆弧的 bulge 不变。
        坐标取三四位小数时，斜轴上的边会偏离轴线：偏到另一侧则旋转失败，偏在同侧则留下看不见的微孔。
        SOLIDWORKS 2026 实测：只以一个点碰到轴的轮廓、以及在轴上折返的轮廓都无法旋转，因此
        单独靠近轴的顶点、尖端之前的采样点保持原样；在轴上会互相重叠或相接的几段边中只移动最长的一段，
        已经精确在轴上的边优先。移动后若轮廓仍在轴上重叠，或出现短于 1 µm 的边，则全部保持原样。
    @return (vertices, moved)，moved 为 [(顶点序号, 移动距离)]，只含移动超过 1 nm 的顶点。
    """
    (x1, y1), (x2, y2) = p1, p2
    length = math.hypot(x2 - x1, y2 - y1)
    ux, uy = (x2 - x1) / length, (y2 - y1) / length
    along = [(x - x1) * ux + (y - y1) * uy for x, y, _bulge in vertices]
    away = [abs(ux * (y - y1) - uy * (x - x1)) for x, y, _bulge in vertices]
    exact = {index for index, distance in enumerate(away) if distance <= 1e-9}

    accepted = []
    near = {index for index, distance in enumerate(away) if distance <= tolerance}
    if len(near) == len(vertices) and not any(bulge for _x, _y, bulge in vertices):
        return list(vertices), []
    for chain in sorted(_axis_chains(vertices, along, near), key=lambda item: (not exact.issuperset(item[0]), item[1] - item[2])):
        if _apart(chain, accepted):
            accepted.append(chain)
    on_axis = {index for chain in accepted for index in chain[0]}
    result = [(x1 + along[index] * ux, y1 + along[index] * uy, bulge) if index in on_axis else (x, y, bulge)
              for index, (x, y, bulge) in enumerate(vertices)]

    final = _axis_chains(vertices, along, on_axis | exact)
    if (any(not _apart(chain, final[:index]) for index, chain in enumerate(final))
            or any(math.hypot(x - result[index - 1][0], y - result[index - 1][1]) < 1e-6 for index, (x, y, _bulge) in enumerate(result))):
        return list(vertices), []
    return result, [(index, away[index]) for index in sorted(on_axis - exact)]


def check_profile_side(vertices, p1, p2, tolerance=1e-7):
    """
    @brief 轮廓必须整体位于旋转轴一侧（可贴在轴上）。
    @return +1 或 -1（轮廓所在侧）；
    @raise ValueError 指出跨到另一侧的顶点序号，或轮廓全部落在轴上。
    """
    (x1, y1), (x2, y2) = p1, p2
    length = math.hypot(x2 - x1, y2 - y1)
    side = 0
    first = None
    for index, x, y in profile_points(vertices):
        distance = ((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)) / length
        if abs(distance) <= tolerance:
            continue
        current = 1 if distance > 0 else -1
        if side == 0:
            side, first = current, index
        elif current != side:
            raise ValueError(f"profile crosses the revolve axis near profile_points_mm[{index}] "
                             f"(profile_points_mm[{first}] is on the other side)")
    if side == 0:
        raise ValueError("profile lies on the revolve axis")
    return side


def revolve_feature(model, sketch_ref, angle_rad, cut=False, merge=True):
    """
    @brief FeatureRevolve2，单方向给定角度；草图内唯一的中心线即旋转轴，转向见 sweep_box。
    @return IFeature 或 None。
    """
    _ensure_sketch_selected(model, sketch_ref)
    return model.FeatureManager.FeatureRevolve2(
        True,               # SingleDir
        True,               # IsSolid
        False,              # IsThin
        bool(cut),          # IsCut
        False,              # ReverseDir
        False,              # BothDirectionUpToSameEntity
        0, 0,               # Dir1Type, Dir2Type: swEndCondBlind
        float(angle_rad), 0.0,
        False, False,       # OffsetReverse1/2
        0.0, 0.0,           # OffsetDistance1/2
        0, 0.0, 0.0,        # ThinType, ThinThickness1/2
        True if cut else bool(merge),
        True, True,         # UseFeatScope, UseAutoSelect
    )


def _angle_in_arc(angle, start, sweep, eps=1e-12):
    """@brief angle 是否落在从 start 起、扫过 sweep（带符号，>0 逆时针）的弧内。"""
    if sweep >= 0:
        return (angle - start) % (2.0 * math.pi) <= sweep + eps
    return (start - angle) % (2.0 * math.pi) <= -sweep + eps


def _support(vertices, wx, wy):
    """@brief 线性函数 wx·x + wy·y 在闭合直线/圆弧轮廓上的最大值（圆弧取精确极值点，不靠采样）。"""
    best = -math.inf
    count = len(vertices)
    norm = math.hypot(wx, wy)
    for index, (x1, y1, bulge) in enumerate(vertices):
        best = max(best, wx * x1 + wy * y1)
        if bulge and norm > 0.0:
            x2, y2, _next = vertices[(index + 1) % count]
            cx, cy = profile_arc_center(x1, y1, x2, y2, bulge)
            if _angle_in_arc(math.atan2(wy, wx), math.atan2(y1 - cy, x1 - cx), 4.0 * math.atan(bulge)):
                best = max(best, wx * cx + wy * cy + math.hypot(x1 - cx, y1 - cy) * norm)
    return best


def _turn_range(a, b, angle_rad):
    """@brief a·cos φ + b·sin φ 在 φ ∈ [0, angle_rad] 上的 (最小值, 最大值)。"""
    values = [a, a * math.cos(angle_rad) + b * math.sin(angle_rad)]
    radius = math.hypot(a, b)
    if radius > 0.0:
        peak = math.atan2(b, a) % (2.0 * math.pi)
        if peak <= angle_rad + 1e-12:
            values.append(radius)
        if (peak + math.pi) % (2.0 * math.pi) <= angle_rad + 1e-12:
            values.append(-radius)
    return min(values), max(values)


def sketch_frame(array_data, tolerance=1e-6):
    """
    @brief 草图到模型的 IMathTransform.ArrayData（ISketch.ModelToSketchTransform 的 Inverse）：
        [0:3] 草图 X 轴、[3:6] 草图 Y 轴（模型坐标），[9:12] 平移，[12] 比例。
    @return (origin, x_axis, y_axis, scale)
    @raise ValueError 数据不全、非有限数或两轴不是正交单位向量。
    """
    data = [float(v) for v in list(array_data)[:13]]
    if len(data) != 13 or not all(math.isfinite(v) for v in data):
        raise ValueError("sketch transform must have at least 13 finite numbers")
    x_axis, y_axis, origin = data[0:3], data[3:6], data[9:12]
    scale = data[12] or 1.0
    dot = sum(p * q for p, q in zip(x_axis, y_axis))
    if (abs(math.sqrt(sum(v * v for v in x_axis)) - 1.0) > tolerance
            or abs(math.sqrt(sum(v * v for v in y_axis)) - 1.0) > tolerance or abs(dot) > tolerance):
        raise ValueError("sketch transform axes are not orthonormal")
    return origin, x_axis, y_axis, scale


def sweep_box(vertices, p1, p2, angle_rad, array_data):
    """
    @brief 轮廓绕中心线 p1→p2 按右手定则（拇指指向 p2）转过 angle_rad 扫出的实体的包围盒，模型坐标，米。
        与 FeatureRevolve2 单方向、ReverseDir=False 的实测转向一致（右视基准面，轴 [[0, y], [-5, y]]，
        轮廓在轴上方：从 +Y 转向 -X；交换两点即反向）。轮廓与轴线同在草图平面内，故各坐标的极值可对轮廓精确求出。
    @param array_data 草图到模型变换的 ArrayData，见 sketch_frame。
    @return [xmin, ymin, zmin, xmax, ymax, zmax]
    """
    origin, x_axis, y_axis, scale = sketch_frame(array_data)
    (x1, y1), (x2, y2) = p1, p2
    length = math.hypot(x2 - x1, y2 - y1)
    ux, uy = (x2 - x1) / length, (y2 - y1) / length
    side = check_profile_side(vertices, p1, p2)
    vx, vy = -uy * side, ux * side  # 草图内垂直于轴、指向轮廓一侧
    axis = [ux * x_axis[i] + uy * y_axis[i] for i in range(3)]
    radial = [vx * x_axis[i] + vy * y_axis[i] for i in range(3)]
    turned = [axis[1] * radial[2] - axis[2] * radial[1],
              axis[2] * radial[0] - axis[0] * radial[2],
              axis[0] * radial[1] - axis[1] * radial[0]]
    start = [origin[i] + scale * (x1 * x_axis[i] + y1 * y_axis[i]) for i in range(3)]
    low, high = [], []
    for i in range(3):
        least, most = _turn_range(radial[i], turned[i], angle_rad)
        # 轮廓点 p：沿轴 h = (p - p1)·u，到轴距离 ρ = (p - p1)·v ≥ 0；坐标 = start + scale·(h·axis + ρ·(转后径向))。
        hx, hy = axis[i] * ux + most * vx, axis[i] * uy + most * vy
        high.append(start[i] + scale * (_support(vertices, hx, hy) - hx * x1 - hy * y1))
        lx, ly = axis[i] * ux + least * vx, axis[i] * uy + least * vy
        low.append(start[i] - scale * (_support(vertices, -lx, -ly) + lx * x1 + ly * y1))
    return low + high


def _box_tolerance(box):
    return 2e-5 + 1e-3 * max(box[i + 3] - box[i] for i in range(3))


def _contains(outer, inner, tolerance):
    return all(outer[i] - tolerance <= inner[i] and inner[i + 3] <= outer[i + 3] + tolerance for i in range(3))


def _clip(box, limit, tolerance):
    low = [max(box[i], limit[i]) for i in range(3)]
    high = [min(box[i + 3], limit[i + 3]) for i in range(3)]
    if any(low[i] > high[i] + tolerance for i in range(3)):
        return None
    for i in range(3):
        if low[i] > high[i]:
            low[i] = high[i] = (low[i] + high[i]) / 2.0
    return low + high


def union_box(boxes):
    """@brief 多个 [xmin, ymin, zmin, xmax, ymax, zmax] 的并集；空列表返回 None。"""
    boxes = [list(box) for box in boxes if box is not None and len(box) == 6]
    if not boxes:
        return None
    return [min(box[i] for box in boxes) for i in range(3)] + [max(box[i + 3] for box in boxes) for i in range(3)]


def revolve_feature_box(face_boxes, sweep, opposite=None):
    """
    @brief 旋转特征自身的包围盒：特征所属面（IFeature.GetFaces → IFace2.GetBox）各自裁到扫掠实体盒内再求并。
        与已有实体合并时，共面/同轴的面会并成一张跨过旧几何的面并归到新特征，只用面盒会得到整块实体的包围盒。
    @param face_boxes 特征各面的盒，米。
    @param sweep 按右手定则预期方向的扫掠盒（sweep_box）；None 表示读不到草图变换，退回只用面盒。
    @param opposite 反方向的扫掠盒；给出时按“完整落在哪个扫掠盒里的面更多”核对实际转向，相同则取预期方向。
    @return (box, source, direction_check)：source 为 faces_in_sweep / sweep / faces；
        direction_check 为 matches_rule / opposite_to_rule / undetermined，未核对时为 None。
    """
    boxes = [list(box) for box in face_boxes if box is not None and len(box) == 6]
    if sweep is None:
        return union_box(boxes), "faces", None
    target, check = list(sweep), None
    if opposite is not None:
        tolerance = _box_tolerance(sweep)
        expected = sum(_contains(sweep, box, tolerance) for box in boxes)
        other = sum(_contains(opposite, box, tolerance) for box in boxes)
        if other > expected:
            target, check = list(opposite), "opposite_to_rule"
        else:
            check = "matches_rule" if expected > other else "undetermined"
    tolerance = _box_tolerance(target)
    clipped = [box for box in (_clip(box, target, tolerance) for box in boxes) if box is not None]
    if clipped:
        return union_box(clipped), "faces_in_sweep", check
    return target, "sweep", check
