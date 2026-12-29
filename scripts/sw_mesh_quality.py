"""Mesh of tessellated exports (glTF/GLB): one shaded deviation for the document tree during an export, and a summary
of the written mesh (triangles, vertices) from accessor counts.

SOLIDWORKS tessellates each document with its own shaded image quality, so an assembly mixes coarse and fine
components (a revolved Ø70 body came out as a 30-gon, 0.19 mm off the circle).
"""
from __future__ import annotations

import json
import struct
from collections import Counter
from contextlib import contextmanager

PREF_SHADED_DEVIATION = 32     # swUserPreferenceDoubleValue_e.swImageQualityShadedDeviation (metres)
PREF_SHADED_QUALITY = 44       # swUserPreferenceIntegerValue_e.swImageQualityShaded
SHADED_CUSTOM = 3              # swImageQualityShaded_e.swShadedImageQualityCustom
NO_OPTION = 0                  # swUserPreferenceOption_e.swDetailingNoOptionSpecified
COARSEN_STEP = 1.25            # next value tried when SOLIDWORKS refuses a deviation as too fine


def _get(obj, name):
    """COM members without arguments arrive as properties or as methods depending on the binding: accept both
    (pywin32 may hand a property back as a callable object whose call fails with DISP_E_MEMBERNOTFOUND)."""
    member = getattr(obj, name)
    if not callable(member):
        return member
    try:
        return member()
    except Exception as exc:  # noqa: BLE001 - only the "member not found" case means "it was a property"
        if "-2147352573" in str(exc) or "Member not found" in str(exc):
            return member
        raise


def mesh_documents(model) -> tuple[list, int]:
    """The document itself and each distinct resolved component document; count of components without a document."""
    docs, seen, unresolved = [model], {id(model)}, 0
    get_components = getattr(model, "GetComponents", None)
    if callable(get_components) and int(_get(model, "GetType")) == 2:  # swDocASSEMBLY
        for component in get_components(False) or ():
            doc = _get(component, "GetModelDoc2")
            if doc is None:  # suppressed or lightweight: exported as it is
                unresolved += 1
                continue
            key = (_get(doc, "GetPathName") or "").casefold() or id(doc)
            if key in seen:
                continue
            seen.add(key)
            docs.append(doc)
    return docs, unresolved


def _apply_deviation(ext, deviation_m: float, current_m: float) -> float | None:
    """Set the finest deviation SOLIDWORKS accepts at or above the request (it refuses values below a size-dependent
    minimum by returning false); never coarser than the document already is. Returns the applied value or None."""
    value = deviation_m
    while value < current_m:
        if ext.SetUserPreferenceDouble(PREF_SHADED_DEVIATION, NO_OPTION, value):
            return float(ext.GetUserPreferenceDouble(PREF_SHADED_DEVIATION, NO_OPTION))
        value *= COARSEN_STEP
    return None


@contextmanager
def temporary_mesh_quality(model, deviation_mm: float | None = None):
    """Make the tessellation of the document tree at least as fine as deviation_mm for an export, then restore it.

    SOLIDWORKS 2026 SP4.1 (measured): the glTF exporter writes the current display tessellation, which follows the
    document's shaded image quality at once (Ø70 cylinder: 0.22 mm → 112 triangles, 0.1 mm → 168, 0.05 mm → 236). A
    deviation below a size-dependent minimum is refused, so the finest accepted value is used and reported. The
    preferences are restored exactly; inside an assembly the components may keep the finer display mesh until the
    documents are reopened (measured: 112 → 272 during, 256 after), which only makes later exports finer."""
    if deviation_mm is None:
        yield {"applied": False}
        return
    docs, unresolved = mesh_documents(model)
    saved, applied = [], []
    try:
        for doc in docs:
            ext = doc.Extension
            quality = ext.GetUserPreferenceInteger(PREF_SHADED_QUALITY, NO_OPTION)
            current = float(ext.GetUserPreferenceDouble(PREF_SHADED_DEVIATION, NO_OPTION))
            saved.append((ext, quality, current))
            ext.SetUserPreferenceInteger(PREF_SHADED_QUALITY, NO_OPTION, SHADED_CUSTOM)
            value = _apply_deviation(ext, float(deviation_mm) / 1000.0, current)
            applied.append(round((value if value is not None else current) * 1000.0, 4))
        yield {"applied": True, "requested_deviation_mm": deviation_mm, "documents": len(docs),
               "components_without_document": unresolved,
               "finest_applied_mm": min(applied) if applied else None,
               "coarsest_applied_mm": max(applied) if applied else None,
               "kept_original": sum(1 for (_e, _q, cur), a in zip(saved, applied) if abs(a - cur * 1000.0) < 1e-6)}
    finally:
        for ext, quality, deviation in reversed(saved):
            ext.SetUserPreferenceInteger(PREF_SHADED_QUALITY, NO_OPTION, SHADED_CUSTOM)
            ext.SetUserPreferenceDouble(PREF_SHADED_DEVIATION, NO_OPTION, deviation)
            ext.SetUserPreferenceInteger(PREF_SHADED_QUALITY, NO_OPTION, quality)


def glb_mesh_summary(path: str) -> dict:
    """Triangles, vertices, meshes and primitives of a .glb (from accessor counts; no buffer decoding).

    Triangles and vertices are those of the model as shown: a mesh that several nodes refer to counts once per node."""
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
    used = Counter(node["mesh"] for node in gltf.get("nodes", []) if "mesh" in node)
    for index, mesh in enumerate(gltf.get("meshes", [])):
        times = max(used[index], 1)
        for primitive in mesh.get("primitives", []):
            primitives += 1
            if primitive.get("mode", 4) != 4:  # only TRIANGLES count as triangles
                continue
            position = primitive.get("attributes", {}).get("POSITION")
            count = accessors[position]["count"] if position is not None else 0
            vertices += count * times
            if "indices" in primitive:
                count = accessors[primitive["indices"]]["count"]
            triangles += count // 3 * times
    return {"triangles": triangles, "vertices": vertices, "meshes": len(gltf.get("meshes", [])),
            "primitives": primitives, "nodes": len(gltf.get("nodes", []))}
