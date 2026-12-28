"""Visualize render report: time per phase and decal image files missing on this PC (fakes, no SOLIDWORKS)."""
import math
import re
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts import sw_visualize_render as v  # noqa: E402
from scripts import sw_visualize_renderer as r  # noqa: E402
from scripts.sw_cam_feature_sketch import _call_method as call  # noqa: E402


class Decal:
    def __init__(self, image="", hidden=False, mask_type=0, mask=""):
        self.TextureFilename, self.Hidden, self.MaskType, self.MaskFilename = image, hidden, mask_type, mask


class BrokenDecal:
    Hidden, MaskType, MaskFilename = False, 0, ""

    @property
    def TextureFilename(self):
        raise RuntimeError("read failed")


class Extension:
    def __init__(self, decals=(), stored=False, fail=False):
        self.decals, self.fail = list(decals), fail
        self.toggles = {v.TOGGLE_STORE_IMAGES_WITH_MODEL: stored, v.TOGGLE_HIDE_ALL_TYPES: False}

    def GetDecals(self):
        if self.fail:
            raise RuntimeError("GetDecals failed")
        return tuple(self.decals) or None

    def GetUserPreferenceToggle(self, toggle, option):
        assert option == 0
        return self.toggles[toggle]

    def SetUserPreferenceToggle(self, toggle, option, value):
        self.toggles[toggle] = value
        return True


class Doc:
    def __init__(self, path, kind=1, decals=(), components=(), stored=False, fail_decals=False, fail_components=False):
        self.path, self.kind, self.components, self.fail_components = path, kind, list(components), fail_components
        self.Extension = Extension(decals, stored, fail_decals)

    def GetPathName(self):
        return self.path

    def GetType(self):
        return self.kind

    def GetComponents(self, top_level_only):
        assert top_level_only is False  # every level: sub-assembly documents and their parts
        if self.fail_components:
            raise RuntimeError("GetComponents failed")
        return tuple(self.components)


class Component:
    def __init__(self, document=None, suppressed=False):
        self.document, self.suppressed = document, suppressed

    def GetModelDoc2(self):
        return self.document

    def IsSuppressed(self):
        return self.suppressed


def scan(model, **kwargs):
    return v.collect_decal_images(model, call, lambda decal: decal.TextureFilename, **kwargs)


def test_part_decals_report_missing_image_and_mask_files(tmp_path):
    (tmp_path / "logo.png").write_bytes(b"png")
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "label.png").write_bytes(b"png")
    gone, mask = str(tmp_path / "gone" / "badge.png"), str(tmp_path / "gone" / "badge_mask.png")
    part = Doc(str(tmp_path / "part.SLDPRT"), stored=True, decals=[
        Decal(str(tmp_path / "logo.png")),
        Decal("sub\\label.png"),                                       # relative: taken from the part folder
        Decal(gone), Decal(gone),                                       # one missing file used twice
        Decal(str(tmp_path / "hidden.png"), hidden=True),               # hidden decal: not rendered, not reported
        Decal(str(tmp_path / "logo.png"), mask_type=v.DECAL_MASK_IMAGE_FILE, mask=mask),
        Decal(str(tmp_path / "logo.png"), mask_type=3, mask=str(tmp_path / "stale_mask.png")),  # alpha mask: no file
        Decal(""),                                                      # no stored path: nothing to check
    ])
    result = scan(part)
    assert result["missing"] == sorted([gone, mask], key=str.casefold)
    by_path = {(item["path"], item["role"]): item for item in result["images"]}
    assert by_path[(gone, "image")]["decals"] == 2 and by_path[(gone, "image")]["exists"] is False
    assert by_path[(mask, "mask")]["exists"] is False
    assert by_path[("sub\\label.png", "image")]["exists"] is True
    assert by_path[("sub\\label.png", "image")]["resolved_path"].casefold() == str(tmp_path / "sub" / "label.png").casefold()
    assert by_path[(str(tmp_path / "hidden.png"), "image")]["hidden_decals"] == 1
    assert (str(tmp_path / "stale_mask.png"), "mask") not in by_path
    assert by_path[(str(tmp_path / "logo.png"), "image")]["documents"] == [part.path]
    assert result["images"][0]["exists"] is False  # missing files listed first
    s = result["scan"]
    assert (s["documents_scanned"], s["decals"], s["hidden_decals"], s["errors"], s["truncated"]) == (1, 8, 1, [], False)
    assert s["documents_with_decals"] == [{"path": part.path, "decals": 8, "images_stored_with_model": True}]


def test_assembly_scans_own_and_loaded_component_documents_once(tmp_path):
    (tmp_path / "ok.png").write_bytes(b"png")
    asm_missing, sub_missing = str(tmp_path / "asm.png"), str(tmp_path / "sub.png")
    part = Doc(str(tmp_path / "a.SLDPRT"), decals=[Decal(str(tmp_path / "ok.png"))])
    lookups = []

    class CountingDoc(Doc):
        def GetPathName(self):
            lookups.append(self.path)
            return self.path

    sub = CountingDoc(str(tmp_path / "sub.SLDASM"), kind=2, decals=[Decal(sub_missing)])
    plain = Doc(str(tmp_path / "plain.SLDPRT"))
    asm = Doc(str(tmp_path / "top.SLDASM"), kind=2, decals=[Decal(asm_missing)], components=[
        Component(part), Component(part), Component(sub), Component(plain),
        Component(None), Component(None, suppressed=True)])
    result = scan(asm)
    assert result["missing"] == sorted([asm_missing, sub_missing], key=str.casefold)
    s = result["scan"]
    assert (s["documents_scanned"], s["decals"], s["components_not_loaded"], s["components_suppressed"]) == (4, 3, 1, 1)
    assert [d["path"] for d in s["documents_with_decals"]] == [asm.path, part.path, sub.path]
    owner = {item["path"]: item["documents"] for item in result["images"]}
    assert owner[sub_missing] == [sub.path] and owner[asm_missing] == [asm.path]
    assert lookups.count(sub.path) == 2  # once for de-duplication, once for the scan


def test_scan_never_raises_and_reports_what_failed(tmp_path):
    missing = str(tmp_path / "x.png")
    broken = Doc(str(tmp_path / "b.SLDPRT"), fail_decals=True)
    asm = Doc(str(tmp_path / "top.SLDASM"), kind=2, decals=[BrokenDecal(), Decal(missing)],
              components=[Component(broken)])
    result = scan(asm)
    assert result["missing"] == [missing]
    errors = result["scan"]["errors"]
    assert result["scan"]["unread_decals"] == 1 and result["scan"]["unread_documents"] == 1
    assert any("GetDecals failed" in e for e in errors) and any("read failed" in e for e in errors)

    asm = Doc(str(tmp_path / "top.SLDASM"), kind=2, decals=[Decal(missing)], fail_components=True)
    result = scan(asm)
    assert result["missing"] == [missing] and "GetComponents failed" in result["scan"]["errors"][0]
    assert result["scan"]["unread_documents"] == 1

    def exists(path):
        raise OSError("network path timed out")
    result = scan(Doc(str(tmp_path / "p.SLDPRT"), decals=[Decal(missing)]), exists=exists)
    assert result["missing"] == [missing] and "network path timed out" in result["scan"]["errors"][0]

    class NoModel:
        def GetType(self):
            raise RuntimeError("COM gone")
    result = v.collect_decal_images(NoModel(), call, None)
    assert result["missing"] == [] and result["scan"]["errors"]


def test_decal_images_are_asked_from_the_render_material_interface(tmp_path, monkeypatch):
    from scripts import sw_early_text
    asked, good, bad = [], Decal(), Decal()

    def read_text(obj, library, iid, name):
        asked.append((obj, library, iid, name))
        if obj is bad:
            raise OSError("no such interface")
        return str(tmp_path / "gone.png")

    monkeypatch.setattr(sw_early_text, "read_text", read_text)
    reader = v.decal_image_reader(SimpleNamespace(RevisionNumber=lambda: "34.4.1"), call)
    result = v.collect_decal_images(Doc(str(tmp_path / "p.SLDPRT"), decals=[good, bad]), call, reader)
    assert asked == [(q, ("{83A33D31-27C5-11CE-BFD4-00400513BB57}", 34), "{D3BD935B-DFB4-4EDA-B03A-DA4EB2024F3F}", "TextureFilename")
                     for q in (good, bad)]
    assert result["missing"] == [str(tmp_path / "gone.png")]
    assert result["scan"]["unread_decals"] == 1 and "no such interface" in result["scan"]["errors"][0]


@pytest.mark.parametrize("stored,document,expected", [
    ("C:\\img\\a.png", "D:\\p\\part.SLDPRT", "C:\\img\\a.png"),
    ("\\\\server\\share\\a.png", "D:\\p\\part.SLDPRT", "\\\\server\\share\\a.png"),
    ("a.png", "D:\\p\\part.SLDPRT", "D:\\p\\a.png"),
    ("img/a.png", "D:\\p\\part.SLDPRT", "D:\\p\\img/a.png"),
    ("a.png", "", "a.png"),
])
def test_relative_decal_paths_resolve_from_the_document_folder(stored, document, expected):
    assert v._resolve_image_path(stored, document) == expected


def test_phase_clock_accumulates_and_records_failed_phases():
    clock = v.PhaseClock()
    with clock.phase("a"):
        time.sleep(0.05)
    with clock.phase("b"):
        pass
    with clock.phase("a"):
        time.sleep(0.05)
    with pytest.raises(ValueError):
        with clock.phase("c"):
            time.sleep(0.02)
            raise ValueError("x")
    time.sleep(0.05)
    report = clock.report()
    assert list(report) == ["a", "b", "c", "unaccounted", "total"]
    assert report["a"] >= 0.09 and report["c"] >= 0.01 and report["unaccounted"] >= 0.04
    assert report["total"] >= report["a"] + report["b"] + report["c"]


class SlowLock:
    def __init__(self, wait_seconds):
        self.wait_seconds = wait_seconds

    def __enter__(self):
        time.sleep(0.2)  # another render holds the PC
        return self

    def __exit__(self, *exc):
        return False


def test_wrapper_reports_queue_wait_and_every_phase(monkeypatch):
    calls = []
    monkeypatch.setattr(r, "RenderLock", SlowLock)
    monkeypatch.setattr(r, "prepare", lambda pid: calls.append("prepare") or [])
    monkeypatch.setattr(r, "close_own", lambda pid: calls.append("close_own") or [])

    def fake_render(sw, model, *, clock, **kw):
        with clock.phase("render"):
            time.sleep(0.05)
        return {"status": "ok"}

    monkeypatch.setattr(v, "_render", fake_render)
    report = v.run_visualize_render(object(), object(), process_id=100, queue_wait_seconds=5,
                                    expected_document_path="C:\\x.SLDPRT", output_dir="C:\\o", job_name="j")
    t = report["timings_seconds"]
    assert list(t) == ["render_lock_wait", "stale_renderer_cleanup", "render", "leftover_renderer_cleanup",
                       "unaccounted", "total"]
    assert t["render_lock_wait"] >= 0.19 and t["render"] >= 0.04 and t["total"] >= 0.24
    assert calls == ["prepare", "close_own"] and report["status"] == "ok"


def test_failed_render_carries_timings_on_the_exception(monkeypatch):
    monkeypatch.setattr(r, "RenderLock", SlowLock)
    monkeypatch.setattr(r, "prepare", lambda pid: [])
    closed = []
    monkeypatch.setattr(r, "close_own", lambda pid: closed.append(pid) or [])

    def failing_render(sw, model, *, clock, **kw):
        with clock.phase("render"):
            raise r.RendererError("VISUALIZE_TIMEOUT", "render did not finish")

    monkeypatch.setattr(v, "_render", failing_render)
    with pytest.raises(r.RendererError) as e:
        v.run_visualize_render(object(), object(), process_id=100, expected_document_path="C:\\x.SLDPRT",
                               output_dir="C:\\o", job_name="j")
    assert closed == [100]
    assert {"render_lock_wait", "render", "leftover_renderer_cleanup", "total"} <= set(e.value.timings_seconds)
    assert e.value.timings_seconds["render_lock_wait"] >= 0.19


# ------------------------------------------------------------------ the whole render path with fakes

class View:
    def __init__(self):
        self.perspective, self.Orientation3, self.Scale2, self.Translation3 = False, "front", 1.5, "t0"

    def HasPerspective(self):
        return self.perspective

    def AddPerspective(self):
        self.perspective = True

    def RemovePerspective(self):
        self.perspective = False


class ActiveDoc(Doc):
    def __init__(self, path, **kwargs):
        super().__init__(path, **kwargs)
        self.ActiveView = View()

    def GetSaveFlag(self):
        return False

    def ClearSelection2(self, value):
        return None

    def ViewZoomtofit2(self):
        return None

    def GraphicsRedraw2(self):
        return None


class Manager:
    def __init__(self, image=True):
        self.image = image
        self.RenderOptions = SimpleNamespace(JobName="previous", OutputFolder="C:\\before", ImageFormat=0,
                                             IncludeAlpha=True, Width=640, Height=480, DenoiserEnabled=True,
                                             TerminationMode=0, FrameCount=5)

    def Render(self):
        options = self.RenderOptions
        job = Path(options.OutputFolder) / options.JobName
        job.mkdir()
        if self.image:
            (job / (options.JobName + ".png")).write_bytes(b"image")
        time.sleep(0.05)
        return True


def _render_setup(tmp_path, monkeypatch, decals, manager):
    document = tmp_path / "part.SLDPRT"
    document.write_bytes(b"part")
    model = ActiveDoc(str(document), decals=decals)
    sw = SimpleNamespace(ActiveDoc=model, GetProcessID=lambda: 100, IsSame=lambda a, b: 1 if a is b else 0,
                         GetMathUtility=lambda: SimpleNamespace(CreateTransform=lambda data: "turned"),
                         macro_runs=[])

    def run_macro(path, module, procedure, option, error):
        """RunMacro2 stand-in: the macro calls the add-in on the main thread and writes its result file."""
        import re
        text = Path(path).read_text(encoding="ascii")
        sw.macro_runs.append((Path(path).name, module, procedure, option))
        target = re.search(r'Open "(.+?)" For Output', text).group(1).replace('""', '"')
        ok = manager.Render()
        Path(target).write_text(f"thread=4242\r\nok={-1 if ok else 0}\r\n", encoding="ascii")
        return True

    sw.RunMacro2 = run_macro

    def addin_manager(sw_, call_, state=None):
        state["loaded_now"] = True
        return manager

    monkeypatch.setattr(v, "_addin_manager", addin_manager)
    monkeypatch.setattr(v, "decal_image_reader", lambda sw_, call_: lambda decal: decal.TextureFilename)
    monkeypatch.setattr(r, "RenderLock", SlowLock)
    monkeypatch.setattr(r, "prepare", lambda pid: [])
    monkeypatch.setattr(r, "close_own", lambda pid: [])
    output = tmp_path / "out"
    output.mkdir()
    return sw, model, dict(process_id=100, expected_document_path=str(document), output_dir=str(output),
                           job_name="hero", timeout_seconds=60)


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_render_with_missing_decal_image_still_renders_and_warns(tmp_path, monkeypatch):
    missing = str(tmp_path / "lost" / "sticker.png")
    manager = Manager()
    sw, model, args = _render_setup(tmp_path, monkeypatch, [Decal(missing)], manager)
    report = v.run_visualize_render(sw, model, **args)
    assert report["status"] == "ok" and report["image_path"].endswith("hero.png")
    assert report["missing_decal_images"] == [missing]
    assert report["decal_images"][0]["exists"] is False and report["decal_scan"]["decals"] == 1
    assert "sticker.png" in report["warnings"][0]
    assert report["addin_loaded_now"] is True and report["render_seconds"] >= 0.04
    t = report["timings_seconds"]
    assert list(t) == ["render_lock_wait", "stale_renderer_cleanup", "document_check", "decal_scan", "addin_load",
                       "options_setup", "view_setup", "render", "restore", "leftover_renderer_cleanup",
                       "unaccounted", "total"]
    assert t["render"] >= 0.04 and t["render_lock_wait"] >= 0.19
    assert abs(t["total"] - sum(value for key, value in t.items() if key != "total")) <= 0.1
    # existing behaviour kept: view and render options restored, document untouched
    assert manager.RenderOptions.JobName == "previous" and manager.RenderOptions.FrameCount == 5
    assert model.ActiveView.Orientation3 == "front" and model.ActiveView.perspective is False
    assert report["saved_file_unchanged"] is True and report["restore_errors"] == []
    for key in ("stale_renderers_closed", "leftover_renderer_closed", "before", "after", "files", "render_returned"):
        assert key in report


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_render_says_when_the_decal_images_could_not_be_read(tmp_path, monkeypatch):
    sw, model, args = _render_setup(tmp_path, monkeypatch, [BrokenDecal(), BrokenDecal()], Manager())
    report = v.run_visualize_render(sw, model, **args)
    assert report["status"] == "ok" and report["missing_decal_images"] == [] and report["decal_scan"]["unread_decals"] == 2
    assert report["warnings"][0].startswith("The decal image files of 2 decal(s) could not be read")


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_render_without_decals_has_empty_warning_fields(tmp_path, monkeypatch):
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], Manager())
    report = v.run_visualize_render(sw, model, **args)
    assert report["status"] == "ok" and report["missing_decal_images"] == [] and report["decal_images"] == []
    assert "warnings" not in report


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_render_error_after_setup_keeps_phase_timings(tmp_path, monkeypatch):
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], Manager(image=False))
    with pytest.raises(RuntimeError) as e:
        v.run_visualize_render(sw, model, **args)
    assert "exactly one nonempty image" in str(e.value)
    assert {"addin_load", "view_setup", "render", "restore", "total"} <= set(e.value.timings_seconds)


# ------------------------------------------------------------------ framing, projection, add-in thread, image size

def test_addin_thread_error_is_recognised_in_any_ui_language():
    russian = Exception(-2146233087, None, ('Сбой выполнения OleInitialize для "-2147417850".', "PresentationCore",
                                            None, 0, None))
    english = Exception(-2146233087, None, ('OleInitialize failed for "-2147417850".', "PresentationCore", None, 0,
                                            None))
    assert v.is_addin_thread_error(russian) and v.is_addin_thread_error(english)
    assert not v.is_addin_thread_error(Exception(-2147352567, "Exception occurred.", None, None))


def _png(width, height):
    import struct
    return (b"\x89PNG\r\n\x1a\n" + struct.pack(">I", 13) + b"IHDR"
            + struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0) + b"\0" * 4)


@pytest.mark.parametrize("name,data,expected", [
    ("a.png", _png(2400, 4000), (2400, 4000)),
    ("a.bmp", b"BM" + b"\0" * 16 + __import__("struct").pack("<ii", 900, -700) + b"\0" * 30, (900, 700)),
    ("a.jpg", b"\xff\xd8\xff\xe0" + __import__("struct").pack(">H", 16) + b"\0" * 14 + b"\xff\xc0"
     + __import__("struct").pack(">HBHH", 17, 8, 600, 800) + b"\0" * 10, (800, 600)),
    ("a.tif", b"II" + __import__("struct").pack("<HIH", 42, 8, 2) + __import__("struct").pack("<HHIHH", 256, 3, 1, 1234, 0)
     + __import__("struct").pack("<HHII", 257, 4, 1, 567) + b"\0" * 4, (1234, 567)),
    ("bad.png", b"image", None),
])
def test_image_size_reads_the_file_header(tmp_path, name, data, expected):
    path = tmp_path / name
    path.write_bytes(data)
    assert v.image_size(path) == expected
    assert v.image_size(tmp_path / "missing.png") is None


class ThreadFailingManager(Manager):
    def Render(self):
        raise Exception(-2146233087, None, ('OleInitialize failed for "-2147417850".', "PresentationCore", None, 0,
                                            None))


class SizedManager(Manager):
    def __init__(self, width, height):
        super().__init__()
        self.size = (width, height)

    def Render(self):
        options = self.RenderOptions
        job = Path(options.OutputFolder) / options.JobName
        job.mkdir()
        (job / (options.JobName + ".png")).write_bytes(_png(*self.size))
        return True


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_addin_thread_failure_has_its_own_code_and_restores_everything(tmp_path, monkeypatch):
    manager = ThreadFailingManager()
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], manager)
    with pytest.raises(r.RendererError) as e:
        v.run_visualize_render(sw, model, render_thread="rpc", **args)
    assert e.value.code == "VISUALIZE_ADDIN_THREAD" and "PresentationCore" in str(e.value)
    assert "bump" in e.value.suggestion
    assert manager.RenderOptions.JobName == "previous" and model.ActiveView.Orientation3 == "front"


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_perspective_false_says_it_is_not_a_parallel_projection(tmp_path, monkeypatch):
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], SizedManager(400, 400))
    report = v.run_visualize_render(sw, model, perspective=False, width=400, height=400, **args)
    assert report["status"] == "ok" and "projection" not in report
    assert report["warnings"] == [v.PERSPECTIVE_WARNING]
    assert report["image_px"] == [400, 400]


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_image_of_another_size_is_reported(tmp_path, monkeypatch):
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], SizedManager(410, 400))
    report = v.run_visualize_render(sw, model, width=400, height=400, **args)
    assert report["image_px"] == [410, 400]
    assert report["warnings"] == ["image is 410 x 400 px, 400 x 400 was requested"]


def test_image_size_finds_a_tiff_directory_at_the_end_of_a_large_file(tmp_path):
    """libtiff writes the strips first and the directory last."""
    import struct
    strips = b"\0" * 300_000
    offset = 8 + len(strips)
    data = (b"MM" + struct.pack(">HI", 42, offset) + strips + struct.pack(">H", 2)
            + struct.pack(">HHIHH", 256, 3, 1, 1200, 0) + struct.pack(">HHII", 257, 4, 1, 900) + b"\0" * 4)
    path = tmp_path / "big.tif"
    path.write_bytes(data)
    assert v.image_size(path) == (1200, 900)


def test_image_size_walks_large_jpeg_segments_and_fill_bytes(tmp_path):
    import struct
    app1 = b"\xff\xe1" + struct.pack(">H", 65535) + b"\0" * 65533
    app2 = b"\xff\xe2" + struct.pack(">H", 3002) + b"\0" * 3000
    sof = b"\xff\xff\xff\xc0" + struct.pack(">HBHH", 17, 8, 2400, 4000) + b"\0" * 10
    path = tmp_path / "big.jpg"
    path.write_bytes(b"\xff\xd8" + app1 + app2 + sof)
    assert v.image_size(path) == (4000, 2400)



# ------------------------------------------------------------------ render on the SOLIDWORKS main thread

def test_main_thread_macro_is_ascii_crlf_with_every_placeholder_filled():
    text = v.build_main_thread_macro(r"C:\Temp\swviz-1\result.txt")
    assert "__" not in text and v.ADDIN_PROGID in text and 'Open "C:\\Temp\\swviz-1\\result.txt"' in text
    assert "\r\n" in text and "\n" not in text.replace("\r\n", "")
    text.encode("ascii")
    with pytest.raises(UnicodeEncodeError):
        v.build_main_thread_macro("C:\\Users\\Денис\\result.txt")


def test_macro_result_is_parsed():
    assert v.parse_macro_result("thread=21196\r\nok=-1\r\n") == {"thread": "21196", "ok": "-1"}
    assert v.parse_macro_result("thread=1\nstep=Render\nerr=91\ndesc=a=b")["desc"] == "a=b"


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_default_render_runs_through_the_main_thread_macro(tmp_path, monkeypatch):
    manager = Manager()
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], manager)
    report = v.run_visualize_render(sw, model, **args)
    assert report["status"] == "ok" and report["render_thread"] == "main" and report["render_thread_id"] == 4242
    assert sw.macro_runs == [("VisualizeRender.swb", "VisualizeRender1", "main", v.RUN_MACRO_UNLOAD_AFTER_RUN)]
    assert manager.RenderOptions.JobName == "previous"  # options were set for the render and restored
    assert not list(Path(v.tempfile.gettempdir()).glob("swviz-*/VisualizeRender.swb"))


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_macro_error_is_reported_and_everything_restored(tmp_path, monkeypatch):
    manager = Manager()
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], manager)

    def failing_macro(path, module, procedure, option, error):
        import re
        target = re.search(r'Open "(.+?)" For Output', Path(path).read_text(encoding="ascii")).group(1)
        Path(target).write_text("thread=1\r\nstep=GetAddinManager\r\nerr=438\r\ndesc=no method\r\n", encoding="ascii")
        return True

    sw.RunMacro2 = failing_macro
    with pytest.raises(r.RendererError) as e:
        v.run_visualize_render(sw, model, **args)
    assert e.value.code == "VISUALIZE_MACRO_FAILED" and "GetAddinManager" in str(e.value) and "438" in str(e.value)
    assert manager.RenderOptions.JobName == "previous" and model.ActiveView.Orientation3 == "front"


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_macro_that_did_not_run_is_reported(tmp_path, monkeypatch):
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], Manager())
    sw.RunMacro2 = lambda path, module, procedure, option, error: False
    with pytest.raises(r.RendererError) as e:
        v.run_visualize_render(sw, model, **args)
    assert e.value.code == "VISUALIZE_MACRO_FAILED" and "result missing" in str(e.value)


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_rpc_render_calls_the_add_in_directly(tmp_path, monkeypatch):
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], Manager())
    report = v.run_visualize_render(sw, model, render_thread="rpc", **args)
    assert report["status"] == "ok" and report["render_thread"] == "rpc" and sw.macro_runs == []


def test_non_ascii_temp_folder_falls_back_to_the_direct_call_with_a_warning(monkeypatch):
    seen = {}
    monkeypatch.setattr(r, "RenderLock", SlowLock)
    monkeypatch.setattr(r, "prepare", lambda pid: [])
    monkeypatch.setattr(r, "close_own", lambda pid: [])
    monkeypatch.setattr(v.tempfile, "gettempdir", lambda: "C:\\Users\\Денис\\AppData\\Local\\Temp")

    def fake_render(sw, model, *, clock, render_thread="main", **kw):
        seen["render_thread"] = render_thread
        return {"status": "ok"}

    monkeypatch.setattr(v, "_render", fake_render)
    report = v.run_visualize_render(object(), object(), process_id=100, expected_document_path="C:\\x.SLDPRT",
                                    output_dir="C:\\o", job_name="j")
    assert seen["render_thread"] == "rpc"
    assert "ASCII temporary folder" in report["warnings"][0]


class FiredWatchdog:
    def __init__(self, process_id, timeout_seconds):
        self.fired, self.closed = True, [4711]

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_timeout_is_reported_as_timeout_even_when_the_macro_reports_an_error(tmp_path, monkeypatch):
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], Manager())
    monkeypatch.setattr(r, "Watchdog", FiredWatchdog)

    def interrupted_macro(path, module, procedure, option, error):
        import re
        target = re.search(r'Open "(.+?)" For Output', Path(path).read_text(encoding="ascii")).group(1)
        Path(target).write_text("thread=1\r\nstep=Render\r\nerr=-2146233088\r\ndesc=renderer gone\r\n", encoding="ascii")
        return True

    sw.RunMacro2 = interrupted_macro
    with pytest.raises(r.RendererError) as e:
        v.run_visualize_render(sw, model, **args)
    assert e.value.code == "VISUALIZE_TIMEOUT" and "4711" in str(e.value)


def test_macro_failure_handler_is_guarded_and_names_the_write_step():
    text = v.build_main_thread_macro(r"C:\Temp\r.txt")
    handler = text.split("Failed:")[1]
    assert handler.lstrip().startswith("On Error Resume Next") and "Close\r\n" in handler
    assert 'stepName = "WriteResult"' in text


# ------------------------------------------------------------------ zoom box: temporary camera and crop

FOV, ASPECT = 0.4710899614417266, 11 / 8.5  # read from a camera inserted in SOLIDWORKS 2026


@pytest.mark.parametrize("width,height", [(400, 400), (2400, 4000), (4000, 1000)])
@pytest.mark.parametrize("yaw,pitch", [(0, 0), (30, 20), (-120, -60)])
def test_camera_frame_puts_every_box_corner_inside_the_crop(width, height, yaw, pitch):
    import math
    box = [-10, 0, 5, 60, 20, 45]
    rotation = v.view_rotation_data(yaw, pitch)
    f = v.camera_frame(box, rotation, width, height, FOV, ASPECT)
    rw, rh = f["render_px"]
    assert rw >= width and rh >= height and abs(rw / rh - ASPECT) < 0.01
    pixels_per_tan = (rw / ASPECT / 2) / math.tan(FOV / 2)
    axes = [[rotation[j], rotation[3 + j], rotation[6 + j]] for j in range(3)]
    reach = 0.0
    for x in (box[0], box[3]):
        for y in (box[1], box[4]):
            for z in (box[2], box[5]):
                d = [c / 1000 - p for c, p in zip((x, y, z), f["position"])]
                sx, sy, sz = (sum(a * b for a, b in zip(axis, d)) for axis in axes)
                assert sz < 0  # in front of the camera
                px, py = pixels_per_tan * sx / -sz, pixels_per_tan * sy / -sz
                assert abs(px) <= width / 2 + 1e-6 and abs(py) <= height / 2 + 1e-6
                reach = max(reach, abs(px) / (width / 2), abs(py) / (height / 2))
    assert reach == pytest.approx(1.0)  # and the box is as large as it can be


def test_crop_centre_keeps_the_middle_and_the_format(tmp_path):
    Image = pytest.importorskip("PIL.Image")
    path = tmp_path / "a.png"
    image = Image.new("RGB", (518, 400), "white")
    image.putpixel((259, 200), (255, 0, 0))
    image.save(path)
    v.crop_centre(path, 240, 400)
    with Image.open(path) as out:
        assert out.size == (240, 400) and out.format == "PNG" and out.getpixel((120, 200)) == (255, 0, 0)
    assert [p.name for p in tmp_path.iterdir()] == ["a.png"]
    with pytest.raises(RuntimeError):
        v.crop_centre(path, 300, 400)


class CameraFeature:
    def __init__(self, name, doc, kind="CameraFeature", children=()):
        self.Name, self.doc, self.kind, self.children = name, doc, kind, list(children)

    def GetTypeName2(self):
        return self.kind

    def GetFirstSubFeature(self):
        return self.children[0] if self.children else None

    def GetNextSubFeature(self):
        row = self.doc.folder.children
        i = row.index(self) + 1
        return row[i] if i < len(row) else None

    def GetNextFeature(self):
        return None

    def Select2(self, append, mark):
        self.doc.selected = self
        return True


class CameraDoc:
    """Document with one user camera; InsertCamera adds a second one."""

    angle = None  # a fixed angle, whatever the scale

    def __init__(self, deletes=True):
        self.folder = CameraFeature("Lights", self, "EnvFolder")
        self.folder.children.append(CameraFeature("Camera1", self))
        self.selected, self.deletes, self.Extension = None, deletes, self
        self.ActiveView = SimpleNamespace(Camera=None, SetCameraByName=self._leave, Scale2=2.0)

    def _leave(self, name):
        self.ActiveView.Camera = None
        return True

    def FirstFeature(self):
        return self.folder

    def ClearSelection2(self, value):
        return None

    def InsertCamera(self):
        self.folder.children.append(CameraFeature("Camera2", self))
        place = {}
        # SOLIDWORKS 2026 in a perspective view: tan(angle / 2) is inversely proportional to the scale of the view
        angle = 2 * math.atan(2 * math.tan(FOV / 2) / self.ActiveView.Scale2) if self.angle is None else self.angle
        camera = SimpleNamespace(FieldOfViewAngle=angle, AspectRatio=ASPECT, TargetPointPosition=None,
                                 SetPositionCartesian=lambda *xyz: place.update(xyz=xyz),
                                 GetPosition=lambda: SimpleNamespace(ArrayData=place["xyz"]))
        return camera

    def DeleteSelection2(self, options):
        if self.deletes:
            self.folder.children.remove(self.selected)
        return self.deletes


def _camera(doc):
    sw = SimpleNamespace(GetMathUtility=lambda: SimpleNamespace(CreatePoint=lambda xyz: SimpleNamespace(ArrayData=xyz)))
    return v.TemporaryCamera(sw, doc, call, tuple)


def test_temporary_camera_is_aimed_and_only_it_is_deleted():
    doc = CameraDoc()
    camera = _camera(doc)
    fov, aspect = camera.insert(math.degrees(FOV))
    assert doc.ActiveView.Scale2 == 2.0  # already the wanted angle
    camera.aim(v.camera_frame([0, 0, 0, 10, 10, 10], v.view_rotation_data(0, 0), 400, 400, fov, aspect))
    assert doc.ActiveView.Camera is camera.camera
    camera.remove()
    assert doc.ActiveView.Camera is None and [c.Name for c in doc.folder.children] == ["Camera1"]


@pytest.mark.parametrize("scale", [0.7, 2.0, 5.5])
def test_the_angle_does_not_depend_on_the_scale_of_the_view(scale):
    doc = CameraDoc()
    doc.ActiveView.Scale2 = scale
    camera = _camera(doc)
    fov, _ = camera.insert(16)
    assert math.degrees(fov) == pytest.approx(16, abs=1e-9)
    assert [c.Name for c in doc.folder.children] == ["Camera1", "Camera2"]  # the first try is gone
    camera.remove()
    assert [c.Name for c in doc.folder.children] == ["Camera1"]


def test_an_angle_solidworks_does_not_give_is_returned_as_it_is():
    doc = CameraDoc()
    doc.angle = FOV
    assert _camera(doc).insert(16)[0] == FOV


@pytest.mark.parametrize("values, text", [({"fov_deg": 20}, "needs zoom_box_mm"),
                                          ({"fov_deg": 4.9, "zoom_box_mm": [0, 0, 0, 1, 1, 1]}, "5..90")])
def test_field_of_view_is_checked_before_the_document(tmp_path, values, text):
    document = tmp_path / "p.SLDPRT"
    document.write_bytes(b"x")
    if sys.platform == "win32":
        with pytest.raises(ValueError, match=re.escape(text)):
            v._render(object(), object(), process_id=1, expected_document_path=str(document), output_dir=str(tmp_path),
                      job_name="j", **values)


def test_camera_that_cannot_be_deleted_is_named():
    camera = _camera(CameraDoc(deletes=False))
    camera.insert(math.degrees(FOV))
    with pytest.raises(RuntimeError, match="Camera2"):
        camera.remove()


def test_zoom_box_refuses_a_vertical_camera(tmp_path):
    document = tmp_path / "p.SLDPRT"
    document.write_bytes(b"x")
    if sys.platform == "win32":
        with pytest.raises(ValueError, match="pitch_deg"):
            v._render(object(), object(), process_id=1, expected_document_path=str(document), output_dir=str(tmp_path),
                      job_name="j", pitch_deg=90.0, zoom_box_mm=[0, 0, 0, 1, 1, 1])


def test_restore_camera_reactivates_the_users_camera_or_says_so():
    view, mine = SimpleNamespace(Camera=None), object()
    v.restore_camera(view, mine)
    assert view.Camera is mine
    v.restore_camera(view, None)
    assert view.Camera is mine

    class Refuses:
        Camera = property(lambda self: None, lambda self, value: None)

    with pytest.raises(RuntimeError):
        v.restore_camera(Refuses(), mine)


def test_camera_inside_the_model_is_detected():
    part = SimpleNamespace(GetPartBox=lambda exact: [-.05, -.05, -.05, .05, .05, .05])
    assembly = SimpleNamespace(GetBox=lambda options: [-.05, -.05, -.05, .05, .05, .05])
    for model in (part, assembly):
        assert v.camera_inside_model(model, call, [0, 0, .026]) and not v.camera_inside_model(model, call, [0, 0, .2])
    assert v.camera_inside_model(SimpleNamespace(), call, [0, 0, 0]) is False


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_failed_render_still_reports_what_could_not_be_restored(tmp_path, monkeypatch):
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], Manager(image=False))
    order = []

    class Broken:
        def __init__(self, *a):
            pass

        def insert(self, fov_deg):
            order.append(fov_deg)
            return FOV, ASPECT

        def aim(self, frame):
            order.append("aim")

        def remove(self):
            raise RuntimeError("the temporary camera 'Camera2' could not be deleted; delete it by hand")

    monkeypatch.setattr(v, "TemporaryCamera", Broken)
    mine = object()
    model.ActiveView.Camera = mine
    model.ActiveView.SetCameraByName = lambda name: setattr(model.ActiveView, "Camera", None) or order.append("leave")
    with pytest.raises(RuntimeError) as e:
        v.run_visualize_render(sw, model, zoom_box_mm=[0, 0, 0, 10, 10, 10], **args)
    assert "Camera2" in e.value.cleanup_report["restore_errors"][0]
    assert order == ["leave", 16.0, "aim"] and model.ActiveView.Camera is mine


@pytest.mark.skipif(sys.platform != "win32", reason="CreateTransform input is a Windows VARIANT")
def test_perspective_of_the_users_camera_is_not_taken_for_that_of_the_view(tmp_path, monkeypatch):
    """SOLIDWORKS 2026: HasPerspective answers for the active camera; without it the view here has no perspective."""
    sw, model, args = _render_setup(tmp_path, monkeypatch, [], Manager(image=False))
    seen, mine = [], object()

    class CameraView(View):
        Camera = mine

        def HasPerspective(self):
            return self.Camera is not None or self.perspective

        def SetCameraByName(self, name):
            self.Camera = None

    class Camera:
        def __init__(self, *a):
            pass

        def insert(self, fov_deg):
            seen.append(model.ActiveView.perspective)
            return math.radians(fov_deg), ASPECT

        def aim(self, frame):
            pass

        def remove(self):
            pass

    model.ActiveView = CameraView()
    monkeypatch.setattr(v, "TemporaryCamera", Camera)
    with pytest.raises(RuntimeError):
        v.run_visualize_render(sw, model, zoom_box_mm=[0, 0, 0, 10, 10, 10], **args)
    assert seen == [True]  # on while the temporary camera is inserted
    assert model.ActiveView.perspective is False and model.ActiveView.Camera is mine
