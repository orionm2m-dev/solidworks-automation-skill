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
    data = Path(path).read_bytes()
    result = share.share_repeated_meshes(path)
    assert result["meshes_after"] == 1 and result["bytes_after"] == len(data) and Path(path).read_bytes() == data


def test_vertices_that_differ_in_the_last_bit_are_not_merged(tmp_path):
    near = [(x, y, 1e-7) for x, y, _z in A]
    path = glb(tmp_path / "a.glb", [(A, RED), (near, RED)])
    before = seen(path)
    assert share.share_repeated_meshes(path)["meshes_after"] == 2 and seen(path) == before


@pytest.mark.parametrize("change", [
    {"animations": [{}]}, {"skins": [{}]}, {"buffers": [{"byteLength": 4, "uri": "a.bin"}]}, {"buffers": []},
    {"accessors": [{"sparse": {}, "bufferView": 0}]}, {"accessors": [{"count": 1}]},
    {"bufferViews": [{"extensions": {"EXT_meshopt_compression": {}}}]},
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
    assert Path(path).read_bytes() == data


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


def test_other_formats_refuse_the_option():
    params = server.SolidWorksExportInput(output_path="C:/a.gltf", export_format="gltf", share_repeated_meshes=True)
    assert json.loads(server.solidworks_export_active(params))["error_code"] == "MESH_OPTIONS_GLB_ONLY"
