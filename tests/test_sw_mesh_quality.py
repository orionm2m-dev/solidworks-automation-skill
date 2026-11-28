"""Mesh of glTF/GLB exports: one deviation for the document tree, refused values coarsened, restored, file summary."""
import json
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import sw_mesh_quality as q  # noqa: E402


class Ext:
    """Document preferences as SOLIDWORKS treats them: deviations below min_m are refused (return False)."""

    def __init__(self, deviation=0.00022, quality=2, min_m=0.00005):
        self.values = {("i", q.PREF_SHADED_QUALITY): quality, ("d", q.PREF_SHADED_DEVIATION): deviation}
        self.min_m = min_m

    def GetUserPreferenceInteger(self, pref, opt):
        return self.values[("i", pref)]

    def GetUserPreferenceDouble(self, pref, opt):
        return self.values[("d", pref)]

    def SetUserPreferenceInteger(self, pref, opt, value):
        self.values[("i", pref)] = value
        return True

    def SetUserPreferenceDouble(self, pref, opt, value):
        if value < self.min_m:
            return False
        self.values[("d", pref)] = value
        return True


class Doc:
    def __init__(self, path, kind=1, components=(), **ext):
        self.path, self.kind, self.components, self.Extension = path, kind, list(components), Ext(**ext)

    def GetType(self):
        return self.kind

    def GetPathName(self):
        return self.path

    def GetComponents(self, top_only):
        return self.components


class Comp:
    """Late-bound COM gives members without arguments as properties."""

    def __init__(self, doc):
        self.GetModelDoc2 = doc


class CallableProperty:
    """pywin32 sometimes returns a property as a callable object whose call fails with DISP_E_MEMBERNOTFOUND."""

    def __init__(self, doc):
        self.doc = doc

    def __call__(self):
        raise RuntimeError("(-2147352573, 'Member not found.', None, None)")

    def __getattr__(self, name):
        return getattr(self.doc, name)


def test_components_reached_through_every_com_shape():
    part = Doc("C:\\m\\p.SLDPRT")
    wrapped = Comp(None)
    wrapped.GetModelDoc2 = CallableProperty(part)
    asm = Doc("C:\\m\\a.SLDASM", kind=2, components=[Comp(part), wrapped])
    docs, unresolved = q.mesh_documents(asm)
    assert len(docs) == 2 and unresolved == 0


def test_refused_fine_values_are_coarsened_and_everything_is_restored():
    body = Doc("C:\\m\\body.SLDPRT", deviation=0.00019)
    lens = Doc("C:\\m\\lens.SLDPRT", deviation=0.00002, quality=3, min_m=0.00002)  # cannot go finer than it is
    asm = Doc("C:\\m\\a.SLDASM", kind=2, components=[Comp(body), Comp(body), Comp(lens), Comp(None)])
    with q.temporary_mesh_quality(asm, deviation_mm=0.01) as info:
        assert info["documents"] == 3 and info["components_without_document"] == 1
        applied_body = body.Extension.values[("d", q.PREF_SHADED_DEVIATION)]
        assert 0.00005 <= applied_body < 0.00005 * q.COARSEN_STEP  # finest value SOLIDWORKS accepts
        assert body.Extension.values[("i", q.PREF_SHADED_QUALITY)] == q.SHADED_CUSTOM
        assert lens.Extension.values[("d", q.PREF_SHADED_DEVIATION)] == 0.00002  # never made coarser
        assert info["finest_applied_mm"] == 0.02 and info["kept_original"] == 1
    assert body.Extension.values == {("i", q.PREF_SHADED_QUALITY): 2, ("d", q.PREF_SHADED_DEVIATION): 0.00019}
    assert lens.Extension.values == {("i", q.PREF_SHADED_QUALITY): 3, ("d", q.PREF_SHADED_DEVIATION): 0.00002}


def test_restored_when_the_export_fails_and_untouched_without_option():
    part = Doc("C:\\m\\p.SLDPRT", deviation=0.0005)
    with pytest.raises(RuntimeError):
        with q.temporary_mesh_quality(part, deviation_mm=0.1):
            assert part.Extension.values[("d", q.PREF_SHADED_DEVIATION)] == pytest.approx(0.0001)
            raise RuntimeError("SaveAs failed")
    assert part.Extension.values == {("i", q.PREF_SHADED_QUALITY): 2, ("d", q.PREF_SHADED_DEVIATION): 0.0005}
    untouched = Doc("C:\\m\\u.SLDPRT")
    with q.temporary_mesh_quality(untouched) as info:
        assert info == {"applied": False}


def _glb(path, gltf):
    data = json.dumps(gltf).encode()
    data += b" " * (-len(data) % 4)
    path.write_bytes(b"glTF" + struct.pack("<II", 2, 12 + 8 + len(data)) + struct.pack("<II", len(data), 0x4E4F534A) + data)


def test_glb_summary_counts_triangles_and_vertices(tmp_path):
    gltf = {"accessors": [{"count": 30}, {"count": 84}, {"count": 9}],
            "meshes": [{"primitives": [{"attributes": {"POSITION": 0}, "indices": 1}]},
                       {"primitives": [{"attributes": {"POSITION": 2}}, {"attributes": {"POSITION": 2}, "mode": 1}]}],
            "nodes": [{}, {}, {}]}
    path = tmp_path / "m.glb"
    _glb(path, gltf)
    assert q.glb_mesh_summary(str(path)) == {"triangles": 28 + 3, "vertices": 30 + 9, "meshes": 2, "primitives": 3, "nodes": 3}
    (tmp_path / "bad.glb").write_bytes(b"nope")
    with pytest.raises(ValueError):
        q.glb_mesh_summary(str(tmp_path / "bad.glb"))
