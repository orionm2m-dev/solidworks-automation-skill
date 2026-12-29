"""Write repeated parts of a .glb once: SOLIDWORKS stores the same mesh again for every copy of a component.

The copies are equal byte for byte (vertices in the part's own coordinates, the place is in the node), so nothing is
resampled or rounded: equal buffer views, accessors, materials and meshes are merged and the nodes point to one mesh.

    python sw_gltf_share.py cabinet.glb [small.glb]
"""

from __future__ import annotations

import hashlib
import json
import os
import struct
import sys

GLB_JSON, GLB_BIN = 0x4E4F534A, 0x004E4942


def read_glb(path: str) -> tuple[dict, bytes]:
    with open(path, "rb") as handle:
        data = handle.read()
    if len(data) < 20 or data[:4] != b"glTF":
        raise ValueError(f"{path} is not a binary glTF file")
    chunks, at = {}, 12
    while at + 8 <= len(data):
        length, kind = struct.unpack_from("<II", data, at)
        chunks.setdefault(kind, data[at + 8:at + 8 + length])
        at += 8 + length
    if GLB_JSON not in chunks:
        raise ValueError("the .glb has no JSON chunk")
    return json.loads(chunks[GLB_JSON]), chunks.get(GLB_BIN, b"")


def write_glb(path: str, gltf: dict, binary: bytes) -> None:
    text = json.dumps(gltf, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    text += b" " * (-len(text) % 4)
    binary += b"\0" * (-len(binary) % 4)
    temporary = f"{path}.part"
    with open(temporary, "wb") as handle:
        handle.write(struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(text) + 8 + len(binary)))
        handle.write(struct.pack("<II", len(text), GLB_JSON) + text)
        handle.write(struct.pack("<II", len(binary), GLB_BIN) + binary)
    os.replace(temporary, path)


def _why_not(gltf: dict) -> str | None:
    """A reason to leave the file alone: something in it refers to buffers in a way this module does not rewrite."""
    if len(gltf.get("buffers", [])) != 1 or "uri" in gltf["buffers"][0]:
        return "the file does not keep its data in one embedded buffer"
    for name in ("animations", "skins"):
        if gltf.get(name):
            return f"the file has {name}"
    if any("sparse" in a or "bufferView" not in a for a in gltf.get("accessors", [])):
        return "the file has sparse or empty accessors"
    if any("extensions" in v for v in gltf.get("bufferViews", [])):
        return "the file has compressed buffer views"
    if any("extensions" in p or "targets" in p for m in gltf.get("meshes", []) for p in m.get("primitives", [])):
        return "the file has compressed primitives or morph targets"
    return None


def _merge(rows: list, key=lambda row: json.dumps(row, sort_keys=True)) -> tuple[list, list[int]]:
    """Equal rows once, in the order they first appear, and the new index of every old one."""
    kept, index, seen = [], [], {}
    for row in rows:
        k = key(row)
        if k not in seen:
            seen[k] = len(kept)
            kept.append(row)
        index.append(seen[k])
    return kept, index


def share_repeated(gltf: dict, binary: bytes) -> tuple[dict, bytes]:
    gltf = json.loads(json.dumps(gltf))

    def content(view: dict) -> str:
        start = view.get("byteOffset", 0)
        rest = {k: v for k, v in view.items() if k not in ("byteOffset", "name")}
        return json.dumps(rest, sort_keys=True) + hashlib.sha256(binary[start:start + view["byteLength"]]).hexdigest()

    views, view_index = _merge(gltf["bufferViews"], content)
    packed = bytearray()
    for view in views:
        start = view.get("byteOffset", 0)
        data = binary[start:start + view["byteLength"]]
        packed += b"\0" * (-len(packed) % 4)
        view["byteOffset"] = len(packed)
        packed += data
    gltf["bufferViews"], gltf["buffers"][0]["byteLength"] = views, len(packed)

    for row in gltf.get("accessors", []) + [i for i in gltf.get("images", []) if "bufferView" in i]:
        row["bufferView"] = view_index[row["bufferView"]]
    gltf["accessors"], accessor_index = _merge(gltf.get("accessors", []))
    if gltf.get("materials"):
        gltf["materials"], material_index = _merge(gltf["materials"])
    for mesh in gltf.get("meshes", []):
        for primitive in mesh["primitives"]:
            primitive["attributes"] = {k: accessor_index[v] for k, v in primitive["attributes"].items()}
            if "indices" in primitive:
                primitive["indices"] = accessor_index[primitive["indices"]]
            if "material" in primitive:
                primitive["material"] = material_index[primitive["material"]]
    gltf["meshes"], mesh_index = _merge(gltf.get("meshes", []))
    for node in gltf.get("nodes", []):
        if "mesh" in node:
            node["mesh"] = mesh_index[node["mesh"]]
    return gltf, bytes(packed)


def share_repeated_meshes(path: str, output: str | None = None) -> dict:
    """Rewrite the .glb with every repeated mesh stored once; the file stays as it is when there is nothing to gain."""
    gltf, binary = read_glb(path)
    before = os.path.getsize(path)
    result = {"bytes_before": before, "bytes_after": before, "meshes_before": len(gltf.get("meshes", []))}
    reason = _why_not(gltf)
    if reason is None:
        shared, packed = share_repeated(gltf, binary)
        if len(packed) < len(binary) or output:
            write_glb(output or path, shared, packed)
            result["bytes_after"] = os.path.getsize(output or path)
        result["meshes_after"] = len(shared.get("meshes", []))
        return result
    return {**result, "meshes_after": result["meshes_before"], "not_shared": reason}


if __name__ == "__main__":
    print(json.dumps(share_repeated_meshes(*sys.argv[1:3])))
