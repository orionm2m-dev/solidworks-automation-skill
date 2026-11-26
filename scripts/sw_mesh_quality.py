"""Mesh quality of tessellated exports (glTF/GLB) and a summary of the written mesh.

SOLIDWORKS tessellates each document with its own shaded image quality, so an assembly mixes coarse and fine
components (a revolved Ø70 body came out as a 30-gon, 0.19 mm off the circle). ``temporary_mesh_quality`` sets one
deviation for the assembly and every resolved component document for the duration of an export and puts the previous
values back afterwards. ``glb_mesh_summary`` counts triangles and vertices in the written file.
"""
from __future__ import annotations

import json
import struct
from contextlib import contextmanager

PREF_SHADED_DEVIATION = 32     # swUserPreferenceDoubleValue_e.swImageQualityShadedDeviation (metres)
PREF_SHADED_QUALITY = 44       # swUserPreferenceIntegerValue_e.swImageQualityShaded
PREF_OPTIMIZE_EDGE_LENGTH = 210  # swUserPreferenceToggle_e.swImageQualityUseHighQualityEdgeSize
SHADED_CUSTOM = 3              # swImageQualityShaded_e.swShadedImageQualityCustom
NO_OPTION = 0                  # swUserPreferenceOption_e.swDetailingNoOptionSpecified


def mesh_documents(model) -> tuple[list, int]:
    """The document itself and each distinct resolved component document; count of components without a document."""
    docs, seen, unresolved = [model], {id(model)}, 0
    get_components = getattr(model, "GetComponents", None)
    if callable(get_components) and int(model.GetType()) == 2:  # swDocASSEMBLY
        for component in get_components(False) or ():
            doc = component.GetModelDoc2()
            if doc is None:  # suppressed or lightweight: tessellated as it is
                unresolved += 1
                continue
            key = (doc.GetPathName() or "").casefold() or id(doc)
            if key in seen:
                continue
            seen.add(key)
            docs.append(doc)
    return docs, unresolved


@contextmanager
def temporary_mesh_quality(model, deviation_mm: float | None = None, optimize_edge_length: bool | None = None):
    """Apply one shaded deviation (mm) and edge-length option to the document tree, restore the old values after."""
    if deviation_mm is None and optimize_edge_length is None:
        yield {"applied": False}
        return
    docs, unresolved = mesh_documents(model)
    saved = []
    try:
        for doc in docs:
            ext = doc.Extension
            saved.append((ext, ext.GetUserPreferenceInteger(PREF_SHADED_QUALITY, NO_OPTION),
                          ext.GetUserPreferenceDouble(PREF_SHADED_DEVIATION, NO_OPTION),
                          ext.GetUserPreferenceToggle(PREF_OPTIMIZE_EDGE_LENGTH, NO_OPTION)))
            if deviation_mm is not None:
                ext.SetUserPreferenceInteger(PREF_SHADED_QUALITY, NO_OPTION, SHADED_CUSTOM)
                ext.SetUserPreferenceDouble(PREF_SHADED_DEVIATION, NO_OPTION, float(deviation_mm) / 1000.0)
            if optimize_edge_length is not None:
                ext.SetUserPreferenceToggle(PREF_OPTIMIZE_EDGE_LENGTH, NO_OPTION, bool(optimize_edge_length))
        yield {"applied": True, "documents": len(docs), "components_without_document": unresolved,
               "deviation_mm": deviation_mm, "optimize_edge_length": optimize_edge_length,
               "previous_deviation_mm": round(saved[0][2] * 1000.0, 6) if saved else None}
    finally:
        for ext, quality, deviation, optimize in reversed(saved):
            ext.SetUserPreferenceInteger(PREF_SHADED_QUALITY, NO_OPTION, quality)
            ext.SetUserPreferenceDouble(PREF_SHADED_DEVIATION, NO_OPTION, deviation)
            ext.SetUserPreferenceToggle(PREF_OPTIMIZE_EDGE_LENGTH, NO_OPTION, optimize)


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
