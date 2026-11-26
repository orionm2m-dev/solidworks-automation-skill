"""Mesh quality for glTF/GLB exports: applied to every document of an assembly, restored afterwards, file summary."""
import json
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import sw_mesh_quality as q  # noqa: E402


class Ext:
    def __init__(self, deviation=0.0002, quality=2, optimize=False):
        self.values = {("i", q.PREF_SHADED_QUALITY): quality, ("d", q.PREF_SHADED_DEVIATION): deviation,
                       ("t", q.PREF_OPTIMIZE_EDGE_LENGTH): optimize}
        self.calls = []

    def GetUserPreferenceInteger(self, pref, opt):
        return self.values[("i", pref)]

    def GetUserPreferenceDouble(self, pref, opt):
        return self.values[("d", pref)]

    def GetUserPreferenceToggle(self, pref, opt):
        return self.values[("t", pref)]

    def SetUserPreferenceInteger(self, pref, opt, value):
        self.calls.append(("i", pref, value)); self.values[("i", pref)] = value; return True

    def SetUserPreferenceDouble(self, pref, opt, value):
        self.calls.append(("d", pref, value)); self.values[("d", pref)] = value; return True

    def SetUserPreferenceToggle(self, pref, opt, value):
        self.calls.append(("t", pref, value)); self.values[("t", pref)] = value; return True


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
    def __init__(self, doc):
        self.doc = doc

    def GetModelDoc2(self):
        return self.doc


def test_assembly_documents_get_one_deviation_and_get_their_own_back():
    body = Doc("C:\\m\\body.SLDPRT", deviation=0.00019, quality=2)
    lens = Doc("C:\\m\\lens.SLDPRT", deviation=0.00002, quality=3, optimize=True)
    asm = Doc("C:\\m\\a.SLDASM", kind=2, components=[Comp(body), Comp(body), Comp(lens), Comp(None)])
    with q.temporary_mesh_quality(asm, deviation_mm=0.01) as info:
        assert info["documents"] == 3 and info["components_without_document"] == 1
        for doc in (asm, body, lens):
            assert doc.Extension.values[("d", q.PREF_SHADED_DEVIATION)] == pytest.approx(0.00001)
            assert doc.Extension.values[("i", q.PREF_SHADED_QUALITY)] == q.SHADED_CUSTOM
    assert body.Extension.values[("d", q.PREF_SHADED_DEVIATION)] == 0.00019
    assert body.Extension.values[("i", q.PREF_SHADED_QUALITY)] == 2
    assert lens.Extension.values[("d", q.PREF_SHADED_DEVIATION)] == 0.00002
    assert lens.Extension.values[("t", q.PREF_OPTIMIZE_EDGE_LENGTH)] is True


def test_restored_even_when_the_export_fails_and_untouched_without_options():
    part = Doc("C:\\m\\p.SLDPRT", deviation=0.0005)
    with pytest.raises(RuntimeError):
        with q.temporary_mesh_quality(part, deviation_mm=0.02, optimize_edge_length=True):
            raise RuntimeError("SaveAs failed")
    assert part.Extension.values[("d", q.PREF_SHADED_DEVIATION)] == 0.0005
    assert part.Extension.values[("t", q.PREF_OPTIMIZE_EDGE_LENGTH)] is False
    untouched = Doc("C:\\m\\u.SLDPRT")
    with q.temporary_mesh_quality(untouched) as info:
        assert info == {"applied": False}
    assert untouched.Extension.calls == []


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
