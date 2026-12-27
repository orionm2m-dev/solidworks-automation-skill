"""SolidWorks 文档打开兼容路径测试。"""
from pathlib import Path

from scripts import sw_connect


class FakeModel:
    """@brief 最小文档对象。"""


def test_open_document_reuses_existing_model(tmp_path):
    """@brief 装配体已加载组件时不重复调用 OpenDoc6。"""
    source = tmp_path / "part.sldprt"
    source.write_bytes(b"part")
    expected = FakeModel()

    class FakeSolidWorks:
        def GetOpenDocumentByName(self, path):
            assert Path(path) == source.resolve()
            return expected

        def OpenDoc6(self, *_args):
            raise AssertionError("不应重复打开已加载文档")

    assert sw_connect.open_document(FakeSolidWorks(), source) is expected


def test_open_document_falls_back_to_dynamic_proxy(tmp_path, monkeypatch):
    """@brief makepy 拒绝 by-ref VARIANT 时使用动态代理。"""
    source = tmp_path / "part.sldprt"
    source.write_bytes(b"part")
    expected = FakeModel()

    class GeneratedSolidWorks:
        _oleobj_ = object()

        def GetOpenDocumentByName(self, _path):
            return None

        def OpenDoc6(self, *_args):
            raise TypeError("int() argument must not be VARIANT")

    class DynamicSolidWorks:
        def OpenDoc6(self, _path, _doc_type, _options, _configuration, errors, warnings):
            errors.value = 0
            warnings.value = 0
            return expected

    monkeypatch.setattr(
        sw_connect.win32com_client.dynamic,
        "DumbDispatch",
        lambda ole_object, _name: DynamicSolidWorks() if ole_object is GeneratedSolidWorks._oleobj_ else None,
    )

    assert sw_connect.open_document(GeneratedSolidWorks(), source, silent=True) is expected


def test_step_import_falls_back_to_dynamic_loadfile4(tmp_path, monkeypatch):
    """@brief SW2026 LoadFile4 的 by-ref VARIANT 失败时也必须切换动态代理。"""
    source = tmp_path / "complex.step"
    source.write_bytes(b"ISO-10303-21")
    expected = FakeModel()
    import_data = object()

    class GeneratedSolidWorks:
        _oleobj_ = object()

        def GetOpenDocumentByName(self, _path):
            return None

        def GetImportFileData(self, _path):
            return import_data

        def LoadFile4(self, *_args):
            raise TypeError("int() argument must not be VARIANT")

    class DynamicSolidWorks:
        def LoadFile4(self, path, argument, data, errors):
            assert Path(path) == source.resolve()
            assert argument == "r"
            assert data is import_data
            errors.value = 0
            return expected

    monkeypatch.setattr(sw_connect, "ensure_default_templates", lambda _sw: True)
    monkeypatch.setattr(
        sw_connect.win32com_client.dynamic,
        "DumbDispatch",
        lambda ole_object, _name: DynamicSolidWorks()
        if ole_object is GeneratedSolidWorks._oleobj_
        else None,
    )

    assert sw_connect.open_document(GeneratedSolidWorks(), source) is expected


def test_load_codes_of_a_successful_open_reach_the_caller(tmp_path):
    """@brief 成功打开时 OpenDoc6 的错误码与警告码也要交给调用方；复用已打开文档时为零。"""
    source = tmp_path / "assembly.sldasm"
    source.write_bytes(b"assembly")
    model, opened = FakeModel(), []

    class FakeSolidWorks:
        def GetOpenDocumentByName(self, _path):
            return model if opened else None

        def OpenDoc6(self, _path, _doc_type, _options, _configuration, errors, warnings):
            opened.append(1)
            errors.value, warnings.value = 2, 1048576
            return model

    first, second = {}, {}
    assert sw_connect.open_document(FakeSolidWorks(), source, load_report=first) is model
    assert sw_connect.open_document(FakeSolidWorks(), source, load_report=second) is model
    assert first == {"errors": 2, "warnings": 1048576, "reused": False}
    assert second == {"errors": 0, "warnings": 0, "reused": True}
