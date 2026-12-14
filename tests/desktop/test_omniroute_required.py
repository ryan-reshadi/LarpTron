"""Desktop startup must name a missing OmniRoute, not crash with a traceback."""

from __future__ import annotations

import types

import pytest

from ultron import ultron_desktop as desktop


def test_missing_omniroute_raises_clear_error(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(desktop, "_port_open", lambda port: False)

    with pytest.raises(desktop.DesktopStartupError) as error:
        desktop._require_omniroute()

    message = str(error.value)
    assert "OmniRoute is not installed" in message
    assert str(tmp_path / "npm" / "omniroute.cmd") in message
    assert "port 20128" in message


def test_installed_launcher_is_accepted(monkeypatch, tmp_path):
    launcher = tmp_path / "npm" / "omniroute.cmd"
    launcher.parent.mkdir()
    launcher.write_text("@echo off\n", encoding="utf-8")
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(desktop, "_port_open", lambda port: False)

    desktop._require_omniroute()


def test_running_omniroute_needs_no_launcher(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(desktop, "_port_open", lambda port: port == 20128)

    desktop._require_omniroute()


def test_ensure_services_stops_before_starting_anything(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path))
    monkeypatch.setattr(desktop, "_port_open", lambda port: False)
    started = []
    monkeypatch.setattr(
        desktop.subprocess,
        "Popen",
        lambda *args, **kwargs: started.append(args),
    )

    with pytest.raises(desktop.DesktopStartupError) as error:
        desktop.ensure_services()

    assert started == []
    assert str(tmp_path / "npm" / "omniroute.cmd") in str(error.value)


def test_main_reports_missing_omniroute_and_exits(monkeypatch, tmp_path):
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    monkeypatch.setattr(desktop, "HOME_DIR", tmp_path)
    monkeypatch.setattr(desktop, "load_env", lambda: None)
    monkeypatch.setattr(desktop, "_port_open", lambda port: False)
    shown = []
    monkeypatch.setattr(desktop, "_show_startup_error", shown.append)

    class Kernel32:
        def CreateMutexW(self, *args):
            return 1

        def GetLastError(self):
            return 0

    fake_ctypes = types.SimpleNamespace(
        windll=types.SimpleNamespace(kernel32=Kernel32())
    )
    monkeypatch.setattr(desktop, "ctypes", fake_ctypes)

    with pytest.raises(SystemExit) as stopped:
        desktop.main()

    assert stopped.value.code == 1
    assert shown
    assert "OmniRoute is not installed" in shown[0]


def test_show_startup_error_survives_missing_stderr(monkeypatch):
    class User32:
        def MessageBoxW(self, *args):
            raise OSError("dialog failed")

    fake_ctypes = types.SimpleNamespace(
        windll=types.SimpleNamespace(user32=User32())
    )
    monkeypatch.setattr(desktop, "ctypes", fake_ctypes)
    monkeypatch.setattr(desktop.sys, "stderr", None)

    desktop._show_startup_error("boom")
