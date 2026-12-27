"""Тело вращения по профилю: ось, проверка стороны профиля с точками дуг (без SolidWorks)."""
import math

import pytest

from scripts.sw_revolve import arc_points, axis_segment, check_profile_side, snap_to_axis

MM = 0.001


def verts(points):
    return [(p[0] * MM, p[1] * MM, p[2] if len(p) == 3 else 0.0) for p in points]


# Полупрофиль датчика: ось — Y эскиза, x ≥ 0: дно, конус, сферический купол дугой до оси.
SENSOR = verts([[0, 0], [35, 0], [35, 8], [24, 30, 0.25], [0, 48.5]])


def test_arc_points_follow_bulge_direction():
    pts = arc_points(0.0, 0.0, 2.0, 0.0, 1.0, samples=4)  # полуокружность против часовой: середина снизу
    assert pts[0] == pytest.approx((0.0, 0.0)) and pts[-1] == pytest.approx((2.0, 0.0))
    assert pts[2] == pytest.approx((1.0, -1.0))


def test_sensor_profile_is_on_one_side_of_sketch_y():
    p1, p2 = axis_segment("sketch_y", SENSOR)
    assert p1[0] == 0.0 and p2[0] == 0.0 and p1[1] < 0 < 0.0485 < p2[1]
    assert check_profile_side(SENSOR, p1, p2) in (1, -1)


def test_profile_crossing_axis_is_refused_with_vertex_number():
    crossing = verts([[-5, 0], [35, 0], [35, 10], [-5, 10]])
    p1, p2 = axis_segment("sketch_y", crossing)
    with pytest.raises(ValueError, match=r"profile_points_mm\[\d\]"):
        check_profile_side(crossing, p1, p2)


def test_arc_bulging_over_the_axis_is_refused():
    # Вершины справа от оси, но дуга между ними уходит за ось.
    profile = verts([[2, 0], [10, 0], [10, 10], [2, 10, 1.0]])  # против часовой: середина дуги в (−3; 5)
    p1, p2 = axis_segment("sketch_y", profile)
    with pytest.raises(ValueError):
        check_profile_side(profile, p1, p2)


def test_axis_points_and_errors():
    (a, b) = axis_segment("points", SENSOR, [(0.0, 0.0), (0.0, 0.01)])
    assert a == (0.0, 0.0) and b == (0.0, 0.01)
    with pytest.raises(ValueError):
        axis_segment("points", SENSOR, [(0.0, 0.0), (0.0, 0.0)])
    with pytest.raises(ValueError):
        axis_segment("points", SENSOR, None)


def test_profile_on_the_axis_only_is_refused():
    flat = verts([[0, 0], [0, 10], [0, 20]])
    with pytest.raises(ValueError, match="on the revolve axis"):
        check_profile_side(flat, (0.0, -1.0), (0.0, 1.0))


def _on_slanted_axis(digits, offset=0.0):
    """Прямоугольник 20 × 6 мм, прилегающий стороной к оси под 37°, координаты округлены (мм)."""
    ux, uy = math.cos(math.radians(37)), math.sin(math.radians(37))
    at = lambda along, away: [round(3 + along * ux - away * uy, digits), round(5 + along * uy + away * ux, digits)]
    axis = [(3 * MM, 5 * MM), ((3 + 20 * ux) * MM, (5 + 20 * uy) * MM)]
    return verts([at(0, offset), at(0, 6), at(20, 6), at(20, offset)]), axis


@pytest.mark.parametrize(("digits", "offset", "count"), [(3, 0.0, 1), (4, 0.0, 1), (9, 0.0, 0), (9, 0.001, 2), (9, -0.0015, 2)])
def test_points_near_a_slanted_axis_are_moved_onto_it(digits, offset, count):
    profile, (p1, p2) = _on_slanted_axis(digits, offset)
    snapped, moved = snap_to_axis(profile, p1, p2)
    length = math.hypot(p2[0] - p1[0], p2[1] - p1[1])
    away = [abs((p2[0] - p1[0]) * (y - p1[1]) - (p2[1] - p1[1]) * (x - p1[0])) / length for x, y, _b in snapped]
    assert away[0] < 1e-15 and away[3] < 1e-15 and snapped[1:3] == profile[1:3]
    assert len(moved) == count and all(index in (0, 3) and shift < 2e-6 for index, shift in moved)
    assert check_profile_side(snapped, p1, p2) == 1


def test_real_gap_and_arcs_stay_as_given():
    gap = verts([[0.0021, 0], [10, 0, 0.5], [10, 20], [0.0021, 20]])
    assert snap_to_axis(gap, (0.0, 0.0), (0.0, 0.02)) == (gap, [])
    dome = verts([[0.001, 0], [10, 0, 0.414], [0.0005, 10]])
    snapped, moved = snap_to_axis(dome, (0.0, 0.0), (0.0, 0.01))
    assert [v[2] for v in snapped] == [0.0, 0.414, 0.0] and [index for index, _shift in moved] == [0, 2]


CUSP = [[0, 0]] + [[round(2 * (1 - k / 50) ** 2, 4), round(20 * k / 50, 4)] for k in range(51)]  # …, [0.0032, 19.2], [0.0008, 19.6], [0, 20]


@pytest.mark.parametrize("points", [
    CUSP,                                               # острая вершина: перед ней точка контура в 0,8 мкм от оси
    [[-x, y] for x, y in CUSP],
    CUSP[::-1],
    [[0, 0], [5, 0], [0.0015, 10], [0, 10]],            # вершина шириной 1,5 мкм
    [[0, 0], [5, 0], [1, 10], [0.001, 18], [0.001, 20], [0, 20]],            # тупая игла: боковая сторона вдоль оси
    [[0, 0], [5, 0], [5, 20], [0.0015, 20], [0.0015, 10], [0, 10]],          # уступ 1,5 мкм между двумя рёбрами
    [[0, 0], [5, 0], [0, 12], [0.0004, 20]],                                 # касание оси, дальше вдоль неё и назад
    [[0, 0], [0.0014, 10], [0, 10, -0.2], [6, 12], [6, 0]],                  # сдвинутая точка совпала бы с соседней
    [[0, 0], [0.0014, 0], [0.0014, 10], [0.0003, 10]],                       # весь контур уже 2 мкм
    [[0.0005, 5], [10, 0], [10, 10]],                   # контур касается оси одной точкой
    [[-0.0005, 5], [10, 0], [10, 10]],
    [[0, 0, 0.4], [0.0005, 10], [10, 5]],               # к оси подходит дуга, а не прямая
])
def test_points_that_do_not_bound_an_edge_on_the_axis_stay(points):
    """Со складкой на оси и с касанием в одной точке SolidWorks тело не строит, а с исходными точками строит."""
    profile = verts(points)
    snapped, moved = snap_to_axis(profile, (0.0, 0.0), (0.0, 0.02))
    assert moved == [] and [v[:2] for v in snapped] == [pytest.approx(v[:2], abs=1e-15) for v in profile]


def test_longest_edge_wins_and_separate_edges_are_moved_together():
    spindle = verts([[0.0009, 0.4], [3, 10], [0.0008, 19.6], [0.0004, 20], [-0.0003, 0]])  # вершины с обоих концов
    snapped, moved = snap_to_axis(spindle, (0.0, 0.0), (0.0, 0.02))
    assert [index for index, _shift in moved] == [3, 4] and [v[0] for v in snapped] == pytest.approx([0.9e-6, 0.003, 0.8e-6, 0.0, 0.0], abs=1e-15)
    dumbbell = verts([[0.0004, 0], [5, 0], [5, 5], [0.0006, 5], [0.0006, 3], [2, 3], [2, 2], [0.0004, 2]])
    snapped, moved = snap_to_axis(dumbbell, (0.0, 0.0), (0.0, 0.005))
    assert [index for index, _shift in moved] == [0, 3, 4, 7]
    split = verts([[0.0004, 0], [5, 0], [5, 9], [0.0004, 9], [0.0005, 6], [0.0006, 3]])  # сторона из трёх отрезков
    assert [index for index, _shift in snap_to_axis(split, (0.0, 0.009), (0.0, 0.0))[1]] == [0, 3, 4, 5]


def test_arc_starting_on_the_axis_keeps_its_bulge():
    dome = verts([[0.0004, 10, -0.4142], [10, 0], [0.0003, 0]])
    moved, points = snap_to_axis(dome, (0, 0), (0, 0.01))
    assert [index for index, _shift in points] == [0, 2] and moved[0][2] == dome[0][2]


@pytest.mark.parametrize("degrees", [15, 37, 52, 71])
def test_sphere_of_one_arc_on_a_slanted_axis(degrees):
    """Все три точки лежат у оси, но контур — полная окружность: ребро оси ставится на ось."""
    ux, uy = math.cos(math.radians(degrees)), math.sin(math.radians(degrees))
    point = lambda along: (round(3 + along * ux, 3), round(5 + along * uy, 3))
    a, c, b = point(-10), point(1), point(10)
    for bulge in (1.0, -1.0):
        sphere = verts([a, c, (*b, bulge)])
        moved, _points = snap_to_axis(sphere, sphere[0][:2], sphere[2][:2])
        check_profile_side(moved, sphere[0][:2], sphere[2][:2])
        (x1, y1), (x2, y2), (x, y) = sphere[0][:2], sphere[2][:2], moved[1][:2]
        assert abs((x2 - x1) * (y - y1) - (y2 - y1) * (x - x1)) / math.hypot(x2 - x1, y2 - y1) < 1e-12 and moved[2][2] == bulge
