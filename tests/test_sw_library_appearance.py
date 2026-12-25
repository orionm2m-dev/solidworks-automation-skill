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
    model = SimpleNamespace(Extension=Extension())
    return a.apply_library_appearance(model, path, kind, target, color, byref=lambda: SimpleNamespace(value=0)), model


def test_plain_appearance_uses_the_library_file(tmp_path):
    painted, bare = Entity(), Entity()
    painted.material = object()
    feature = Entity(faces=[painted, bare])
    result, model = _apply(tmp_path, "feature", feature)
    assert result["ok"] and result["face_appearances_replaced"] == 1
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
