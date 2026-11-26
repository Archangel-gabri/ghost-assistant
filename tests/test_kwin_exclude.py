"""The KWin script that keeps Ghost out of screen sharing — without a real KWin."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

import kwin_exclude  # noqa: E402


def test_the_script_targets_our_process_only():
    text = kwin_exclude.script_text(4242, True)
    assert "w.pid === 4242" in text
    assert "excludeFromCapture = true" in text
    assert "excludeFromCapture = false" in kwin_exclude.script_text(4242, False)


def test_the_script_file_is_handed_to_kwin_and_removed(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    seen = []

    def runner(path, name):
        seen.append((Path(path).read_text(), name))

    assert kwin_exclude.set_excluded(True, pid=7, runner=runner) is True
    assert "w.pid === 7" in seen[0][0] and seen[0][1] == "ghost-exclude-7"
    assert list(tmp_path.iterdir()) == [], "no script left behind"


def test_without_kwin_the_overlay_carries_on(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    def broken(_path, _name):
        raise ConnectionRefusedError

    assert kwin_exclude.set_excluded(True, pid=7, runner=broken) is False


def test_only_a_kde_session_is_asked(monkeypatch):
    monkeypatch.setenv("DBUS_SESSION_BUS_ADDRESS", "unix:path=/run/user/1/bus")
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "GNOME")
    assert kwin_exclude.supported() is False
    monkeypatch.setenv("XDG_CURRENT_DESKTOP", "KDE")
    assert kwin_exclude.supported() is True


def test_icon_files_live_in_a_private_folder_not_tmp(monkeypatch, tmp_path):
    import icons

    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setenv("HOME", str(tmp_path))
    path = Path(icons.icon_file("chevron-down", "#123456"))
    assert path.parent == tmp_path / ".cache" / "ghost-icons"
    assert "#123456" in path.read_text()
    assert oct(path.parent.stat().st_mode & 0o777) == "0o700"
