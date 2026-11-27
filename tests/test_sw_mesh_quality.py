"""Mesh summary of a written GLB file."""
import json
import struct
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import sw_mesh_quality as q  # noqa: E402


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
