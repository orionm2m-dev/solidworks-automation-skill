"""Repeated parts of a .glb stored once: nothing changes for a node, files this module cannot rewrite stay as they are."""
import importlib.util
import json
import struct
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from scripts import sw_gltf_share as share
from scripts.sw_mesh_quality import glb_mesh_summary

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("sw_server_gltf_share", ROOT / "mcp-server" / "server.py")
server = importlib.util.module_from_spec(spec)
sys.modules[spec.name] = server
spec.loader.exec_module(server)


def glb(path, parts):
    """The layout SOLIDWORKS writes: own views, accessors and materials for every component. parts: (points, color)."""
    gltf = {"asset": {"version": "2.0"}, "scene": 0, "scenes": [{"nodes": [0]}], "bufferViews": [], "accessors": [],
            "materials": [], "meshes": [], "nodes": [{"name": "asm", "children": list(range(1, len(parts) + 1))}]}
    binary = b""
    for number, (points, color) in enumerate(parts, 1):
        for data, view, accessor in (
                (struct.pack(f"<{len(points)}I", *range(len(points))), {"target": 34963}, {"componentType": 5125, "type": "SCALAR", "count": len(points)}),
                (b"".join(struct.pack("<3f", *p) for p in points), {"target": 34962}, {"componentType": 5126, "type": "VEC3", "count": len(points)})):
            gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(data), **view})
            gltf["accessors"].append({"bufferView": len(gltf["bufferViews"]) - 1, "byteOffset": 0, **accessor})
            binary += data
        last = len(gltf["accessors"]) - 1
        gltf["materials"].append({"pbrMetallicRoughness": {"baseColorFactor": color}})
        gltf["meshes"].append({"primitives": [{"attributes": {"POSITION": last}, "indices": last - 1, "material": number - 1}]})
        gltf["nodes"].append({"name": f"part-{number}", "translation": [number, 0, 0], "mesh": number - 1})
    gltf["buffers"] = [{"byteLength": len(binary)}]
    share.write_glb(str(path), gltf, binary)
    return str(path)


def seen(path):
    """What a viewer gets for every node: its own fields, then bytes and material of every primitive."""
    gltf, binary = share.read_glb(path)

    def data(number):
        accessor = gltf["accessors"][number]
        view = gltf["bufferViews"][accessor["bufferView"]]
        size = {"SCALAR": 4, "VEC3": 12}[accessor["type"]] * accessor["count"]
        start = view["byteOffset"] + accessor["byteOffset"]
        return {k: v for k, v in accessor.items() if k != "bufferView"}, binary[start:start + size]

    return [({k: v for k, v in node.items() if k != "mesh"},
             [(data(p["attributes"]["POSITION"]), data(p["indices"]), gltf["materials"][p["material"]])
              for p in (gltf["meshes"][node["mesh"]]["primitives"] if "mesh" in node else [])])
            for node in gltf["nodes"]]


A = [(0.0, 0.0, 0.0), (1.0, 0.0, 0.0), (0.0, 1.0, 0.0)] * 20
B = [(0.0, 0.0, 0.0), (2.0, 0.0, 0.0), (0.0, 2.0, 0.0)] * 20
RED, BLUE = [1, 0, 0, 1], [0, 0, 1, 1]


def test_copies_are_stored_once_and_every_node_stays_the_same(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED), (B, RED), (A, RED), (A, RED)])
    before, shown = seen(path), glb_mesh_summary(path)
    result = share.share_repeated_meshes(path)
    assert result["meshes_before"] == 4 and result["meshes_after"] == 2 and "not_shared" not in result
    assert result["bytes_after"] == Path(path).stat().st_size < result["bytes_before"]
    assert seen(path) == before
    after = glb_mesh_summary(path)
    assert (after["triangles"], after["vertices"], after["meshes"]) == (shown["triangles"], shown["vertices"], 2)
    assert not list(tmp_path.glob("*.part"))


def test_a_copy_of_another_colour_keeps_its_colour_and_shares_the_vertices(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED), (A, BLUE)])
    before = seen(path)
    result = share.share_repeated_meshes(path)
    assert result["meshes_after"] == 2 and result["bytes_after"] < result["bytes_before"] and seen(path) == before
    assert len(share.read_glb(path)[0]["bufferViews"]) == 2


def test_nothing_repeated_leaves_the_file_untouched(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED)])
    with patch.object(share, "write_glb", side_effect=AssertionError("rewritten")):
        result = share.share_repeated_meshes(path)
    assert result["meshes_after"] == 1 and result["bytes_after"] == Path(path).stat().st_size


def test_vertices_that_differ_in_the_last_bit_are_not_merged(tmp_path):
    near = [(x, y, 1e-7) for x, y, _z in A]
    path = glb(tmp_path / "a.glb", [(A, RED), (near, RED)])
    before = seen(path)
    assert share.share_repeated_meshes(path)["meshes_after"] == 2 and seen(path) == before


@pytest.mark.parametrize("change", [
    {"animations": [{}]}, {"skins": [{}]}, {"buffers": [{"byteLength": 4, "uri": "a.bin"}]}, {"buffers": []},
    {"accessors": [{"sparse": {}, "bufferView": 0}]}, {"accessors": [{"count": 1}]},
    {"bufferViews": [{"byteLength": 4, "extensions": {"EXT_meshopt_compression": {}}}]},
    {"bufferViews": []}, {"accessors": []}, {"meshes": []}, {"bufferViews": [{"byteOffset": 4, "byteLength": 10 ** 6}]},
    {"nodes": [{"mesh": 0, "extensions": {"EXT_mesh_gpu_instancing": {"attributes": {"TRANSLATION": 3}}}}]},
    {"materials": [{"extensions": {"MSFT_lod": {"ids": [1]}}}, {}]}, {"extensions": {"EXT_structural_metadata": {}}},
    {"extensions": {"KHR_materials_variants": {"variants": []}}},
    {"meshes": [{"primitives": [{"attributes": {}, "extensions": {"KHR_draco_mesh_compression": {}}}]}]},
    {"meshes": [{"primitives": [{"attributes": {}, "targets": [{}]}]}]}])
def test_files_it_cannot_rewrite_stay_as_they_are(tmp_path, change):
    path = glb(tmp_path / "a.glb", [(A, RED), (A, RED)])
    gltf, binary = share.read_glb(path)
    share.write_glb(path, {**gltf, **change}, binary)
    data = Path(path).read_bytes()
    result = share.share_repeated_meshes(path)
    assert result["not_shared"] and result["bytes_after"] == len(data) and Path(path).read_bytes() == data


def test_pictures_of_materials_follow_their_buffer_view(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED), (A, RED)])
    gltf, binary = share.read_glb(path)
    gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(binary), "byteLength": 8})
    gltf["images"], gltf["buffers"][0]["byteLength"] = [{"bufferView": len(gltf["bufferViews"]) - 1, "mimeType": "image/png"}], len(binary) + 8
    share.write_glb(path, gltf, binary + b"\x89PNG....")
    share.share_repeated_meshes(path)
    gltf, binary = share.read_glb(path)
    view = gltf["bufferViews"][gltf["images"][0]["bufferView"]]
    assert binary[view["byteOffset"]:view["byteOffset"] + 8] == b"\x89PNG...."


def test_a_failed_write_keeps_the_original(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED), (A, RED)])
    data = Path(path).read_bytes()
    with patch.object(share.os, "replace", side_effect=OSError("disk full")), pytest.raises(OSError):
        share.share_repeated_meshes(path)
    assert Path(path).read_bytes() == data and [p.name for p in tmp_path.iterdir()] == ["a.glb"]


def _chunk(data):
    return data + struct.pack("<II", 8, 0x54584554) + b"metadata"


@pytest.mark.parametrize("change", [lambda data: data[:-100], _chunk, lambda data: b"PK" + data[2:]])
def test_a_cut_file_or_one_with_foreign_chunks_is_refused(tmp_path, change):
    path = Path(glb(tmp_path / "a.glb", [(A, RED), (A, RED)]))
    data = change(path.read_bytes())
    path.write_bytes(data)
    with pytest.raises(ValueError):
        share.share_repeated_meshes(str(path))
    path.write_bytes(data[:8] + struct.pack("<I", len(data)) + data[12:])  # a right length in the header does not help
    with pytest.raises(ValueError):
        share.share_repeated_meshes(str(path))
    assert path.read_bytes()[12:] == data[12:]


def test_names_of_accessors_do_not_matter_other_differences_keep_the_view_apart(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED), (A, RED), (A, RED)])
    gltf, binary = share.read_glb(path)
    for number, accessor in enumerate(gltf["accessors"]):
        accessor["name"] = f"acc{number}"
    gltf["accessors"][5]["max"] = [9, 9, 9]
    share.write_glb(path, gltf, binary)
    before = [[p[2] for p in parts] for _node, parts in seen(path)]
    assert share.share_repeated_meshes(path)["meshes_after"] == 2
    gltf, _binary = share.read_glb(path)
    vertices = [a["bufferView"] for a in gltf["accessors"] if a["type"] == "VEC3"]
    assert len(vertices) == 2 and len(set(vertices)) == 2  # no view without a byteStride carries two vertex accessors
    assert [[p[2] for p in parts] for _node, parts in seen(path)] == before


def test_equal_meshes_over_the_same_data_become_one_and_the_answer_matches_the_file(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED)])
    gltf, binary = share.read_glb(path)
    gltf["meshes"].append(gltf["meshes"][0])
    gltf["nodes"].append({"name": "part-2", "mesh": 1})
    share.write_glb(path, gltf, binary)
    before = seen(path)
    assert share.share_repeated_meshes(path)["meshes_after"] == 1 == glb_mesh_summary(path)["meshes"]
    assert seen(path) == before


def test_textured_copies_share_the_picture_the_material_and_the_mesh(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED), (A, RED), (A, RED)])
    gltf, binary = share.read_glb(path)
    pictures = [b"\x89PNG-one", b"\x89PNG-one", b"\x89PNG-two"]
    gltf["images"], gltf["textures"], gltf["samplers"] = [], [], []
    for number, picture in enumerate(pictures):
        gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(picture)})
        binary += picture + b"\0" * (-len(picture) % 4)
        gltf["images"].append({"bufferView": len(gltf["bufferViews"]) - 1, "mimeType": "image/png"})
        gltf["samplers"].append({"wrapS": 10497})
        gltf["textures"].append({"source": number, "sampler": number})
        gltf["materials"][number] = {"pbrMetallicRoughness": {"baseColorTexture": {"index": number}}, "extensions": {
            "KHR_materials_clearcoat": {"clearcoatTexture": {"index": number}}}}
    gltf["buffers"][0]["byteLength"] = len(binary)
    share.write_glb(path, gltf, binary)
    assert share.share_repeated_meshes(path)["meshes_after"] == 2
    gltf, binary = share.read_glb(path)

    def picture(node, find):
        material = gltf["materials"][gltf["meshes"][node["mesh"]]["primitives"][0]["material"]]
        view = gltf["bufferViews"][gltf["images"][gltf["textures"][find(material)["index"]]["source"]]["bufferView"]]
        return binary[view["byteOffset"]:view["byteOffset"] + view["byteLength"]]

    parts = [n for n in gltf["nodes"] if "mesh" in n]
    assert [picture(n, lambda m: m["pbrMetallicRoughness"]["baseColorTexture"]) for n in parts] == pictures
    assert [picture(n, lambda m: m["extensions"]["KHR_materials_clearcoat"]["clearcoatTexture"]) for n in parts] == pictures
    assert len(gltf["images"]) == len(gltf["textures"]) == 2 and len(gltf["samplers"]) == 1


def corners(path):
    """What every node draws: position, normal and the like of each corner of each triangle, in order."""
    gltf, binary = share.read_glb(path)

    def column(number):
        accessor = gltf["accessors"][number]
        view = gltf["bufferViews"][accessor["bufferView"]]
        size = {5123: 2, 5125: 4, 5126: 4}[accessor["componentType"]] * {"SCALAR": 1, "VEC2": 2, "VEC3": 3}[accessor["type"]]
        step, start = view.get("byteStride", size), view.get("byteOffset", 0) + accessor.get("byteOffset", 0)
        return [binary[at:at + size] for at in range(start, start + step * accessor["count"], step)]

    drawn = []
    for node in gltf["nodes"]:
        rows = []
        for p in gltf["meshes"][node["mesh"]]["primitives"] if "mesh" in node else []:
            order = [int.from_bytes(n, "little") for n in column(p["indices"])]
            rows.append([gltf["materials"][p["material"]]] + [
                (name, [column(p["attributes"][name])[n] for n in order]) for name in sorted(p["attributes"])])
        drawn.append(({k: v for k, v in node.items() if k != "mesh"}, rows))
    return drawn


def test_compact_stores_equal_vertices_once_and_keeps_every_corner(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED), (B, BLUE), (A, RED)])
    before, small = corners(path), str(tmp_path / "small.glb")
    share.share_repeated_meshes(path, str(tmp_path / "plain.glb"))
    result = share.share_repeated_meshes(path, small, compact=True)
    assert result["bytes_after"] < (tmp_path / "plain.glb").stat().st_size and corners(small) == before
    gltf, _binary = share.read_glb(small)
    assert {a["count"] for a in gltf["accessors"] if a["type"] == "VEC3"} == {3}
    assert {a["componentType"] for a in gltf["accessors"] if a["type"] == "SCALAR"} == {5123}
    assert glb_mesh_summary(small)["triangles"] == glb_mesh_summary(path)["triangles"]


def test_compact_keeps_vertices_apart_that_differ_in_a_normal_only(tmp_path):
    path = glb(tmp_path / "a.glb", [(A, RED)])
    gltf, binary = share.read_glb(path)
    normals = b"".join(struct.pack("<3f", 0, 0, 1 if n < 30 else -1) for n in range(60))
    gltf["bufferViews"].append({"buffer": 0, "byteOffset": len(binary), "byteLength": len(normals), "target": 34962})
    gltf["accessors"].append({"bufferView": 2, "componentType": 5126, "type": "VEC3", "count": 60})
    gltf["meshes"][0]["primitives"][0]["attributes"]["NORMAL"] = 2
    gltf["buffers"][0]["byteLength"] += len(normals)
    share.write_glb(path, gltf, binary + normals)
    before = corners(path)
    share.share_repeated_meshes(path, compact=True)
    assert corners(path) == before and {a["count"] for a in share.read_glb(path)[0]["accessors"] if a["type"] == "VEC3"} == {6}


def test_compact_keeps_four_byte_indices_for_many_vertices(tmp_path):
    points = [(float(n), 0.0, 0.0) for n in range(65537)]
    path = glb(tmp_path / "a.glb", [(points, RED), (points[:65535], RED)])
    share.share_repeated_meshes(path, compact=True)
    gltf, _binary = share.read_glb(path)
    kinds = {a["count"]: a["componentType"] for a in gltf["accessors"] if a["type"] == "SCALAR"}
    assert kinds == {65537: 5125, 65535: 5123}


def test_compact_never_makes_the_file_larger(tmp_path):
    points = [(float(n), 0.0, 0.0) for n in range(3)]
    path, plain = glb(tmp_path / "a.glb", [(points, RED)]), str(tmp_path / "plain.glb")
    share.share_repeated_meshes(path, plain)
    assert share.share_repeated_meshes(path, compact=True)["bytes_after"] <= Path(plain).stat().st_size


def export(tmp_path, monkeypatch, **options):
    path = tmp_path / "a.glb"
    monkeypatch.setattr(server, "_run_locked", lambda op, fmt, **kwargs: server._result(op(), fmt))
    monkeypatch.setattr(server, "_active_model_required", lambda params: (None, object()))
    monkeypatch.setattr(server, "_model_summary", lambda model: {})
    monkeypatch.setattr(server, "export_to_gltf", lambda model, target: bool(glb(path, [(A, RED), (A, RED), (B, RED)])), raising=False)
    params = server.SolidWorksExportInput(output_path=str(path), **{"export_format": "glb", **options})
    return json.loads(server.solidworks_export_active(params)), path


def test_the_tool_shares_only_when_asked(tmp_path, monkeypatch):
    plain, path = export(tmp_path, monkeypatch)
    assert plain["status"] == "ok" and "shared_meshes" not in plain and plain["mesh"]["meshes"] == 3
    size = path.stat().st_size
    result, path = export(tmp_path, monkeypatch, share_repeated_meshes=True)
    assert result["status"] == "ok" and result["mesh"]["triangles"] == plain["mesh"]["triangles"] and result["mesh"]["meshes"] == 2
    assert result["shared_meshes"]["bytes_after"] == path.stat().st_size < size


def test_the_tool_keeps_the_export_when_sharing_fails(tmp_path, monkeypatch):
    with patch.object(share, "share_repeated_meshes", side_effect=OSError("disk full")):
        result, path = export(tmp_path, monkeypatch, share_repeated_meshes=True)
    assert result["status"] == "ok" and "disk full" in result["shared_meshes"]["error"] and glb_mesh_summary(str(path))["meshes"] == 3


def test_the_tool_does_not_deny_a_finished_sharing_when_the_file_cannot_be_read_again(tmp_path, monkeypatch):
    from scripts import sw_mesh_quality

    real, calls = sw_mesh_quality.glb_mesh_summary, []

    def summary(path):
        calls.append(path)
        if len(calls) > 1:
            raise PermissionError("sharing violation")
        return real(path)

    monkeypatch.setattr(sw_mesh_quality, "glb_mesh_summary", summary)
    result, path = export(tmp_path, monkeypatch, share_repeated_meshes=True)
    assert result["shared_meshes"]["meshes_after"] == 2 == real(str(path))["meshes"]
    assert result["mesh"] is None and "sharing violation" in result["mesh_error"]


def test_the_tool_says_when_an_unreadable_file_was_not_shared(tmp_path, monkeypatch):
    from scripts import sw_mesh_quality

    monkeypatch.setattr(sw_mesh_quality, "glb_mesh_summary", lambda path: (_ for _ in ()).throw(ValueError("no JSON chunk")))
    result, _path = export(tmp_path, monkeypatch, share_repeated_meshes=True)
    assert result["shared_meshes"]["error"].startswith("not done") and "no JSON" in result["mesh_error"]


@pytest.mark.parametrize("path, kind", [("C:/a.gltf", "gltf"), ("C:/a.gltf", "glb"), ("C:/a.stl", "stl")])
def test_other_formats_refuse_the_option(path, kind):
    params = server.SolidWorksExportInput(output_path=path, export_format=kind, share_repeated_meshes=True)
    assert json.loads(server.solidworks_export_active(params))["error_code"] == "MESH_OPTIONS_GLB_ONLY"
