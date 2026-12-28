"""Decal placement on flat faces: the C# rule against directions measured on rendered views of SOLIDWORKS 2026.

Only the DecalPlacement class is compiled, so SOLIDWORKS is not needed; Windows PowerShell is."""
import json
import math
import os
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(os.name != "nt", reason="compiles C# with Windows PowerShell")
SOURCE = Path(__file__).resolve().parents[1] / "scripts" / "sw_native_wire.cs"
SCRIPT = """$ErrorActionPreference='Stop'; [Console]::OutputEncoding=New-Object System.Text.UTF8Encoding($false)
$data=[IO.File]::ReadAllText($env:DECAL_CASES) | ConvertFrom-Json
Add-Type -TypeDefinition ([IO.File]::ReadAllText($env:DECAL_CODE))
$rows=foreach($c in $data){ try { if($c.laid){$q=$c.laid; @{laid=[DecalPlacement]::Laid($q[0],$q[1],$q[2],$q[3],$q[4])}; continue}
  if($c.flip){$q=$c.flip; @{angle=[DecalPlacement]::AppliedAngle($q[0],$q[1]);mirror=[DecalPlacement]::AppliedMirror($q[2],$q[1]);seen=[DecalPlacement]::Flipped($q[3],$q[2],$q[4])}; continue}
  if($c.read){$q=$c.read; $p=[DecalPlacement]::Read([double[]]$q.right,[double[]]$q.up,[double[]]$q.u,[double[]]$q.v,[double[]]$q.uv,[double[]]$q.mid,$q.diagonal,[double[]]$q.move,[double[]]$q.scale,$q.angle,$q.mirrored,[double[]]$q.points)
    if($p -eq $null){@{none=$true}}else{@{center=$p.center;right=$p.right;up=$p.up;w=$p.width;h=$p.height;box=[DecalPlacement]::Box($p.center,$p.right,$p.up,$p.width,$p.height)}}; continue}
  if($c.cover){$q=$c.cover; @{covered=[DecalPlacement]::Covered([double[]]$q.points,[double[]]$q.center,[double[]]$q.right,[double[]]$q.up,$q.w,$q.h)}; continue}
  if($c.state){$q=$c.state; @{state=[DecalPlacement]::State($q[0],$q[1],$q[2],$q[3])}; continue}
  if($c.leaning){$q=$c.leaning; @{leaning=[DecalPlacement]::Leaning($q[0],[double[]]$q[1],[double[]]$q[2])}; continue}
  if($c.diagonal){$q=$c.diagonal; @{diagonal=[DecalPlacement]::Diagonal($q.fitted,[double[]]$q.body,$q.scale,$q.width)}; continue}
  if($c.miss){$q=$c.miss; $p=New-Object DecalPlacement+Picture; $p.center=[double[]]$q.shown[0..2]; $p.width=$q.shown[3]; $p.height=$q.shown[4]
    @{miss=[DecalPlacement]::Miss($p,[double[]]$q.wanted[0..2],$q.wanted[3],$q.wanted[4])}; continue}
  if($c.middle){$q=$c.middle; @{center=[DecalPlacement]::Center([double[]]$q.u,[double[]]$q.v,[double[]]$q.mid,[double[]]$q.points)}; continue}
  $up=if($c.up){[double[]]$c.up}else{$null}
  $r=[DecalPlacement]::Resolve([double[]]$c.n,[double[]]$c.u,[double[]]$c.v,$c.su,$c.sv,$c.rot,$up)
  if($c.area){[DecalPlacement]::Fit($r,[double[]]$c.n,[double[]]$c.center,[double[]]$c.area); @{w=$r.width;h=$r.height;shift=$r.shift;right=$r.right;up=$r.up}; continue}
  if($r -eq $null){@{none=$true}}else{@{right=$r.right;up=$r.up;w=$r.width;h=$r.height;angle=$r.angle_deg}} } catch { @{error=$_.Exception.Message} } }
ConvertTo-Json -Compress -Depth 4 @($rows)"""


def resolve(tmp_path, cases):
    text = SOURCE.read_text(encoding="utf-8")
    code = "using System;\nusing System.Linq;\n" + text[text.index("public static class DecalPlacement"):text.index("public static class NativeWireTools")]
    (tmp_path / "placement.cs").write_text(code, encoding="utf-8-sig")
    (tmp_path / "cases.json").write_text(json.dumps([{"su": 30, "sv": 10, "rot": 0, "up": None, **c} for c in cases]), encoding="utf-8")
    done = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", SCRIPT], capture_output=True, encoding="utf-8",
                          env={**os.environ, "DECAL_CASES": str(tmp_path / "cases.json"), "DECAL_CODE": str(tmp_path / "placement.cs")}, timeout=120)
    assert done.returncode == 0, done.stderr
    rows = json.loads(done.stdout)
    assert len(rows) == len(cases)
    return rows


def close(got, wanted, tolerance=1e-6):
    return got is not None and all(abs(a - b) <= tolerance for a, b in zip(got, wanted, strict=True))


C = math.sqrt(0.5)
# outward normal, picture right as seen in a rendered view at rotation 0 (read off the pixels, so two digits on oblique faces)
MEASURED = [
    ((0, 0, -1), (1, 0, 0)), ((0, 0, 1), (1, 0, 0)), ((0, 1, 0), (-1, 0, 0)), ((0, -1, 0), (1, 0, 0)), ((1, 0, 0), (0, 1, 0)), ((-1, 0, 0), (0, -1, 0)),
    ((0, 0.9972, -0.0748), (-1, 0, 0)), ((0, 0.6522, -0.758), (1, 0, 0)), ((0, 0.0779, 0.997), (1, 0, 0)), ((0, -0.0748, -0.9972), (1, 0, 0)),
    ((0.6, 0.8, 0), (-0.8, 0.6, 0)), ((0.9615, -0.2747, 0), (0.27, 0.96, 0)), ((-0.908, 0.4191, 0), (-0.42, -0.91, 0)),
    ((0, 0.7413, 0.6712), (-1, 0, 0)), ((0, -0.7413, -0.6712), (1, 0, 0)),
    ((0.0504, 0.6648, 0.7453), (1, -0.02, -0.05)), ((-0.0504, -0.6648, -0.7453), (1, -0.02, -0.05)),
    ((0.5495, 0.5495, 0.6294), (0.81, -0.19, -0.55)), ((-0.5495, -0.5495, -0.6294), (0.81, -0.19, -0.55)),
    ((0.5014, -0.6217, 0.6017), (0.78, 0.03, -0.62)), ((-0.5014, 0.6217, -0.6017), (-0.78, -0.03, 0.62)),
    ((0.862, -0.0828, -0.5002), (-0.08, 0.95, -0.3)), ((-0.862, 0.0828, 0.5002), (0.08, -0.95, 0.3)),
    ((0.5002, 0.3001, 0.8123), (0.86, -0.08, -0.5)), ((-0.5002, -0.3001, -0.8123), (0.86, -0.08, -0.5)),
    ((-0.0828, 0.9503, -0.3001), (-0.86, 0.08, 0.5)), ((0.0828, -0.9503, 0.3001), (0.86, -0.08, -0.5)),
    ((-0.2867, -0.5629, -0.7752), (0.77, 0.34, -0.53)), ((0.2867, 0.5629, 0.7752), (0.78, 0.34, -0.53)),
    ((-0.7752, -0.3392, 0.533), (0.56, -0.75, 0.34)), ((0.7752, 0.3392, -0.533), (-0.56, 0.75, -0.34)),
    ((-0.5629, 0.7537, -0.3392), (-0.78, -0.34, 0.53)), ((0.5629, -0.7537, 0.3392), (0.78, 0.34, -0.53)),
    ((0, C, -C), (1, 0, 0)), ((0, -C, -C), (1, 0, 0)), ((0, -C, C), (1, 0, 0)), ((0, C, C), (1, 0, 0)),
    ((C, 0, -C), (C, 0, C)), ((C, 0, C), (C, 0, -C)), ((-C, 0, C), (C, 0, C)), ((-C, 0, -C), (C, 0, -C)),
    ((0.7827, 0.0295, -0.6217), (-0.5, 0.62, -0.6)), ((-0.7827, -0.0295, 0.6217), (0.5, -0.62, 0.6)),
]


def cross(a, b):
    return tuple(a[(i + 1) % 3] * b[(i + 2) % 3] - a[(i + 2) % 3] * b[(i + 1) % 3] for i in range(3))


def axes(n, right):
    """Exact unit normal, right and up of a face from the rounded readings."""
    size = math.sqrt(sum(v * v for v in n))
    n = tuple(v / size for v in n)
    lean = sum(a * b for a, b in zip(n, right, strict=True))
    flat = [r - lean * v for r, v in zip(right, n, strict=True)]
    size = math.sqrt(sum(v * v for v in flat))
    right = tuple(v / size for v in flat)
    return n, right, cross(n, right)


def minus(v):
    return tuple(-q for q in v)


def test_default_direction_matches_rendered_views(tmp_path):
    cases, wanted = [], []
    for n, right in MEASURED:
        n, right, top = axes(n, right)
        for u, v in ((right, top), (top, right), (minus(right), top), (minus(top), minus(right))):  # however the surface is laid out
            cases.append({"n": n, "u": u, "v": v})
            wanted.append((right, top, (30, 10) if abs(sum(a * b for a, b in zip(u, right, strict=True))) > 0.9 else (10, 30)))
    unknown = 0
    for case, (right, top, size), row in zip(cases, wanted, resolve(tmp_path, cases), strict=True):
        if row.get("none"):  # allowed only on faces oblique to all three axes; never a wrong answer
            assert min(abs(q) for q in case["n"]) > 1e-3, (case, row)
            unknown += 1
            continue
        assert close(row.get("right"), right) and close(row["up"], top) and close([row["w"], row["h"]], size), (case, row)
    assert unknown == 4 * 12, unknown


def test_rotated_picture_covers_the_face_and_keeps_its_proportions(tmp_path):
    face = {"n": (0, 0, 1), "u": (1, 0, 0), "v": (0, 1, 0)}
    quarter, half, tilted, back = resolve(tmp_path, [{**face, "rot": r} for r in (90, 180, 30, -270)])
    assert close([quarter["w"], quarter["h"]], [10, 30]) and close(quarter["right"], [0, 1, 0]) and close(quarter["up"], [-1, 0, 0])
    assert close([half["w"], half["h"]], [30, 10]) and close(half["up"], [0, -1, 0])
    c, s = math.cos(math.radians(30)), math.sin(math.radians(30))
    k = (30 * s + 10 * c) / 10  # the short side needs more: same proportions, no corner of the face left bare
    assert close([tilted["w"], tilted["h"]], [30 * k, 10 * k]) and close(tilted["right"], [c, s, 0])
    assert back["angle"] == 90 and close([back["w"], back["h"]], [10, 30])
    almost, = resolve(tmp_path, [{**face, "up": (-1, 1e-5, 0)}])  # a hand-written direction is still a right angle
    assert close([almost["w"], almost["h"]], [10, 30])


def test_picture_up_turns_the_picture_on_any_flat_side(tmp_path):
    faces = [axes(n, right) for n, right in MEASURED if abs(n[1]) < 0.9 and min(abs(q) for q in n) < 1e-3]
    rows = resolve(tmp_path, [{"n": n, "u": right, "v": top, "up": (0, 1, 0)} for n, right, top in faces])
    for (n, _right, _top), row in zip(faces, rows, strict=True):
        flat = [(1.0 if i == 1 else 0.0) - n[1] * n[i] for i in range(3)]  # +Y laid onto the face
        size = math.sqrt(sum(v * v for v in flat))
        assert close(row["up"], [v / size for v in flat]) and close(row["right"], cross(row["up"], n)), (n, row)
    face = {"n": (1, 0, 0), "u": (0, 0, 1), "v": (0, 1, 0)}
    upright, turned, against = resolve(tmp_path, [{**face, "up": (0, 1, 0)}, {**face, "up": (0, 5, 0), "rot": 90}, {**face, "up": (1, 0, 0)}])
    assert close(upright["right"], [0, 0, -1]) and close([upright["w"], upright["h"]], [30, 10])
    assert close(turned["up"], [0, 0, 1]) and "perpendicular" in against["error"]


def test_uncertain_directions_are_not_guessed(tmp_path):
    lean = math.radians(44.8)  # not 45 degrees, yet too close to tell which side SOLIDWORKS takes
    close_call = (0, math.sin(lean), math.cos(lean))
    diagonal = {"n": (0, 0, 1), "u": (C, C, 0), "v": (-C, C, 0)}  # four turns equally far from the side's own directions
    rows = resolve(tmp_path, [
        {"n": close_call, "u": (1, 0, 0), "v": cross(close_call, (1, 0, 0))}, diagonal,
        {"n": (0, 0, 1), "u": (1, 0, 0), "v": (0.5, 0.8, 0)}, {"n": (0, 0, 0), "u": (1, 0, 0), "v": (0, 1, 0)},
        {"n": (0, 0, 1), "u": (1, 0, 0), "v": (0, 0, 1)}])
    assert [r.get("none", False) for r in rows] == [True] * 5, rows


def test_readback_of_angle_and_mirror(tmp_path):
    # stored angle (clockwise) and mirror flag, then the requested angle (counter-clockwise), mirror_width, mirror_height
    good = [(0, False, 0, False, False), (270, False, 90, False, False), (180, False, 180, False, False), (330, False, 30, False, False),
            (0, True, 0, True, False), (180, True, 0, False, True), (90, False, 90, True, True), (90, True, 90, False, True)]
    bad = [(0, True, 0, False, False), (90, False, 90, False, False), (0, False, 180, False, False), (0, False, 0, True, False), (30, False, 30, False, False)]
    assert [r["laid"] for r in resolve(tmp_path, [{"laid": q} for q in good + bad])] == [True] * len(good) + [False] * len(bad)


def stored(angle, mirror_width, mirror_height, solidworks_flips):
    """Angle (clockwise) and mirror flag SOLIDWORKS reports: its own left-right flip comes after the requested turn and mirrors."""
    t, w, h, side = math.radians(angle), -1 if mirror_width else 1, -1 if mirror_height else 1, -1 if solidworks_flips else 1
    m = side * w * h  # the turn that is left once the reported mirror is taken out
    return round(math.degrees(math.atan2(-math.sin(t) * w * m, side * math.cos(t) * w * m)), 6) % 360, m < 0


def test_a_flipped_picture_is_noticed_and_cancelled(tmp_path):
    assert stored(90, False, False, True) == (90, True) and stored(0, False, True, False) == (180, True)  # as read from SOLIDWORKS 2026
    wanted = [(angle, w, h, flips) for angle in (0, 30, 90, 180, 270, 300) for w in (False, True) for h in (False, True) for flips in (False, True)]
    first = resolve(tmp_path, [{"flip": [angle, flips, w, stored(angle, w, h, flips)[1], h]} for angle, w, h, flips in wanted])
    assert [r["seen"] for r in first] == [flips for *_, flips in wanted]
    final = [stored(r["angle"], r["mirror"], h, flips) for r, (_angle, _w, h, flips) in zip(first, wanted, strict=True)]
    checks = [{"laid": [*got, angle, w, h]} for got, (angle, w, h, _flips) in zip(final, wanted, strict=True)]
    assert all(r["laid"] for r in resolve(tmp_path, checks))
    untouched = [{"laid": [*stored(angle, w, h, True), angle, w, h]} for angle, w, h, flips in wanted if flips]
    assert not any(r["laid"] for r in resolve(tmp_path, untouched))


def turned(right, up, angle, mirror_width=False, mirror_height=False):
    """Right and up of a picture turned counter-clockwise, then mirrored, as seen on the face."""
    c, s = math.cos(math.radians(angle)), math.sin(math.radians(angle))
    r, u = [a * c + b * s for a, b in zip(right, up, strict=True)], [b * c - a * s for a, b in zip(right, up, strict=True)]
    return [-q for q in r] if mirror_width else r, [-q for q in u] if mirror_height else u


def reading(row, right, up):
    """Arguments of Read for a measured face, in metres."""
    uv = [q / 1000 for q in row["uv_mm"]]
    box = [q / 1000 for q in row["box_mm"]]
    middle = [(box[i] + box[i + 3]) / 2 for i in range(3)]
    return {"right": right, "up": up, "u": row["u"], "v": row["v"], "uv": uv, "mid": middle, "move": row["move"], "scale": row["scale"],
            "angle": row["angle"], "mirrored": row["mirrored"], "points": box[:3] + box[3:] + middle}, middle


def test_place_of_a_picture_is_read_back_from_the_face(tmp_path):
    """16 x 8 mm pictures laid 7 mm right and 4 mm up of the face centre on a 100 x 60 x 40 mm block, turned and mirrored."""
    rows = json.loads((Path(__file__).parent / "fixtures" / "decal_texture_readback.json").read_text(encoding="utf-8"))
    defaults = {(0, 0, 1): (1, 0, 0), (0, 0, -1): (1, 0, 0), (0, 1, 0): (-1, 0, 0), (-1, 0, 0): (0, -1, 0)}
    cases, wanted = [], []
    for row in rows:
        right = defaults[tuple(row["normal"])]
        up = cross(row["normal"], right)
        case, middle = reading(row, right, up)
        cases.append({"read": {**case, "diagonal": math.sqrt(0.1 ** 2 + 0.06 ** 2 + 0.04 ** 2)}})
        wanted.append(([m + 0.007 * a + 0.004 * b for m, a, b in zip(middle, right, up, strict=True)],
                       *turned(right, up, row["rotation_deg"], row["mirror_width"], row["mirror_height"])))
    assert len(rows) == 32
    for row, (center, right, up), got in zip(rows, wanted, resolve(tmp_path, cases), strict=True):
        assert close(got["center"], center, 2e-6) and close([got["w"], got["h"]], [0.016, 0.008], 1e-7), (row, got)
        assert close(got["right"], right, 1e-6) and close(got["up"], up, 1e-6), (row, got)


def test_pictures_are_centred_on_the_display_mesh(tmp_path):
    """Pictures laid by SOLIDWORKS 2026 over D-shaped, triangular, elliptic and quarter-ring faces, upright and turned by 90 degrees.

    The surface parameters of such faces reach beyond the face, on either side; the mesh of an ellipse is not symmetric."""
    rows = json.loads((Path(__file__).parent / "fixtures" / "decal_texture_shapes.json").read_text(encoding="utf-8"))
    reads, middles, faces = [], [], []
    for row in rows:
        u, v = row["u"], row["v"]
        n = cross(u, v)
        off = sum(a * b for a, b in zip(row["mid_mm"], n, strict=True))
        points = [(a * p + b * q + c * off) / 1000 for p, q in zip(row["mesh_u_mm"], row["mesh_v_mm"], strict=True) for a, b, c in zip(u, v, n, strict=True)]
        points += points[:3]
        case = {"u": u, "v": v, "mid": [q / 1000 for q in row["mid_mm"]], "points": points}
        reads.append({"read": {**case, "right": row["right"], "up": row["up"], "uv": [q / 1000 for q in row["uv_mm"]], "diagonal": row["diagonal_mm"] / 1000,
                               "move": row["move"], "scale": row["scale"], "angle": row["angle"], "mirrored": row["mirrored"]}})
        middles.append({"middle": case})
        faces.append([(points[i] + points[i + 3]) / 2 for i in range(3)])
    got = resolve(tmp_path, reads + middles)
    assert len(rows) == 28 and len({row["kind"] for row in rows}) == 7
    for row, face, picture, middle in zip(rows, faces, got, got[len(rows):], strict=False):
        assert close(middle["center"], face, 1e-9), (row, middle)
        assert close(picture["center"], face, 1e-6), (row, picture, face)
        assert close(sorted([picture["w"], picture["h"]]), sorted(q / 1000 for q in row["size_mm"]), 1e-6), (row, picture)


def test_a_cut_face_takes_its_picture_along(tmp_path):
    """A 100 x 60 mm picture on a plate 10 mm thick; cuts left the face -50..30, then -50..-10 mm wide (measured)."""
    plate = {"u": (-1, 0, 0), "v": (0, 1, 0), "scale": [1.17047, 1.950783], "angle": 0, "mirrored": False}
    left = resolve(tmp_path, [{"read": reading({**plate, "box_mm": [-50, -30, 0, edge, 30, 0], "uv_mm": [-edge, 50, -30, 30], "move": [move, 0.03]},
                                               (1, 0, 0), (0, 1, 0))[0] | {"diagonal": 0.117047}} for edge, move in ((30, 0.1154358), (-10, 0.2463073))])
    for got, middle in zip(left, (-0.01, -0.03), strict=True):  # same size, now around the middle of what is left
        assert close(got["center"], (middle, 0, 0), 2e-6) and close([got["w"], got["h"]], [0.1, 0.06], 1e-6)
        assert close(got["box"], (middle - 0.05, -0.03, 0, middle + 0.05, 0.03, 0), 2e-6)
    crooked, = resolve(tmp_path, [{"read": {**reading({**plate, "box_mm": [0, 0, 0, 1, 1, 0], "uv_mm": [0, 1, 0, 1], "move": [0, 0]}, (C, C, 0), (-C, C, 0))[0], "diagonal": 1}}])
    assert crooked["none"]  # directions that are not those of the surface: no answer rather than a wrong one


def test_print_area_sets_size_and_shift(tmp_path):
    face = {"n": (0, 0, 1), "u": (1, 0, 0), "v": (0, 1, 0), "su": 0.1, "sv": 0.06, "center": (0.01, 0.02, 0.005)}
    area = (0.0, 0.01, 0.005, 0.03, 0.05, 0.005)  # 30 x 40 mm, its middle 5 mm right and 10 mm up of the face centre
    plain, quarter, swapped = resolve(tmp_path, [{**face, "area": area}, {**face, "area": area, "rot": 90}, {**face, "area": area[3:] + area[:3]}])
    assert close([plain["w"], plain["h"], *plain["shift"]], [0.03, 0.04, 0.005, 0.01], 1e-9)
    assert close([quarter["w"], quarter["h"], *quarter["shift"]], [0.04, 0.03, 0.005, 0.01], 1e-9)  # the shift does not turn with the picture
    assert close([swapped["w"], swapped["h"], *swapped["shift"]], [0.03, 0.04, 0.005, 0.01], 1e-9)
    c, s = math.cos(math.radians(30)), math.sin(math.radians(30))
    corners = [0.01 + sign * (0.01 * c - 0.005 * s) for sign in (-1, 1)], [0.02 + sign * (0.01 * s + 0.005 * c) for sign in (-1, 1)]
    leaning, off_plane, empty = resolve(tmp_path, [
        {**face, "rot": 30, "area": (corners[0][0], corners[1][0], 0.005, corners[0][1], corners[1][1], 0.005)},
        {**face, "area": (0, 0, 0.005, 0.03, 0.04, 0.0052)}, {**face, "area": (0, 0, 0.005, 0.03, 0, 0.005)}])
    assert close([leaning["w"], leaning["h"], *leaning["shift"]], [0.02, 0.01, 0, 0], 1e-9)  # the area leans with the picture
    assert "plane" in off_plane["error"] and "no width or height" in empty["error"]


def test_share_of_a_picture_that_lies_on_the_face(tmp_path):
    """An L-shaped face 100 x 60 mm without its quarter x > 0, y > 0, as a mesh of two rectangles 20 mm above the origin."""
    def slab(x0, y0, x1, y1, z=0.02):
        return [x0, y0, z, x1, y0, z, x1, y1, z, x1, y1, z, x0, y1, z, x0, y0, z]

    mesh = slab(-0.05, -0.03, 0.05, 0) + slab(-0.05, 0, 0, 0.03)
    base = {"points": mesh, "right": (1, 0, 0), "up": (0, 1, 0), "w": 0.02, "h": 0.01}
    quarter = {"right": (0, 1, 0), "up": (-1, 0, 0), "w": 0.01, "h": 0.02}
    lean = {"right": (C, C, 0), "up": (-C, C, 0), "w": 0.02, "h": 0.02}
    cases = [({"center": (-0.02, -0.01, 0.02)}, 1), ({"center": (0.02, 0.015, 0.02)}, 0), ({"center": (0, 0.015, 0.02)}, 0.5), ({"center": (0.05, -0.015, 0.02)}, 0.5),
             ({"center": (0, 0.015, 0.02), **quarter}, 0.5), ({"center": (0, 0, 0.02), **lean}, 0.75), ({"center": (0.2, 0, 0.02)}, 0),
             ({"center": (0, 0, 0.02), "w": 0.1, "h": 0.06}, 0.75), ({"center": (0, 0, 0.02), "w": 0.2, "h": 0.12}, 0.1875)]
    got = resolve(tmp_path, [{"cover": {**base, **case}} for case, _share in cases])
    assert close([row["covered"] for row in got], [share for _case, share in cases], 1e-9), got


def test_what_is_said_about_a_picture(tmp_path):
    """Deviation from a full picture, share on the face, stored shift; lengths in metres."""
    cases = [((0.00004, 0.7, 0, 0), "full"), ((0.00004, 0.7, 0.00003, 0), "full"), ((0.01, 0.9, 0, 0), "middle"), ((0.01, 1, 0.00002, -0.00002), "middle"),
             ((0.01, 1, 0.005, 0), "inside"), ((0.01, 1, 0, -0.005), "inside"), ((0.01, 0.997, 0.005, 0), "inside"), ((0.01, 0.9, 0.005, 0), "beyond"),
             ((0.01, 0.9, 0, 0.005), "beyond"), ((0.01, 0, 0.005, 0.005), "beside"),
             ((0.01, 0, 0, 0), "beside")]  # in the middle of the face, but over a hole
    assert [row["state"] for row in resolve(tmp_path, [{"state": case} for case, _state in cases])] == [state for _case, state in cases]


def test_deviation_and_diagonal(tmp_path):
    base = (0.01, 0.02, 0.03, 0.1, 0.06)
    moved = [tuple(q + (0.001 * (i + 1) if i == k else 0) for i, q in enumerate(base)) for k in range(5)]
    rows = resolve(tmp_path, [{"miss": {"shown": shown, "wanted": base}} for shown in (base, *moved)])
    assert close([row["miss"] for row in rows], [0, 0.001, 0.002, 0.003, 0.004, 0.005], 1e-12)
    body = (0, 0, 0, 0.03, 0.04, 0.12)  # a decal fitted by SOLIDWORKS stores no useful width
    fitted, explicit = resolve(tmp_path, [{"diagonal": {"fitted": True, "body": body, "scale": 9, "width": 9}}, {"diagonal": {"fitted": False, "body": body, "scale": 6.5, "width": 0.02}}])
    assert close([fitted["diagonal"], explicit["diagonal"]], [0.13, 0.13], 1e-12)


def test_a_leaning_picture_is_told_on_any_flat_face(tmp_path):
    front, slanted, along, turned = (0, 0, 1), (0, 0.7413, 0.6712), (1, 0, 0), (math.cos(math.radians(30)), math.sin(math.radians(30)), 0)
    cases = [((0, front, along), False), ((-90, front, (0, -1, 0)), False), ((270.004, front, (0, -1, 0)), False), ((30, front, turned), True),
             ((0, front, turned), True), ((180, slanted, (-1, 0, 0)), False), ((90, slanted, (0, 0.6712, -0.7413)), False), ((30, slanted, along), True)]
    assert [row["leaning"] for row in resolve(tmp_path, [{"leaning": case} for case, _lean in cases])] == [lean for _case, lean in cases]
