"""Library appearances (.p2m) of the SOLIDWORKS installation on a document, component or features.

Checked on SOLIDWORKS 2026: colours set on a new IRenderMaterial are dropped when it is added, and a colour written
afterwards to a face or part shows in SOLIDWORKS but not in Visualize, which takes the colour of the .p2m file. The
appearance is therefore recoloured in a temporary copy of the file ("col1"); the document keeps the result after the
copy is deleted, also when it is saved and opened in another SOLIDWORKS process."""
from __future__ import annotations

import difflib
import ntpath
import os
import re
import shutil
import tempfile
from pathlib import Path, PureWindowsPath

from scripts.sw_appearance import rgb01
from scripts.sw_cam_feature_sketch import _call_method as call

THIS_DISPLAY_STATE = 1  # swInConfigurationOpts / display state option: this one
_COL1 = re.compile(rb'("col1"[ \t]+)[-+.\deE]+[ \t]+[-+.\deE]+[ \t]+[-+.\deE]+')


def library_root(sw) -> Path:
    member = getattr(sw, "GetExecutablePath")
    base = Path(str(member() if callable(member) else member))
    for folder in (base, base.parent):
        root = folder / "data" / "graphics" / "Materials"
        if root.is_dir():
            return root
    raise RuntimeError("SOLIDWORKS appearance library (data/graphics/Materials) not found")


def resolve_library_file(root, name: str) -> Path:
    """File of a library appearance given relative to data/graphics/Materials; close names are listed when missing."""
    pure = PureWindowsPath(name)
    parts = pure.parts
    if (not parts or pure.is_absolute() or pure.drive or pure.root or any(p in ("..", ".") or ":" in p for p in parts)
            or pure.suffix.lower() != ".p2m"):
        raise ValueError("library_appearance must be a .p2m path relative to data/graphics/Materials, "
                         "e.g. plastic/textured/pw-mt11010.p2m")
    root = Path(root)
    path = root.joinpath(*parts)
    if path.is_file():
        return path
    known = [os.path.relpath(os.path.join(folder, f), root).replace("\\", "/")
             for folder, _, files in os.walk(root) for f in files if f.lower().endswith(".p2m")]
    stem = pure.stem.lower()
    close = [k for k in known if stem in k.lower()][:10]
    close += [k for k in difflib.get_close_matches("/".join(parts).lower(), known, n=10, cutoff=0.5) if k not in close]
    raise ValueError(f"Library appearance not found: {name}. "
                     + ("Close names: " + "; ".join(close[:10]) if close else f"The library has {len(known)} files."))


def _add(extension, path, entities, byref):
    material = call(extension, "CreateRenderMaterial", str(path))
    if material is None:
        raise RuntimeError(f"CreateRenderMaterial returned nothing for {path}")
    for entity in entities:
        if not call(material, "AddEntity", entity):
            raise RuntimeError("SOLIDWORKS refused the appearance target")
    ids = byref(), byref()
    if not call(extension, "AddDisplayStateSpecificRenderMaterial", material, THIS_DISPLAY_STATE, "", *ids):
        raise RuntimeError("SOLIDWORKS did not add the appearance")


def _colour(material) -> tuple:
    rgb = int(material.PrimaryColor)
    return rgb & 255, rgb >> 8 & 255, rgb >> 16 & 255


def _same_object(a, b) -> bool:
    """Two COM pointers to one SOLIDWORKS object (wrappers differ from call to call)."""
    return getattr(a, "_oleobj_", a) == getattr(b, "_oleobj_", b)


def _is_asked(material, path, color) -> bool:
    """SOLIDWORKS joins equal appearances into one record and may keep the path of the copy used before, so only the
    file name is compared; the name of a recoloured copy tells its source and colour."""
    if ntpath.basename(str(material.FileName)).lower() != ntpath.basename(str(path)).lower():
        return False
    wanted = [round(255 * c) for c in rgb01(color)] if color is not None else _colour(material)
    return all(abs(x - y) <= 2 for x, y in zip(_colour(material), wanted))


def _on_target(extension, target, path, color):
    """(appearance record that holds the target, what is wrong with it or None). The records that look as asked come
    first: reading the targets of a record takes time when there are many."""
    records = list(call(extension, "GetRenderMaterials") or [])
    asked = [material for material in records if _is_asked(material, path, color)]
    for material in asked + [m for m in records if not any(m is a for a in asked)]:
        if any(_same_object(entity, target) for entity in call(material, "GetEntities") or []):
            if any(material is a for a in asked):
                return material, None
            return material, "the target has another appearance: %s, #%02X%02X%02X" % (material.FileName, *_colour(material))
    return None, "SOLIDWORKS shows no appearance on the target"


def _own_appearance(face) -> bool:
    return bool(call(face, "HasMaterialPropertyValues"))


def faces_with_own_appearance(feature) -> int:
    """How many faces of the feature hide its appearance with their own; 0 when it cannot be read."""
    try:
        return sum(_own_appearance(face) for face in call(feature, "GetFaces") or [])
    except Exception:  # noqa: BLE001 - only a hint for the answer
        return 0


def recoloured_copy(path, color, folder) -> Path:
    """Copy of the appearance file with its main colour replaced; the file name tells the source and the colour."""
    rgb = rgb01(color)
    data, count = _COL1.subn(lambda m: m.group(1) + b" ".join(b"%.6f" % c for c in rgb), Path(path).read_bytes())
    if count != 1:
        raise ValueError(f"{Path(path).name} has no single main colour to replace; use it without color")
    copy = Path(folder) / ("%s_%02X%02X%02X.p2m" % (Path(path).stem, *(round(255 * c) for c in rgb)))
    copy.write_bytes(data)
    return copy


def apply_library_appearance(model, path, kind, target, color=None, byref=None):
    """Put the library file on target (kind: document, component, feature), recoloured when color is given. Returns
    evidence read back from SOLIDWORKS; ok is False when the appearance or its colour is not what was asked for."""
    if byref is None:
        import pythoncom
        from win32com.client import VARIANT

        def byref():
            return VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
    folder = None
    try:
        if color is not None:
            folder = tempfile.mkdtemp(prefix="swapp-")
            path = recoloured_copy(path, color, folder)
        return _apply(model, path, kind, target, color, byref)
    finally:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


def _apply(model, path, kind, target, color, byref):
    entities = [target]
    if kind == "feature":  # an appearance on a face hides the one on its feature
        entities += [face for face in call(target, "GetFaces") or [] if _own_appearance(face)]
    extension = model.Extension
    _add(extension, path, entities, byref)
    call(model, "SetSaveFlag")  # SOLIDWORKS does not count it as a change: closing would drop it silently
    material, error = _on_target(extension, target, path, color)
    result = {"ok": error is None, "face_appearances_replaced": len(entities) - 1}
    if error is not None:
        result["error"] = error
    if material is not None:
        result["readback"] = {"file": str(material.FileName), "color": "#%02X%02X%02X" % _colour(material),
                              "bump_texture": str(material.BumpTextureFilename or "")}
    if kind == "document" and len(call(extension, "GetRenderMaterials") or []) > 1:
        result["warning"] = ("features, bodies or faces with their own appearance or colour keep it: it lies over the "
                             "appearance of the document")
    return result
