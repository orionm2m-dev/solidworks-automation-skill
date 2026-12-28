"""Text property of a second interface, read through the table of methods of a real COM object of Windows."""
import os

import pytest

pythoncom = pytest.importorskip("pythoncom", reason="needs pywin32")
comtypes = pytest.importorskip("comtypes")
import pywintypes  # noqa: E402
from win32com.client import Dispatch  # noqa: E402

from scripts import sw_early_text as early  # noqa: E402

SCRIPT_HOST = ("{F935DC20-1CF0-11D0-ADB9-00C04FD58A0B}", 1)  # type library of WScript.Shell
SHELL3 = "{41904400-BE18-11D3-A28B-00104BD35090}"  # IWshShell3


@pytest.fixture(scope="module")
def shell():
    try:
        pythoncom.LoadRegTypeLib(pywintypes.IID(SCRIPT_HOST[0]), 1, 0, 0)
        return Dispatch("WScript.Shell")
    except pythoncom.com_error as exc:
        pytest.skip(f"Windows Script Host is not available: {exc}")


def test_text_is_read_and_the_interface_class_is_made_once(shell):
    folder = shell.CurrentDirectory
    assert folder and os.path.isdir(folder)
    for _ in range(50):
        assert early.read_text(shell, SCRIPT_HOST, SHELL3, "CurrentDirectory") == folder
    assert early._interface(SHELL3) is early._interface(SHELL3)


@pytest.mark.parametrize("library,name,error,text", [
    (SCRIPT_HOST, "NoSuchName", AttributeError, "NoSuchName is not in interface"),
    (SCRIPT_HOST, "Environment", TypeError, "not a plain text property"),  # has an argument
    (SCRIPT_HOST, "Run", AttributeError, "Run is not in interface"),  # a method
])
def test_other_members_are_refused(shell, library, name, error, text):
    with pytest.raises(error, match=text):
        early.read_text(shell, library, SHELL3, name)


def test_another_version_of_the_library_or_another_interface_is_an_error(shell):
    with pytest.raises((RuntimeError, pythoncom.com_error)):
        early.read_text(shell, (SCRIPT_HOST[0], 77), SHELL3, "CurrentDirectory")
    with pytest.raises(comtypes.COMError):  # the offset is known, but the object has no such interface
        early.read_text(pythoncom.CoCreateInstance("Scripting.Dictionary", None, pythoncom.CLSCTX_INPROC_SERVER, pythoncom.IID_IDispatch),
                        SCRIPT_HOST, SHELL3, "CurrentDirectory")
