"""经官方 SOLIDWORKS Visualize Add-in API（2025 FCS 起）同步渲染活动文档的当前视图。

视向、透视与参考几何显示在渲染前设置、渲染后恢复；不重建、不保存文档。
接口为 .NET 双接口，跨进程后期绑定返回 E_NOINTERFACE，必须用类型库早期绑定。
"""
import ctypes
import math
import struct
import ntpath
import os
import re
import shutil
import sys
import tempfile
import time
from contextlib import ExitStack, contextmanager
from pathlib import Path

from scripts.sw_render_view import TOGGLE_HIDE_ALL_TYPES, view_rotation_data

ADDIN_PROGID = "SolidWorks.Visualize.Implementation.VisualizeAddin"
INTERFACES_TLB = "SolidWorks.Visualize.Interfaces.tlb"
IMAGE_FORMATS = {"jpeg": 0, "bmp": 1, "tiff": 2, "png": 3}       # ImageFormat_e
IMAGE_SUFFIXES = {"jpeg": (".jpeg", ".jpg"), "bmp": (".bmp",), "tiff": (".tiff", ".tif"), "png": (".png",)}

# The add-in fits the whole model in its own camera: it takes the orientation of the SOLIDWORKS view but not its zoom or
# pan, and IVisualizeAddinManager / IRenderOptions have no camera, framing, projection or floor member.
FRAMING_UNSUPPORTED = ("the Visualize add-in fits the whole model in its own camera (it follows the view orientation, "
                       "not its zoom or pan), so zoom_box_mm cannot be applied")
FRAMING_SUGGESTION = ("Call again without zoom_box_mm and crop the whole frame, or use solidworks_render_view for an "
                      "exact frame.")
PERSPECTIVE_WARNING = ("perspective=false has no effect: the Visualize add-in renders the same perspective frame "
                       "either way (true and false gave byte-identical images on SOLIDWORKS 2026)")
# WPF OleServicesContext inside SLDWORKS.exe: SystemException 0x80131501 'OleInitialize failed for -2147417850'
# (RPC_E_CHANGED_MODE) from PresentationCore. Seen when the add-in prepared a bump-mapped appearance on the COM thread
# that serves our cross-process Render() call; the failure is inside SOLIDWORKS, not in this process.
_ADDIN_THREAD_MARKS = ("-2147417850", "PresentationCore")
ADDIN_THREAD_SUGGESTION = ("Call again with render_thread='main' (the default): the direct call fails on bump-mapped "
                           "appearances (e.g. plastic\\textured) in a freshly started SOLIDWORKS.")
MAIN_THREAD_FALLBACK = ("render_thread='main' needs an ASCII temporary folder for its macro ({folder}); rendered with "
                        "the direct call (render_thread='rpc'), which can fail on bump-mapped appearances")
# Render() called across processes runs on an RPC thread of SLDWORKS.exe; there the add-in cannot initialise WPF
# (OleInitialize -> RPC_E_CHANGED_MODE) when it converts a bump-mapped appearance for the first time in that process.
# RunMacro2 runs a SWBasic macro on the SOLIDWORKS main thread, where it works (checked on SOLIDWORKS 2026: in a fresh
# process the direct call failed and the macro rendered the same part). Render options are still set across processes.
MAIN_THREAD_MACRO = r'''Private Declare PtrSafe Function GetCurrentThreadId Lib "kernel32" () As Long

Sub main()
    Dim addin As Object
    Dim manager As Object
    Dim ok As Boolean
    Dim stepName As String
    Dim f As Integer
    On Error GoTo Failed
    stepName = "GetAddInObject"
    Set addin = Application.SldWorks.GetAddInObject("__PROGID__")
    stepName = "GetAddinManager"
    Set manager = addin.GetAddinManager()
    stepName = "Render"
    ok = manager.Render()
    stepName = "WriteResult"
    f = FreeFile
    Open "__RESULT__" For Output As #f
    Print #f, "thread=" & GetCurrentThreadId()
    Print #f, "ok=" & CLng(ok)
    Close #f
    Exit Sub
Failed:
    On Error Resume Next
    Close
    f = FreeFile
    Open "__RESULT__" For Output As #f
    Print #f, "thread=" & GetCurrentThreadId()
    Print #f, "step=" & stepName
    Print #f, "err=" & Err.Number
    Print #f, "desc=" & Replace(Replace(Err.Description, vbCr, " "), vbLf, " ")
    Close #f
End Sub
'''
RUN_MACRO_UNLOAD_AFTER_RUN = 1                                    # swRunMacroOption_e
_JPEG_SOF = {0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6, 0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF}


def renderer_error(code, message, suggestion):
    from scripts.sw_visualize_renderer import RendererError

    error = RendererError(code, message)
    error.suggestion = suggestion
    return error


def is_addin_thread_error(exc) -> bool:
    text = repr(getattr(exc, "args", exc))
    return all(mark in text for mark in _ADDIN_THREAD_MARKS)


def build_main_thread_macro(result_path) -> str:
    """SWBasic source of the main-thread render macro; ASCII only, so the result path must be ASCII."""
    text = MAIN_THREAD_MACRO.replace("__PROGID__", ADDIN_PROGID).replace("__RESULT__", str(result_path).replace('"', '""'))
    text.encode("ascii")
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


def parse_macro_result(text: str) -> dict:
    fields = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep:
            fields[key.strip()] = value.strip()
    return fields


def render_on_main_thread(sw):
    """Render() of the add-in from a SWBasic macro that RunMacro2 runs on the SOLIDWORKS main thread.
    Returns (rendered, macro thread id)."""
    folder = Path(tempfile.mkdtemp(prefix="swviz-"))
    try:
        macro = folder / "VisualizeRender.swb"
        result = folder / "result.txt"
        try:
            macro.write_bytes(build_main_thread_macro(result).encode("ascii"))
        except UnicodeEncodeError:
            raise renderer_error("VISUALIZE_MAIN_THREAD_UNAVAILABLE",
                                 f"the temporary folder {folder} is not ASCII, a SWBasic macro cannot use it",
                                 "Call again with render_thread='rpc' (bump-mapped appearances may fail then).")
        import pythoncom
        from win32com.client import VARIANT

        error = VARIANT(pythoncom.VT_BYREF | pythoncom.VT_I4, 0)
        ran = sw.RunMacro2(str(macro), macro.stem + "1", "main", RUN_MACRO_UNLOAD_AFTER_RUN, error)
        data = result.read_bytes() if result.is_file() else b""
    finally:
        shutil.rmtree(folder, ignore_errors=True)
    fields = parse_macro_result(data.decode("mbcs" if sys.platform == "win32" else "utf-8", errors="replace"))
    if not ran or not fields:
        raise renderer_error("VISUALIZE_MACRO_FAILED",
                             f"RunMacro2 did not run the render macro (returned {ran!r}, swRunMacroError "
                             f"{getattr(error, 'value', None)}, result {'written' if fields else 'missing'})",
                             "Check that SOLIDWORKS shows no dialog, then call again; render_thread='rpc' is the "
                             "former direct call.")
    if "err" in fields:
        raise renderer_error("VISUALIZE_MACRO_FAILED",
                             f"the render macro failed at {fields.get('step')}: {fields.get('err')} {fields.get('desc', '')}",
                             "Check that the Visualize add-in is loaded and SOLIDWORKS shows no dialog.")
    thread = int(fields["thread"]) if fields.get("thread", "").lstrip("-").isdigit() else None
    return fields.get("ok", "0") not in ("0", ""), thread


def main_window_thread(sw, call):
    try:
        hwnd = int(call(call(sw, "Frame"), "GetHWnd"))
        return int(ctypes.windll.user32.GetWindowThreadProcessId(hwnd, None)) or None
    except Exception:  # noqa: BLE001 - only evidence for the report
        return None


def _read_at(stream, offset, size):
    stream.seek(offset)
    data = stream.read(size)
    if len(data) != size:
        raise ValueError("short read")
    return data


def image_size(path):
    """(width, height) from the header of a PNG, BMP, JPEG or TIFF file; None when it cannot be read. Seeks to the
    TIFF directory and walks the JPEG segments, so data before them (strips, large EXIF/ICC blocks) does not matter."""
    try:
        with open(path, "rb") as stream:
            head = stream.read(32)
            if head[:8] == b"\x89PNG\r\n\x1a\n" and head[12:16] == b"IHDR":
                return struct.unpack(">II", head[16:24])
            if head[:2] == b"BM":
                width, height = struct.unpack("<ii", _read_at(stream, 18, 8))
                return width, abs(height)
            if head[:2] in (b"II", b"MM"):
                order = "<" if head[:2] == b"II" else ">"
                offset = struct.unpack(order + "I", head[4:8])[0]
                count = struct.unpack(order + "H", _read_at(stream, offset, 2))[0]
                entries = _read_at(stream, offset + 2, 12 * count)
                found = {}
                for index in range(count):
                    tag, kind = struct.unpack(order + "HH", entries[12 * index:12 * index + 4])
                    if tag in (256, 257):
                        value = entries[12 * index + 8:12 * index + 12]
                        found[tag] = struct.unpack(order + ("H" if kind == 3 else "I"), value[:2] if kind == 3 else value)[0]
                return (found[256], found[257]) if len(found) == 2 else None
            if head[:2] == b"\xff\xd8":
                offset = 2
                while True:
                    marker = _read_at(stream, offset, 2)
                    while marker[0] == 0xFF and marker[1] == 0xFF:  # fill bytes before a marker
                        offset += 1
                        marker = _read_at(stream, offset, 2)
                    if marker[0] != 0xFF:
                        return None
                    length = struct.unpack(">H", _read_at(stream, offset + 2, 2))[0]
                    if marker[1] in _JPEG_SOF:
                        height, width = struct.unpack(">HH", _read_at(stream, offset + 5, 4))
                        return width, height
                    offset += 2 + length
    except (OSError, ValueError, struct.error, KeyError, IndexError):
        return None
    return None


TERMINATION_TIME_LIMIT, TERMINATION_QUALITY = 0, 1                 # TerminationMode_e

RENDER_MATERIAL_IID = "{D3BD935B-DFB4-4EDA-B03A-DA4EB2024F3F}"     # IRenderMaterial (sldworks.tlb)
TOGGLE_STORE_IMAGES_WITH_MODEL = 438                               # swStoreImagesWithModel (document level)
DECAL_MASK_IMAGE_FILE = 1                                          # IDecal.MaskType: mask from MaskFilename
DECAL_SCAN_LIMITS = {"documents": 5000, "decals_per_document": 1000, "images": 200,
                     "documents_listed": 50, "errors": 20}


def validate_render_request(output_dir, job_name, width, height, frame_count, image_format, zoom_box_mm):
    """校验输出位置与渲染参数；返回 (作业目录, 规范化包围盒)。"""
    directory = Path(output_dir)
    if not directory.is_absolute() or not directory.is_dir():
        raise ValueError("Absolute existing output directory required")
    if type(job_name) is not str or re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", job_name) is None or job_name in (".", ".."):
        raise ValueError("Safe job name required")
    job_dir = directory / job_name
    if job_dir.exists() or job_dir.is_symlink():
        raise ValueError("Job output folder already exists")
    for value in (width, height):
        if type(value) is not int or not 320 <= value <= 4000:
            raise ValueError("Integer width/height within 320..4000 required")
    if type(frame_count) is not int or not 1 <= frame_count <= 5000:
        raise ValueError("Integer frame_count within 1..5000 required")
    if image_format not in IMAGE_FORMATS:
        raise ValueError("image_format must be png, jpeg, tiff or bmp")
    box = None
    if zoom_box_mm is not None:
        if (not isinstance(zoom_box_mm, (list, tuple)) or len(zoom_box_mm) != 6
                or any(type(v) not in (int, float) or not math.isfinite(v) for v in zoom_box_mm)
                or any(zoom_box_mm[i] >= zoom_box_mm[i + 3] for i in range(3))):
            raise ValueError("Finite nondegenerate model XYZ box required")
        box = [float(v) for v in zoom_box_mm]
    return job_dir, box


class PhaseClock:
    """Wall time per named phase of one render call; a phase is recorded even when it raises."""

    def __init__(self):
        self._started = time.monotonic()
        self._seconds = {}

    @contextmanager
    def phase(self, name):
        started = time.monotonic()
        try:
            yield
        finally:
            self._seconds[name] = self._seconds.get(name, 0.0) + time.monotonic() - started

    def report(self):
        """Seconds per phase in the order they first ran, the rest of the call as "unaccounted", and "total"."""
        total = time.monotonic() - self._started
        result = {name: round(value, 2) for name, value in self._seconds.items()}
        result["unaccounted"] = round(max(0.0, total - sum(self._seconds.values())), 2)
        result["total"] = round(total, 2)
        return result


def _as_render_material(decal):
    """An IDecal object also implements IRenderMaterial, which holds the decal image path (TextureFilename)."""
    import pythoncom
    import pywintypes
    from win32com.client import Dispatch
    ole = getattr(decal, "_oleobj_", decal)
    return Dispatch(ole.QueryInterface(pywintypes.IID(RENDER_MATERIAL_IID), pythoncom.IID_IDispatch))


def _render_material(decal):
    try:
        return _as_render_material(decal)
    except Exception:  # noqa: BLE001 - the decal's own dispatch is tried next; a failed read is reported there
        return decal


def _resolve_image_path(path, document_path):
    """Absolute paths as stored; a relative path is taken from the folder of the document that holds the decal."""
    drive, tail = ntpath.splitdrive(path)
    if drive and tail.startswith(("\\", "/")):
        return path
    folder = ntpath.dirname(document_path or "")
    return ntpath.join(folder, path) if folder and not drive else path


def collect_decal_images(model, call, *, as_material=_render_material, exists=os.path.isfile):
    """Image files used by the decals of the document and, for an assembly, of its loaded component documents.

    Read-only and never raises: a failed read goes to scan["errors"] and the scan goes on. Returns
    {"images": [...], "missing": [...], "scan": {...}}; "missing" lists the stored paths of image and mask files
    that are not on this PC, counting only decals that are not hidden."""
    limits = DECAL_SCAN_LIMITS
    scan = {"documents_scanned": 0, "decals": 0, "hidden_decals": 0, "components_not_loaded": 0,
            "components_suppressed": 0, "documents_with_decals": [], "truncated": False, "errors": []}
    images, checked = {}, {}

    def error(where, exc):
        if len(scan["errors"]) < limits["errors"]:
            scan["errors"].append(f"{where}: {type(exc).__name__}: {exc}")

    def text(value):
        return value if type(value) is str else ""

    documents = [model]
    try:
        if call(model, "GetType") == 2:
            seen = {text(call(model, "GetPathName")).casefold()}
            for component in call(model, "GetComponents", False) or ():
                try:
                    document = call(component, "GetModelDoc2")
                    if document is None:  # lightweight or suppressed: its decals cannot be read
                        if call(component, "IsSuppressed"):
                            scan["components_suppressed"] += 1
                        else:
                            scan["components_not_loaded"] += 1
                        continue
                    key = text(call(document, "GetPathName")).casefold()
                    if key and key in seen:
                        continue
                    seen.add(key)
                    documents.append(document)
                except Exception as exc:  # noqa: BLE001
                    error("component", exc)
    except Exception as exc:  # noqa: BLE001
        error("components", exc)
    if len(documents) > limits["documents"]:
        documents, scan["truncated"] = documents[:limits["documents"]], True

    for document in documents:
        path = ""
        try:
            path = text(call(document, "GetPathName"))
            extension = document.Extension
            decals = list(call(extension, "GetDecals") or ())
        except Exception as exc:  # noqa: BLE001
            error(path or "document", exc)
            continue
        scan["documents_scanned"] += 1
        if not decals:
            continue
        if len(decals) > limits["decals_per_document"]:
            decals, scan["truncated"] = decals[:limits["decals_per_document"]], True
        entry = {"path": path, "decals": len(decals)}
        try:
            entry["images_stored_with_model"] = bool(
                call(extension, "GetUserPreferenceToggle", TOGGLE_STORE_IMAGES_WITH_MODEL, 0))
        except Exception as exc:  # noqa: BLE001
            error(f"{path}: images stored with model", exc)
        if len(scan["documents_with_decals"]) < limits["documents_listed"]:
            scan["documents_with_decals"].append(entry)
        for decal in decals:
            scan["decals"] += 1
            try:
                hidden = bool(decal.Hidden)
                scan["hidden_decals"] += hidden
                files = [("image", text(as_material(decal).TextureFilename))]
                if decal.MaskType == DECAL_MASK_IMAGE_FILE:
                    files.append(("mask", text(decal.MaskFilename)))
            except Exception as exc:  # noqa: BLE001
                error(f"{path}: decal", exc)
                continue
            for role, stored in files:
                if not stored:
                    continue
                resolved = _resolve_image_path(stored, path)
                key = (resolved.casefold(), role)
                if key not in images:
                    if resolved.casefold() not in checked:
                        try:
                            checked[resolved.casefold()] = bool(exists(resolved))
                        except Exception as exc:  # noqa: BLE001
                            checked[resolved.casefold()] = False
                            error(resolved, exc)
                    images[key] = {"path": stored, "role": role, "exists": checked[resolved.casefold()],
                                   "decals": 0, "hidden_decals": 0, "documents": []}
                    if resolved != stored:
                        images[key]["resolved_path"] = resolved
                image = images[key]
                image["decals"] += 1
                image["hidden_decals"] += hidden
                if path not in image["documents"] and len(image["documents"]) < 10:
                    image["documents"].append(path)

    listed = sorted(images.values(), key=lambda item: (item["exists"], item["path"].casefold(), item["role"]))
    missing = sorted({item["path"] for item in listed
                      if not item["exists"] and item["decals"] > item["hidden_decals"]}, key=str.casefold)
    if len(listed) > limits["images"]:
        listed, scan["truncated"] = listed[:limits["images"]], True
    return {"images": listed, "missing": missing, "scan": scan}


def find_interfaces_tlb():
    """从注册表中的类型库登记定位接口类型库；找不到时报错，不猜测路径。"""
    import winreg
    key = r"TypeLib\{2615126C-0ACD-4C09-A4ED-A31DC6A93B14}\1.0\0\win64"
    try:
        with winreg.OpenKey(winreg.HKEY_CLASSES_ROOT, key) as handle:
            path = Path(winreg.QueryValueEx(handle, None)[0])
    except OSError as exc:
        raise RuntimeError("SOLIDWORKS Visualize interfaces type library is not registered") from exc
    if path.name != INTERFACES_TLB or not path.is_file():
        raise RuntimeError("Registered SOLIDWORKS Visualize type library file is missing")
    return path


def _addin_manager(sw, call, state=None):
    """取得早期绑定的 IVisualizeAddinManager；附加模块未启用时明确报错。
    state["loaded_now"] tells whether the add-in had to be loaded by this call."""
    import comtypes
    import comtypes.client
    tlb = find_interfaces_tlb()
    addin = call(sw, "GetAddInObject", ADDIN_PROGID)
    if state is not None:
        state["loaded_now"] = False
    if addin is None:
        # 新启动的实例默认不加载；按安装目录中的实现 DLL 完整路径加载（GUID 方式返回 swFileNotFound）。
        dll = tlb.with_name("SolidWorks.Visualize.Implementation.dll")
        if not dll.is_file():
            raise RuntimeError("SOLIDWORKS Visualize add-in DLL is missing")
        if state is not None:
            state["loaded_now"] = True
        call(sw, "LoadAddIn", str(dll))
        addin = call(sw, "GetAddInObject", ADDIN_PROGID)
    if addin is None:
        raise RuntimeError("SOLIDWORKS Visualize add-in is not loaded (Tools > Add-ins)")
    module = comtypes.client.GetModule(str(tlb))
    match = re.search(r"obj at (0x[0-9A-Fa-f]+)", repr(addin._oleobj_))
    if match is None:
        raise RuntimeError("Cannot read the add-in COM pointer")
    unknown = ctypes.cast(int(match.group(1), 16), ctypes.POINTER(comtypes.IUnknown))
    unknown.AddRef()  # 指针由 pywin32 持有；comtypes 释放前须自增引用。
    return unknown.QueryInterface(module.IVisualizeAddin).GetAddinManager()


def run_visualize_render(sw, model, *, process_id, timeout_seconds=1200, queue_wait_seconds=600, **values):
    """One render at a time on the PC; leftover and orphan Offline Renderers closed first; a watchdog closes the own
    renderer when timeout_seconds run out, so the call returns instead of hanging.

    report["timings_seconds"] gives the wall time of each phase (waiting for the render lock, closing stale
    renderers, document checks, decal image scan, add-in load, view and render option setup, render, restore,
    closing the own renderer) and the total; an exception carries the same dict as exc.timings_seconds."""
    from scripts.sw_visualize_renderer import RenderLock, close_own, prepare

    if type(process_id) is not int or process_id <= 0:
        raise ValueError("Exact positive process_id required")
    if values.get("zoom_box_mm") is not None:
        raise renderer_error("VISUALIZE_FRAMING_UNSUPPORTED", FRAMING_UNSUPPORTED, FRAMING_SUGGESTION)
    fallback = None
    if values.get("render_thread", "main") == "main" and not str(tempfile.gettempdir()).isascii():
        fallback = MAIN_THREAD_FALLBACK.format(folder=tempfile.gettempdir())
        values = {**values, "render_thread": "rpc"}
    clock = PhaseClock()
    try:
        with ExitStack() as stack:
            with clock.phase("render_lock_wait"):
                stack.enter_context(RenderLock(queue_wait_seconds))
            with clock.phase("stale_renderer_cleanup"):
                stale = prepare(process_id)
            try:
                report = _render(sw, model, process_id=process_id, timeout_seconds=timeout_seconds, clock=clock,
                                 **values)
            finally:
                with clock.phase("leftover_renderer_cleanup"):
                    leftover = close_own(process_id)
            report["stale_renderers_closed"] = stale
            report["leftover_renderer_closed"] = leftover
    except Exception as exc:
        try:
            exc.timings_seconds = clock.report()
        except Exception:  # noqa: BLE001 - an exception type without attributes keeps its own message
            pass
        raise
    report["timings_seconds"] = clock.report()
    if fallback:
        report.setdefault("warnings", []).append(fallback)
    return report


def _render(sw, model, *, process_id, expected_document_path, output_dir, job_name,
            width=1200, height=1200, frame_count=200, image_format="png",
            include_alpha=False, denoiser=False, yaw_deg=20.0, pitch_deg=12.0,
            zoom_box_mm=None, perspective=True, hide_reference_types=True, timeout_seconds=1200, clock=None,
            render_thread="main"):
    """阻塞渲染一帧并恢复视图状态；返回含耗时与输出文件的报告。"""
    from scripts.sw_cam_feature_sketch import _call_method as call, _double_array
    from scripts.sw_cam_thread import _file_hash
    from scripts.sw_operation_guard import absolute_document_path, _path_identity
    from scripts.sw_visualize_renderer import RendererError, Watchdog

    clock = clock if clock is not None else PhaseClock()
    if type(process_id) is not int or process_id <= 0:
        raise ValueError("Exact positive process_id required")
    if not absolute_document_path(expected_document_path) or not Path(expected_document_path).is_file():
        raise ValueError("Exact existing saved document required")
    job_dir, box = validate_render_request(output_dir, job_name, width, height, frame_count, image_format, zoom_box_mm)
    if box is not None:
        raise renderer_error("VISUALIZE_FRAMING_UNSUPPORTED", FRAMING_UNSUPPORTED, FRAMING_SUGGESTION)
    rotation = view_rotation_data(yaw_deg, pitch_deg)

    def guard():
        if call(sw, "GetProcessID") != process_id:
            raise ValueError("SOLIDWORKS process changed")
        active = sw.ActiveDoc
        if (active is None or call(sw, "IsSame", active, model) != 1
                or _path_identity(call(model, "GetPathName")) != _path_identity(expected_document_path)
                or call(model, "GetType") not in (1, 2)):
            raise ValueError("Active saved part/assembly identity changed")
        return {"needs_save": bool(call(model, "GetSaveFlag")), "file_sha256": _file_hash(expected_document_path)}

    with clock.phase("document_check"):
        before = guard()
    with clock.phase("decal_scan"):
        decals = collect_decal_images(model, call)
    addin = {}
    with clock.phase("addin_load"):
        manager = _addin_manager(sw, call, addin)
    with clock.phase("options_setup"):
        options = manager.RenderOptions
        saved_options = {name: getattr(options, name) for name in (
            "JobName", "OutputFolder", "ImageFormat", "IncludeAlpha", "Width", "Height",
            "DenoiserEnabled", "TerminationMode", "FrameCount")}
    with clock.phase("view_setup"):
        extension = model.Extension
        view = model.ActiveView
        if view is None:
            raise ValueError("Active model view required")
        saved = {"hide_all": bool(call(extension, "GetUserPreferenceToggle", TOGGLE_HIDE_ALL_TYPES, 0)),
                 "perspective": bool(call(view, "HasPerspective")), "orientation": view.Orientation3,
                 "scale": float(view.Scale2), "translation": view.Translation3}
    report = {"status": "error", "job_folder": str(job_dir), "width": width, "height": height,
              "frame_count": frame_count, "image_format": image_format, "include_alpha": bool(include_alpha),
              "denoiser": bool(denoiser), "yaw_deg": float(yaw_deg), "pitch_deg": float(pitch_deg),
              "zoom_box_mm": box, "before": before, "model_saved": False, "model_rebuilt": False,
              "manual_review_required": True, "addin_loaded_now": bool(addin.get("loaded_now")),
              "missing_decal_images": decals["missing"], "decal_images": decals["images"],
              "decal_scan": decals["scan"], "framing": "whole model, fitted by the Visualize add-in"}
    warnings = []
    if decals["missing"]:
        warnings.append(f"{len(decals['missing'])} decal image file(s) not found on this PC; those decals "
                        "may be missing from the render: " + "; ".join(decals["missing"][:5])
                        + (" ..." if len(decals["missing"]) > 5 else ""))
    if not perspective:
        warnings.append(PERSPECTIVE_WARNING)
    if warnings:
        report["warnings"] = warnings
    try:
        with clock.phase("view_setup"):
            call(model, "ClearSelection2", True)
            if hide_reference_types:
                call(extension, "SetUserPreferenceToggle", TOGGLE_HIDE_ALL_TYPES, 0, True)
            if perspective and not saved["perspective"]:
                call(view, "AddPerspective")
            elif not perspective and saved["perspective"]:
                call(view, "RemovePerspective")
            utility = call(sw, "GetMathUtility")
            transform = call(utility, "CreateTransform", _double_array(rotation))
            if transform is None:
                raise ValueError("CreateTransform returned null")
            view.Orientation3 = transform
            call(model, "ViewZoomtofit2")  # the add-in frames the whole model itself
            call(model, "ClearSelection2", True)
            call(model, "GraphicsRedraw2")
        with clock.phase("document_check"):
            guard()
        with clock.phase("options_setup"):
            options.JobName = job_name
            options.OutputFolder = str(job_dir.parent)
            options.ImageFormat = IMAGE_FORMATS[image_format]
            options.IncludeAlpha = bool(include_alpha)
            options.Width, options.Height = width, height
            options.DenoiserEnabled = bool(denoiser)
            options.TerminationMode = TERMINATION_QUALITY
            options.FrameCount = frame_count
        started = time.monotonic()
        with clock.phase("render"):
            if render_thread not in ("main", "rpc"):
                raise ValueError("render_thread must be 'main' or 'rpc'")
            report["render_thread"] = render_thread
            with Watchdog(process_id, timeout_seconds) as watchdog:
                try:
                    if render_thread == "main":
                        result, report["render_thread_id"] = render_on_main_thread(sw)
                        report["main_window_thread_id"] = main_window_thread(sw, call)
                    else:
                        result = manager.Render()
                except Exception as exc:
                    if watchdog.fired:
                        raise RendererError(
                            "VISUALIZE_TIMEOUT",
                            f"render did not finish in {timeout_seconds} s; Offline Renderer {watchdog.closed} was "
                            f"closed ({type(exc).__name__}: {exc})") from exc
                    if is_addin_thread_error(exc):
                        raise renderer_error(
                            "VISUALIZE_ADDIN_THREAD",
                            "the Visualize add-in failed inside SOLIDWORKS while preparing the scene (WPF "
                            "OleInitialize, RPC_E_CHANGED_MODE on the thread that serves this call). "
                            f"Details: {exc!r}", ADDIN_THREAD_SUGGESTION) from exc
                    raise
        report["render_seconds"] = round(time.monotonic() - started, 2)
        report["render_returned"] = bool(result)
        if watchdog.fired:
            raise RendererError("VISUALIZE_TIMEOUT",
                                f"render did not finish in {timeout_seconds} s; Offline Renderer {watchdog.closed} was closed")
        files = sorted(p for p in job_dir.glob("*") if p.is_file()) if job_dir.is_dir() else []
        images = [p for p in files if p.suffix.lower() in IMAGE_SUFFIXES[image_format] and p.stat().st_size > 0]
        report["files"] = [{"path": str(p), "bytes": p.stat().st_size} for p in files]
        if result is not True or len(images) != 1:
            raise RuntimeError("Visualize render did not produce exactly one nonempty image")
        report["image_path"] = str(images[0])
        report["image_px"] = list(image_size(images[0]) or []) or None
        if report["image_px"] and report["image_px"] != [width, height]:
            report.setdefault("warnings", []).append(
                f"image is {report['image_px'][0]} x {report['image_px'][1]} px, {width} x {height} was requested")
        report["status"] = "ok"
    finally:
        restore_errors = []
        steps = [
            lambda: setattr(view, "Orientation3", saved["orientation"]),
            lambda: (call(view, "AddPerspective") if saved["perspective"] and not call(view, "HasPerspective")
                     else call(view, "RemovePerspective") if not saved["perspective"] and call(view, "HasPerspective") else None),
            lambda: setattr(view, "Scale2", saved["scale"]),
            lambda: setattr(view, "Translation3", saved["translation"]),
            lambda: call(extension, "SetUserPreferenceToggle", TOGGLE_HIDE_ALL_TYPES, 0, saved["hide_all"]),
        ]
        steps += [lambda n=n, v=v: setattr(options, n, v) for n, v in saved_options.items()]
        steps.append(lambda: call(model, "GraphicsRedraw2"))
        with clock.phase("restore"):
            for step in steps:
                try:
                    step()
                except Exception as exc:  # noqa: BLE001 - 恢复必须继续执行其余步骤
                    restore_errors.append(f"{type(exc).__name__}: {exc}")
        report["restore_errors"] = restore_errors
        with clock.phase("document_check"):
            try:
                after = guard()
                report["after"] = after
                report["saved_file_unchanged"] = after["file_sha256"] == before["file_sha256"]
            except Exception as exc:  # noqa: BLE001
                report["after_error"] = f"{type(exc).__name__}: {exc}"
    if report["restore_errors"] or report.get("saved_file_unchanged") is not True:
        report["status"] = "warn"
    return report
