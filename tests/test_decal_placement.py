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
  $up=if($c.up){[double[]]$c.up}else{$null}
  $r=[DecalPlacement]::Resolve([double[]]$c.n,[double[]]$c.u,[double[]]$c.v,$c.su,$c.sv,$c.rot,$up)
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
