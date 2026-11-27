"""Summary of the mesh in a written glTF/GLB file (triangles, vertices), from accessor counts.

The glTF exporter of SOLIDWORKS 2026 writes the document's existing display tessellation. Measured on SP4.1: changing
the shaded deviation (document preference 32/44), redraw, rebuild, the STL export quality and save-close-reopen do not
change it, so there is no export option for the mesh yet; the counts make a coarse mesh visible to the caller.
"""
from __future__ import annotations

import json
import struct

def glb_mesh_summary(path: str) -> dict:
    """Triangles, vertices, meshes and primitives of a .glb (from accessor counts; no buffer decoding)."""
    with open(path, "rb") as handle:
        header = handle.read(12)
        if len(header) < 12 or header[:4] != b"glTF":
            raise ValueError(f"{path} is not a binary glTF file")
        length, kind = struct.unpack("<II", handle.read(8))
        if kind != 0x4E4F534A:  # "JSON"
            raise ValueError("first GLB chunk is not JSON")
        gltf = json.loads(handle.read(length))
    return gltf_mesh_summary(gltf)


def gltf_mesh_summary(gltf: dict) -> dict:
    accessors = gltf.get("accessors", [])
    triangles = vertices = primitives = 0
    for mesh in gltf.get("meshes", []):
        for primitive in mesh.get("primitives", []):
            primitives += 1
            if primitive.get("mode", 4) != 4:  # only TRIANGLES count as triangles
                continue
            position = primitive.get("attributes", {}).get("POSITION")
            count = accessors[position]["count"] if position is not None else 0
            vertices += count
            if "indices" in primitive:
                triangles += accessors[primitive["indices"]]["count"] // 3
            else:
                triangles += count // 3
    return {"triangles": triangles, "vertices": vertices, "meshes": len(gltf.get("meshes", [])),
            "primitives": primitives, "nodes": len(gltf.get("nodes", []))}
