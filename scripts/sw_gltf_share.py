"""Write repeated parts of a .glb once: SOLIDWORKS stores the same mesh again for every copy of a component.

The copies are equal byte for byte (vertices in the part's own coordinates, the place is in the node), so nothing is
resampled or rounded: equal buffer views, accessors, pictures, materials and meshes are merged and the nodes point to
one mesh. A file with anything this module does not know how to renumber is left alone.

    python sw_gltf_share.py cabinet.glb [small.glb]
"""

from __future__ import annotations

import contextlib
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
    if struct.unpack_from("<I", data, 8)[0] != len(data):
        raise ValueError(f"{path} is incomplete: its header gives another length")
    chunks, at = [], 12
    while at + 8 <= len(data):
        length, kind = struct.unpack_from("<II", data, at)
        chunks.append((kind, data[at + 8:at + 8 + length]))
        at += 8 + length
    if at != len(data) or [kind for kind, _data in chunks] not in ([GLB_JSON], [GLB_JSON, GLB_BIN]):
        raise ValueError(f"{path} is damaged or has chunks other than JSON and BIN")
    return json.loads(chunks[0][1]), chunks[1][1] if len(chunks) > 1 else b""


def write_glb(path: str, gltf: dict, binary: bytes) -> None:
    text = json.dumps(gltf, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    text += b" " * (-len(text) % 4)
    binary += b"\0" * (-len(binary) % 4)
    temporary = f"{path}.part"
    try:
        with open(temporary, "wb") as handle:
            handle.write(struct.pack("<4sII", b"glTF", 2, 12 + 8 + len(text) + 8 + len(binary)))
            handle.write(struct.pack("<II", len(text), GLB_JSON) + text)
            handle.write(struct.pack("<II", len(binary), GLB_BIN) + binary)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(temporary)
        raise


def _extensions(value) -> set[str]:
    """Names of all extensions used anywhere in the file."""
    if isinstance(value, list):
        return set().union(*map(_extensions, value))
    if not isinstance(value, dict):
        return set()
    return set(value.get("extensions", {})).union(*map(_extensions, value.values()))


def _known(extension: str) -> bool:
    """Extensions that refer to nothing but textures, by a "...Texture" key as the core materials do."""
    return extension in ("KHR_texture_transform", "KHR_lights_punctual") or (
        extension.startswith("KHR_materials_") and extension != "KHR_materials_variants")


def _why_not(gltf: dict, binary: bytes) -> str | None:
    """A reason to leave the file alone: something in it refers to data in a way this module does not rewrite."""
    if not all(gltf.get(name) for name in ("bufferViews", "accessors", "meshes")):
        return "the file has no meshes"
    if len(gltf.get("buffers", [])) != 1 or "uri" in gltf["buffers"][0]:
        return "the file does not keep its data in one embedded buffer"
    if any(v.get("byteOffset", 0) + v["byteLength"] > len(binary) for v in gltf["bufferViews"]):
        return "the file is damaged: some of its data is missing"
    for name in ("animations", "skins"):
        if gltf.get(name):
            return f"the file has {name}"
    if any("sparse" in a or "bufferView" not in a for a in gltf["accessors"]):
        return "the file has sparse or empty accessors"
    if any("extensions" in p or "targets" in p for m in gltf["meshes"] for p in m["primitives"]):
        return "the file has compressed primitives or morph targets"
    unknown = sorted(e for e in _extensions(gltf) if not _known(e))
    return f"the file uses {', '.join(unknown)}" if unknown else None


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


def _without(row: dict, *names: str) -> str:
    return json.dumps({k: v for k, v in row.items() if k not in names}, sort_keys=True)


def _renumber_textures(value, index: list[int]) -> None:
    for key, item in value.items():
        if isinstance(item, dict):
            if key.endswith("Texture") and "index" in item:
                item["index"] = index[item["index"]]
            _renumber_textures(item, index)


def share_repeated(gltf: dict, binary: bytes) -> tuple[dict, bytes]:
    gltf = json.loads(json.dumps(gltf))

    def data(view: dict) -> bytes:
        start = view.get("byteOffset", 0)
        return binary[start:start + view["byteLength"]]

    def merge(name: str, *key) -> list[int]:
        if not gltf.get(name):
            return []
        gltf[name], index = _merge(gltf[name], *key)
        return index

    # Views are equal only together with the accessors on them: two different vertex accessors may not end up on one
    # view that had one before (without a byteStride such a file is invalid).
    users = [[] for _view in gltf["bufferViews"]]
    for accessor in gltf["accessors"]:
        users[accessor["bufferView"]].append(_without(accessor, "name", "bufferView"))
    for view, on_it in zip(gltf["bufferViews"], users):
        view["key"] = [_without(view, "name", "byteOffset"), sorted(on_it), hashlib.sha256(data(view)).hexdigest()]
    view_index = merge("bufferViews", lambda view: json.dumps(view["key"]))
    packed = bytearray()
    for view in gltf["bufferViews"]:
        del view["key"]
        content = data(view)
        packed += b"\0" * (-len(packed) % 4)
        view["byteOffset"] = len(packed)
        packed += content
    gltf["buffers"][0]["byteLength"] = len(packed)

    for row in gltf["accessors"] + [i for i in gltf.get("images", []) if "bufferView" in i]:
        row["bufferView"] = view_index[row["bufferView"]]
    accessor_index, image_index, sampler_index = merge("accessors", lambda a: _without(a, "name")), merge("images"), merge("samplers")
    for texture in gltf.get("textures", []):
        for name, index in (("source", image_index), ("sampler", sampler_index)):
            if name in texture:
                texture[name] = index[texture[name]]
    texture_index = merge("textures")
    for material in gltf.get("materials", []):
        _renumber_textures(material, texture_index)
    material_index = merge("materials")
    for mesh in gltf["meshes"]:
        for primitive in mesh["primitives"]:
            primitive["attributes"] = {k: accessor_index[v] for k, v in primitive["attributes"].items()}
            if "indices" in primitive:
                primitive["indices"] = accessor_index[primitive["indices"]]
            if "material" in primitive:
                primitive["material"] = material_index[primitive["material"]]
    mesh_index = merge("meshes")
    for node in gltf.get("nodes", []):
        if "mesh" in node:
            node["mesh"] = mesh_index[node["mesh"]]
    return gltf, bytes(packed)


def share_repeated_meshes(path: str, output: str | None = None) -> dict:
    """Rewrite the .glb with every repeated mesh stored once; the file stays as it is when nothing in it is repeated."""
    gltf, binary = read_glb(path)
    before, meshes = os.path.getsize(path), len(gltf.get("meshes", []))
    result = {"bytes_before": before, "bytes_after": before, "meshes_before": meshes, "meshes_after": meshes}
    reason = _why_not(gltf, binary)
    if reason is not None:
        return {**result, "not_shared": reason}
    shared, packed = share_repeated(gltf, binary)
    if output or any(len(shared[name]) < len(gltf[name]) for name in shared if isinstance(shared[name], list)):
        write_glb(output or path, shared, packed)
        result.update(bytes_after=os.path.getsize(output or path), meshes_after=len(shared["meshes"]))
    return result


if __name__ == "__main__":
    print(json.dumps(share_repeated_meshes(*sys.argv[1:3])))
