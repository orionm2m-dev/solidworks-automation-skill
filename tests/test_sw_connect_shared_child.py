"""Дочерний процесс общего шлюза: без привязки к SolidWorks нельзя прицепиться к любому запущенному экземпляру."""
import pytest

from scripts import sw_connect


@pytest.fixture
def shared(monkeypatch):
    monkeypatch.setenv("SOLIDWORKS_MCP_SHARED_CLIENT", "alice")
    monkeypatch.delenv("SOLIDWORKS_MCP_PROCESS_ID", raising=False)

    def no_com(*_args, **_kwargs):
        raise AssertionError("COM must not be touched")

    monkeypatch.setattr(sw_connect.win32com_client, "GetActiveObject", no_com, raising=False)
    monkeypatch.setattr(sw_connect.win32com_client, "Dispatch", no_com, raising=False)
    monkeypatch.setattr(sw_connect, "ensure_solidworks_installed", lambda *a, **k: None, raising=False)


def test_unbound_attach_is_refused_before_com(shared):
    with pytest.raises(sw_connect.SolidWorksConnectionError) as exc:
        sw_connect.connect_solidworks(wait_seconds=1)
    assert "SW_PROCESS_UNBOUND" in str(exc.value)


def test_com_launch_is_refused(shared):
    with pytest.raises(sw_connect.SolidWorksConnectionError) as exc:
        sw_connect.connect_solidworks(launch_new_instance=True, launch_mode="com", wait_seconds=30)
    assert "SW_SHARED_LAUNCH_REQUIRES_EXECUTABLE" in str(exc.value)


def test_strict_target_flags(monkeypatch):
    monkeypatch.delenv("SOLIDWORKS_MCP_SHARED_CLIENT", raising=False)
    monkeypatch.delenv("SOLIDWORKS_MCP_PROCESS_ID", raising=False)
    assert sw_connect.strict_process_target() is False and sw_connect.shared_client() is None
    monkeypatch.setenv("SOLIDWORKS_MCP_SHARED_CLIENT", "bob")
    assert sw_connect.strict_process_target() is True and sw_connect.shared_client() == "bob"
