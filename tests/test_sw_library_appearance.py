"""Library appearances: file lookup, colour over the appearance, read-back, tool input."""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

ROOT = Path(__file__).resolve().parents[1]
for folder in (ROOT, ROOT / "mcp-server"):
    if str(folder) not in sys.path:
        sys.path.insert(0, str(folder))

pytest.importorskip("pythoncom")
from scripts import sw_library_appearance as a  # noqa: E402

P2M = b'"bumpStrength" 2.5e-005\r\n"col1" 0.109804 0.109804 0.109804\r\n"num_cols" 1\r\n'


@pytest.fixture
def library(tmp_path):
    root = tmp_path / "data" / "graphics" / "Materials"
    (root / "plastic" / "textured").mkdir(parents=True)
    (root / "plastic" / "textured" / "pw-mt11010.p2m").write_text("x")
    (root / "color.p2m").write_text("x")
    return root


def test_library_file_is_found_next_to_the_program(library, tmp_path):
    assert a.library_root(SimpleNamespace(GetExecutablePath=str(tmp_path))) == library
    assert a.resolve_library_file(library, "plastic/textured/pw-mt11010.p2m").is_file()
    assert a.resolve_library_file(library, "plastic\\textured\\pw-mt11010.p2m").is_file()
    with pytest.raises(ValueError, match="plastic/textured/pw-mt11010.p2m"):
        a.resolve_library_file(library, "plastic/mt11010.p2m")


@pytest.mark.parametrize("name", ["../secret.p2m", "C:/x.p2m", "/x.p2m", "\\\\host\\x.p2m", "a/../../x.p2m", "a.txt",
                                  "C:x.p2m", "a/b:c.p2m"])
def test_library_name_must_stay_inside_the_library(library, name):
    with pytest.raises(ValueError, match="relative"):
        a.resolve_library_file(library, name)


class Entity:
    def __init__(self, faces=()):
        self.faces, self.material = list(faces), None

    def GetFaces(self):
        return self.faces

    def HasMaterialPropertyValues(self):
        return self.material is not None


class Extension:
    def __init__(self):
        self.materials = []

    def CreateRenderMaterial(self, path):
        self.text = Path(path).read_bytes()
        rgb = [round(255 * float(x)) for x in self.text.split(b'"col1"')[1].split()[:3]]
        material = SimpleNamespace(FileName=path, PrimaryColor=rgb[0] | rgb[1] << 8 | rgb[2] << 16, BumpTextureFilename="bump.dds", entities=[])
        material.AddEntity = lambda e: material.entities.append(e) or setattr(e, "material", material) or True
        return material

    def AddDisplayStateSpecificRenderMaterial(self, material, option, names, one, two):
        self.materials.append(material)
        one.value, two.value = len(self.materials), 7
        ids = one.value, two.value
        material.GetMaterialIds = lambda x, y: (setattr(x, "value", ids[0]), setattr(y, "value", ids[1]))
        return True

    def GetRenderMaterials(self):
        return self.materials


def _apply(tmp_path, kind, target, color=None):
    path = tmp_path / "pw.p2m"
    path.write_bytes(P2M)
    model = SimpleNamespace(Extension=Extension(), SetSaveFlag=lambda: setattr(model, "dirty", True), dirty=False)
    return a.apply_library_appearance(model, path, kind, target, color, byref=lambda: SimpleNamespace(value=0)), model


def test_plain_appearance_uses_the_library_file(tmp_path):
    painted, bare = Entity(), Entity()
    painted.material = object()
    feature = Entity(faces=[painted, bare])
    result, model = _apply(tmp_path, "feature", feature)
    assert result["ok"] and result["face_appearances_replaced"] == 1 and model.dirty
    assert model.Extension.materials[0].entities == [feature, painted]
    assert result["readback"] == {"file": str(tmp_path / "pw.p2m"), "color": "#1C1C1C", "bump_texture": "bump.dds"}


def test_colour_goes_into_a_temporary_copy_of_the_file(tmp_path):
    result, model = _apply(tmp_path, "document", Entity(), "#C81E14")
    assert result["ok"] and result["readback"]["color"] == "#C81E14"
    used = Path(result["readback"]["file"])
    assert used.name == "pw_C81E14.p2m" and not used.parent.exists()
    assert model.Extension.text == P2M.replace(b"0.109804 0.109804 0.109804", b"0.784314 0.117647 0.078431")
    assert (tmp_path / "pw.p2m").read_bytes() == P2M


def test_file_without_a_main_colour_changes_nothing(tmp_path):
    path = tmp_path / "x.p2m"
    path.write_bytes(b'"num_cols" 0')
    model = SimpleNamespace(Extension=Extension())
    with pytest.raises(ValueError, match="main colour"):
        a.apply_library_appearance(model, path, "document", Entity(), "#C81E14", byref=lambda: SimpleNamespace(value=0))
    assert model.Extension.materials == []


def test_readback_is_not_taken_from_another_use_of_the_same_file():
    extension = Extension()
    extension.materials = [SimpleNamespace(FileName="C:\\lib\\PW.p2m", PrimaryColor=0x141EC8),
                           SimpleNamespace(FileName="C:\\lib\\pw.p2m", PrimaryColor=0x1C1C1C)]
    assert a._added(extension, "C:\\lib\\pw.p2m", "#C81E14").PrimaryColor == 0x141EC8
    assert a._added(extension, "C:\\lib\\pw.p2m", "#00FF00") is None


def test_tool_input_needs_a_colour_or_an_appearance():
    import server
    with pytest.raises(ValueError):
        server.SolidWorksSetAppearanceInput()
    with pytest.raises(ValueError):
        server.SolidWorksSetAppearanceInput(color="#FFFFFF", feature_name="A", feature_names=["B"])
    assert server.SolidWorksSetAppearanceInput(library_appearance="wood/x.p2m").color is None


def test_missing_features_are_named_before_anything_changes():
    import server
    params = SimpleNamespace(feature_names=["A", "B", "A"], feature_name=None)
    with pytest.raises(ValueError, match="B"):
        server._appearance_features(SimpleNamespace(FeatureByName=lambda n: n if n == "A" else None), params)


def test_bad_colour_changes_nothing(tmp_path):
    with pytest.raises(ValueError):
        _apply(tmp_path, "feature", Entity(), "redd")


def test_hidden_feature_colour_is_counted():
    painted = Entity()
    painted.material = object()
    assert a.faces_with_own_appearance(Entity(faces=[painted, Entity()])) == 1
    assert a.faces_with_own_appearance(object()) == 0


def _component(name):
    return SimpleNamespace(Name2=name)


def _find(names, keyword):
    from scripts.sw_assembly import find_component_at_any_level
    rows = [_component(name) for name in names]
    model = SimpleNamespace(GetComponents=lambda top_only: [c for c in rows if not top_only or "/" not in c.Name2])
    return find_component_at_any_level(model, keyword).Name2


@pytest.mark.parametrize("names, keyword, expected", [
    (["sub-1", "sub-1/cap-1", "frame-1"], "FRAME", "frame-1"),
    (["sub-1", "sub-1/sub_cap-1"], "sub", "sub-1"),  # the subassembly, not what is inside it
    (["sub-1", "sub-1/deep-1", "sub-1/deep-1/cap-1", "sub-1/deep-1/deep_cap-1"], "deep", "sub-1/deep-1"),
    (["Pin-10", "Sub-1", "Sub-1/Pin-1"], "pin-1", "Sub-1/Pin-1"),
    (["Sub-1", "Sub-1/Pin-1"], "Sub-1/Pin-1", "Sub-1/Pin-1"),
    (["Sub-1", "Sub-1/Cap-1"], "Cap", "Sub-1/Cap-1"),
    (["DIN-912-1", "sub-1", "sub-1/frame-1"], "DIN-91", "DIN-912-1"),  # 912 is not an instance number
    (["M3 (steel)-1", "M3-1"], "m3 (", "M3 (steel)-1"),  # the keyword is text, not a pattern
    (["sub-1", "sub-1/deep-1", "sub-1/deep-1/cap-1"], "cap", "sub-1/deep-1/cap-1"),
    (["pin-10", "pin-1"], "pin-1", "pin-1"),  # the exact name wins over an earlier partial one
    (["spin-1", "sub-1", "sub-1/pin-1", "sub-1/pin-10"], "pin-1", "sub-1/pin-1"),
    (["pin-1", "sub-1", "sub-1/pin-1"], "pin-1", "pin-1"),
    (["sub-1", "sub-1/pin-1", "sub-2", "sub-2/pin-1"], "sub-2/pin-1", "sub-2/pin-1"),
])
def test_component_is_found_at_any_level(names, keyword, expected):
    assert _find(names, keyword) == expected


@pytest.mark.parametrize("names, keyword, message", [
    (["cap-1", "cap-2"], "cap", "2 components match 'cap'.*cap-1, cap-2"),
    (["sub-1", "sub-1/pin-1", "sub-2", "sub-2/pin-1"], "pin-1", "sub-1/pin-1, sub-2/pin-1"),
    (["spin-1", "sub-1", "sub-1/pin-1", "sub-1/pin-2"], "pin", "3 components match 'pin'.*spin-1, sub-1/pin-1, sub-1/pin-2"),
    (["cap_holder-1", "sub-1", "sub-1/cap-1"], "cap", "cap_holder-1, sub-1/cap-1"),
    (["OM-2040-1", "sub-1", "sub-1/OM-20-1"], "OM-20", "2 components match"),
    (["pin-10", "sub-1", "sub-1/pin-12"], "pin-1", "pin-1$"),  # another instance, not a part of its name
    (["sub-1", "sub-1/part-10"], "sub-1/part-1", "sub-1/part-1$"),  # a path is a full name
    (["sub-1", "fr-1", "fr-1/sub-1", "fr-1/sub-1/pin-1"], "sub-1/pin-1", "sub-1/pin-1$"),
    (["sub-1"] + [f"sub-1/scr-{i}" for i in range(1, 60)], "scr", "59 components match.* and 39 more"),
    (["sub-1"], "bolt", "bolt"),
])
def test_component_is_not_guessed(names, keyword, message):
    with pytest.raises(RuntimeError, match=message):
        _find(names, keyword)


class Tool:
    """solidworks_set_appearance on a fake document; painted lists what got a colour, failing names are refused."""

    def __init__(self, monkeypatch, components=(), failing=()):
        import server
        self.server, self.painted, self.dirty = server, [], False
        server._load_automation_modules()
        self.model = SimpleNamespace(
            GetType=2 if components else 1, GetComponents=lambda top_only: [_component(n) for n in components],
            FeatureByName=lambda name: _component(name), SetSaveFlag=lambda: setattr(self, "dirty", True),
            GetSaveFlag=lambda: self.dirty, ForceRebuild3=lambda top: True, GraphicsRedraw2=lambda: None,
            Extension=Extension())

        def paint(target, color):
            self.painted.append(getattr(target, "Name2", "document"))
            return self.painted[-1] not in failing

        monkeypatch.setattr(server, "_active_model_required", lambda params: (object(), self.model))
        monkeypatch.setattr(server, "_run_locked", lambda op, fmt: op())
        monkeypatch.setattr(server, "_model_summary", lambda m: {})
        monkeypatch.setattr(server, "_component_summary", lambda c: c.Name2)
        for name in ("set_document_appearance", "set_component_appearance", "set_feature_appearance"):
            monkeypatch.setattr(server, name, paint)
        monkeypatch.setattr(a, "library_root", lambda sw: "root")
        monkeypatch.setattr(a, "resolve_library_file", lambda root, name: "x.p2m")

    def __call__(self, **params):
        return self.server.solidworks_set_appearance(self.server.SolidWorksSetAppearanceInput(**params))


def test_tool_colours_a_component_inside_a_subassembly(monkeypatch):
    tool = Tool(monkeypatch, components=["pin-10", "sub-1", "sub-1/pin-1"])
    answer = tool(target="component", component_keyword="pin-1", color="#C81E14")
    assert tool.painted == ["sub-1/pin-1"] and answer["component"] == "sub-1/pin-1" and answer["needs_save"] is True


def test_tool_puts_a_library_appearance_on_a_component_inside_a_subassembly(monkeypatch):
    tool, targets = Tool(monkeypatch, components=["pin-10", "sub-1", "sub-1/pin-1"]), []
    monkeypatch.setattr(a, "apply_library_appearance", lambda m, path, kind, target, color: targets.append(target.Name2) or {"ok": True})
    answer = tool(target="component", component_keyword="pin-1", library_appearance="wood/x.p2m")
    assert targets == ["sub-1/pin-1"] and list(answer["results"]) == targets


@pytest.mark.parametrize("failing, status", [((), "ok"), (("B",), "failed"), (("A", "B"), "failed")])
def test_document_is_marked_modified_even_when_a_colour_is_not_confirmed(monkeypatch, failing, status):
    tool = Tool(monkeypatch, failing=failing)
    answer = tool(target="feature", feature_names=["A", "B"], color="#C81E14")
    assert tool.painted == ["A", "B"] and answer["status"] == status and answer["needs_save"] is True


def test_document_stays_marked_when_the_rebuild_fails(monkeypatch):
    tool = Tool(monkeypatch)
    tool.model.ForceRebuild3 = lambda top: (_ for _ in ()).throw(RuntimeError("busy"))
    with pytest.raises(RuntimeError, match="busy"):
        tool(color="#C81E14")
    assert tool.painted == ["document"] and tool.dirty


@pytest.mark.parametrize("added", [True, False])
def test_library_appearance_marks_the_document_once_it_is_added(monkeypatch, tmp_path, added):
    tool = Tool(monkeypatch)
    path = tmp_path / "pw.p2m"
    path.write_bytes(P2M)
    monkeypatch.setattr(a, "resolve_library_file", lambda root, name: path)
    if added:  # it is in the document, only reading it back fails
        monkeypatch.setattr(a, "_added", lambda *args: (_ for _ in ()).throw(RuntimeError("busy")))
    else:
        tool.model.Extension.AddDisplayStateSpecificRenderMaterial = lambda *args: False
    answer = tool(library_appearance="wood/x.p2m", color="#C81E14")
    assert answer["status"] == "failed" and answer["needs_save"] is added
