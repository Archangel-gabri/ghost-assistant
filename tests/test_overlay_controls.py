"""Overlay controls a candidate actually uses during a call: ask, snap, hide, mode."""

import sys
import types
from pathlib import Path

import pytest
from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import QApplication

SRC = Path(__file__).resolve().parent.parent / "src"
sys.path.insert(0, str(SRC))


class FakeWorker(QObject):
    question_detected = Signal(str)
    transcript_received = Signal(str)
    answer_chunk = Signal(str)
    answer_ready = Signal(str)
    status_changed = Signal(str)
    error_occurred = Signal(str)
    metrics = Signal(int, int)
    record_saved = Signal(str)
    finished = Signal()

    def __init__(self, config):
        super().__init__()
        self.config = config
        self.modes = []
        self.snaps = 0
        self.rects = []
        self.asked = []
        self.refreshed = 0
        self.cleanup_complete = True

    def start(self):
        pass

    def stop(self):
        pass

    def wait(self, *args, **kwargs):
        return True

    def set_mode(self, mode):
        self.modes.append(mode)

    def request_screenshot(self):
        self.snaps += 1

    def set_exclude_rect(self, rect):
        self.rects.append(rect)

    def ask_now(self, text=None):
        self.asked.append(text)
        return True

    def refresh_context(self):
        self.refreshed += 1


@pytest.fixture(scope="session")
def qt_app():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("QT_QPA_PLATFORM", "offscreen")
        app = QApplication.instance() or QApplication([])
    return app


@pytest.fixture
def overlay(qt_app, monkeypatch):
    monkeypatch.syspath_prepend(str(SRC))
    import overlay_window

    fake_module = types.ModuleType("worker")
    fake_module.PipelineWorker = FakeWorker
    monkeypatch.setitem(sys.modules, "worker", fake_module)
    monkeypatch.setattr(overlay_window.OverlayWindow, "_setup_tray", lambda self: None)
    monkeypatch.setattr(overlay_window.OverlayWindow, "raise_", lambda self: None)
    return overlay_window


def make(overlay_window, qt_app, config=None):
    window = overlay_window.OverlayWindow(config or {"backend": {"workdir": ""}})
    window._start.setEnabled(True)
    window._on_start()
    return window


def test_a_typed_question_is_sent_immediately(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        window._input.setText("Сколько стоит ваш кластер?")
        window._ask_from_input()
        assert window._worker.asked == ["Сколько стоит ваш кластер?"]
        assert window._input.text() == ""
    finally:
        window._on_stop()


def test_pressing_ask_without_a_listening_worker_explains_why(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""}})
    try:
        window._input.setText("вопрос")
        window._ask_from_input()
        assert "▶" in window._status_lbl.text()
    finally:
        window._quit_close = True
        window.close()


def test_manual_mode_is_visible_on_the_window_and_reaches_the_worker(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        assert window._mode_btn.text() == "Авто"
        window._toggle_mode()
        assert window._mode_btn.text() == "Ручной"
        assert window._worker.modes[-1] == "manual"
        window._toggle_mode()
        assert window._worker.modes[-1] == "auto"
    finally:
        window._on_stop()


def test_the_start_button_hands_the_chosen_mode_to_the_worker(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""},
                                    "behavior": {"mode": "manual"}})
    try:
        window._on_start()
        assert window._worker.modes == ["manual"]
    finally:
        window._on_stop()


def test_screenshot_button_asks_for_one_capture(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        window._snap_now()
        window._snap_now()
        assert window._worker.snaps == 2
    finally:
        window._on_stop()


def test_the_screenshot_is_informed_where_the_overlay_sits(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        window.show()
        qt_app.processEvents()
        window._push_exclude_rect()
        rect = window._worker.rects[-1]
        assert isinstance(rect, tuple) and len(rect) == 4
        assert rect[2] > 0 and rect[3] > 0
        window.hide()
        qt_app.processEvents()
        assert window._worker.rects[-1] is None, "a hidden overlay must not blank the picture"
    finally:
        window._on_stop()


def test_hiding_is_not_quitting(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        window.show()
        window.toggle_hide()
        assert not window.isVisible()
        assert window._worker is not None, "hiding keeps the interview running"
        window.toggle_hide()
        assert window.isVisible()
        window.force_hide()
        assert not window.isVisible()
    finally:
        window._on_stop()


def test_the_spoken_question_shows_up_as_a_caption(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        window._worker.transcript_received.emit("Расскажи про ваш CI/CD")
        qt_app.processEvents()
        assert "CI/CD" in window._caption.text()
    finally:
        window._on_stop()


def test_the_pace_indicator_reports_how_fast_the_answer_came(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        window._worker.metrics.emit(1400, 620)
        qt_app.processEvents()
        assert "0.6 с" in window._pace_lbl.text()
        assert "1.4 с" in window._pace_lbl.text()
        window._worker.metrics.emit(9100, 8900)
        qt_app.processEvents()
        assert "9.1 с" in window._pace_lbl.text()
    finally:
        window._on_stop()


def test_a_saved_record_is_announced_once(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        window._worker.record_saved.emit("/tmp/records/2026-11-23_1410_acme.md")
        qt_app.processEvents()
        assert "2026-11-23_1410_acme" in window._caption.text()
    finally:
        window._on_stop()


def test_stealth_mode_moves_the_window_out_of_the_window_list(overlay, qt_app):
    plain = overlay.OverlayWindow({"backend": {"workdir": ""}})
    hidden = overlay.OverlayWindow({"backend": {"workdir": ""},
                                    "overlay": {"stealth": "bypass"}})
    try:
        assert not plain.windowFlags() & Qt.X11BypassWindowManagerHint
        assert hidden.windowFlags() & Qt.X11BypassWindowManagerHint
        assert hidden.windowFlags() & Qt.WindowStaysOnTopHint
    finally:
        for window in (plain, hidden):
            window._quit_close = True
            window.close()


def test_the_window_title_can_be_disguised(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""},
                                    "overlay": {"title": "Обновление"}})
    try:
        assert window.windowTitle() == "Обновление"
    finally:
        window._quit_close = True
        window.close()


def test_the_profile_button_reload_the_candidates_materials(overlay, qt_app, monkeypatch, tmp_path):
    resume = tmp_path / "resume.md"
    resume.write_text("Опыт: 4 года Python", encoding="utf-8")
    window = make(overlay, qt_app)
    try:
        monkeypatch.setattr(overlay.QFileDialog, "getOpenFileName",
                            lambda *args, **kwargs: (str(resume), ""))
        window._pick_profile()
        assert window._worker.refreshed == 1
        assert window._cfg["context"]["resume"] == str(resume)
        assert "resume" in window._profile_btn.text().lower() or window._profile_btn.text() == "resume"
    finally:
        window._on_stop()


# ── remote commands (the Wayland answer to global hotkeys) ──

def remote(overlay, qt_app, tmp_path):
    socket_path = tmp_path / "ghost.sock"
    window = overlay.OverlayWindow({"backend": {"workdir": ""},
                                    "overlay": {"control_socket": str(socket_path)}})
    window._start.setEnabled(True)
    window._on_start()
    return window, socket_path


def test_the_socket_reports_the_state_of_the_interview(overlay, qt_app, tmp_path):
    from control import send_command
    window, socket_path = remote(overlay, qt_app, tmp_path)
    try:
        state = send_command({"cmd": "status"}, path=str(socket_path), timeout=3)
        assert state["ok"] is True
        assert state["running"] is True
        assert state["mode"] == "auto"
        assert state["socket"] == str(socket_path)
    finally:
        window._on_stop()


def run_one(window):
    """The accept thread needs a moment to queue what we sent."""
    import time

    for _ in range(150):
        if window._control.drain():
            return True
        time.sleep(0.02)
    return False


def fire(socket_path, request):
    """Send without waiting: the answer comes only once the GUI has run it."""
    import json
    import socket

    connection = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    connection.settimeout(3)
    connection.connect(str(socket_path))
    with connection:
        connection.sendall(json.dumps(request).encode() + b"\n")


def test_a_remote_snapshot_reaches_the_worker(overlay, qt_app, tmp_path):
    window, socket_path = remote(overlay, qt_app, tmp_path)
    try:
        fire(socket_path, {"cmd": "snap"})
        assert window._worker.snaps == 0, "commands run on the GUI thread only"
        assert run_one(window)
        assert window._worker.snaps == 1
    finally:
        window._on_stop()


def test_a_remote_key_can_hide_and_show_the_overlay(overlay, qt_app, tmp_path):
    window, socket_path = remote(overlay, qt_app, tmp_path)
    try:
        window.show()
        qt_app.processEvents()
        for _ in range(2):
            fire(socket_path, {"cmd": "hide"})
            assert run_one(window)
            qt_app.processEvents()
            assert window._worker is not None, "a remote hide never ends the interview"
        assert window.isVisible()
    finally:
        window._on_stop()


def test_the_socket_is_left_behind_when_the_interview_ends(overlay, qt_app, tmp_path):
    # 26.11.2026: the channel lives as long as Ghost does (a second launch and the
    # Wayland hotkeys need it); without an interview its commands still fail loudly.
    from control import send_command
    window, socket_path = remote(overlay, qt_app, tmp_path)
    worker = window._worker
    window._on_stop()
    window._on_worker_finished(worker)             # cleanup confirmed
    state = send_command({"cmd": "status"}, path=str(socket_path), timeout=1.0)
    assert state["ok"] is True and state["running"] is False
    assert window._remote_snap()["ok"] is False
    assert window._remote_ask("вопрос")["ok"] is False
    window._quit()
    assert not socket_path.exists()
    assert send_command({"cmd": "status"}, path=str(socket_path), timeout=0.4)["ok"] is False


def test_autostart_starts_the_interview_without_a_click(overlay, qt_app, tmp_path):
    window = overlay.OverlayWindow({"backend": {"workdir": ""},
                                    "overlay": {"autostart": True,
                                                "control_socket": str(tmp_path / "auto.sock")}})
    assert window._autostart_requested()
    assert window._worker is None
    window._autostart()
    try:
        assert window._worker is not None
        window._autostart()
        assert window._worker is not None, "a second autostart must not start a second interview"
    finally:
        window._on_stop()


def test_autostart_is_off_unless_the_owner_asks_for_it(overlay, qt_app):
    plain = overlay.OverlayWindow({"backend": {"workdir": ""}})
    quiet = overlay.OverlayWindow({"backend": {"workdir": ""},
                                   "overlay": {"autostart": False}})
    try:
        assert not plain._autostart_requested()
        assert not quiet._autostart_requested()
        assert plain._worker is None
    finally:
        for window in (plain, quiet):
            window._quit_close = True
            window.close()


# ── the profile chooses the transport; no dropdown may rewrite it ──

HTTP_PROFILE = {"backend": {"provider": "http", "model": "gpt-6.2-sol",
                            "workdir": "",
                            "http_spec": {"base_url": "https://router.example/v1",
                                          "env_key": "ROUTER_KEY", "wire_api": "chat"}},
                "screenshot": {"enabled": False}}


def test_the_http_profile_keeps_its_own_model_and_spec(overlay, qt_app, tmp_path):
    window = overlay.OverlayWindow(dict(HTTP_PROFILE,
                                        overlay={"control_socket": str(tmp_path / "h.sock")}))
    try:
        assert not window._pickers_visible()
        assert window._tool is None and window._model is None
        window._on_start()
        backend = window._cfg["backend"]
        assert backend["provider"] == "http"
        assert backend["model"] == "gpt-6.2-sol"
        expected = HTTP_PROFILE["backend"]["http_spec"]
        assert backend["http_spec"] == expected, "a dropdown must not wipe the transport"
        assert window._worker is not None
    finally:
        window._on_stop()


def test_a_cli_profile_still_shows_the_tool_and_model_choice(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"provider": "claude", "model": "opus",
                                                "workdir": ""}})
    try:
        assert window._pickers_visible()
        assert window._tool is not None and window._model is not None
        assert window._model.currentText() == "opus"
    finally:
        window._quit_close = True
        window.close()


def test_the_owner_can_force_the_pickers_back(overlay, qt_app):
    window = overlay.OverlayWindow(dict(HTTP_PROFILE, overlay={"pickers": True}))
    try:
        assert window._pickers_visible()
        assert window._tool is not None
    finally:
        window._quit_close = True
        window.close()


def test_named_keys_are_parsed_the_way_xlib_spells_them(qt_app):
    XK = pytest.importorskip("Xlib.XK", reason="python-xlib is not in the minimal CI set")
    from hotkeys import Hotkeys

    parsed = Hotkeys._parse("Ctrl+Return")
    assert parsed is not None, "Ctrl+Enter is the default ask key"
    assert parsed == (XK.XK_Return, 0x4)
    assert Hotkeys._parse("Ctrl+Shift+F12") is not None
    assert Hotkeys._parse("Ctrl+Shift+S")[0] == ord("S")
    assert Hotkeys._parse("Ctrl+Shift+НеКлавиша") is None


# ── the glass look (26.11.2026) ──

def _close(window):
    window._quit_close = True
    window.close()


def test_only_the_run_button_that_applies_is_shown(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""}})
    try:
        assert not window._start.isHidden() and window._stop.isHidden()
        window._start.setEnabled(True)
        window._on_start()
        assert window._start.isHidden() and not window._stop.isHidden()
        worker = window._worker
        window._on_stop()
        # Until the worker confirms cleanup, Start is back in place but locked.
        assert not window._start.isHidden() and window._stop.isHidden()
        assert not window._start.isEnabled()
        window._on_worker_finished(worker)
        assert window._start.isEnabled()
    finally:
        _close(window)


def test_every_tool_on_the_bar_says_what_it_does(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""}})
    try:
        labels = [b.text().strip() for b in (window._snap_btn, window._hide_btn, window._settings)]
        assert labels == ["Снимок", "Скрыть", "Настройки"]
        assert window._ask_btn.accessibleName() == "Спросить"
    finally:
        _close(window)


def test_an_unknown_theme_falls_back_to_the_default(overlay, qt_app):
    assert overlay.theme("нет такой") is overlay.THEMES[overlay.DEFAULT_THEME]
    window = overlay.OverlayWindow({"backend": {"workdir": ""}, "overlay": {"theme": "dark"}})
    try:
        assert window._t is overlay.THEMES["dark"]
    finally:
        _close(window)


def test_the_blur_region_stays_inside_the_rounded_glass(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""}})
    try:
        window.resize(800, 300)
        body = window._body_rect()
        rects = window._blur_rects()
        assert rects
        for x, y, w, h in rects:
            assert x >= body.x() - 1 and y >= body.y() - 1
            assert x + w <= body.right() + 1 and y + h <= body.bottom() + 1
        # The corners are cut, so the outermost strips are narrower than the glass.
        assert min(w for _, _, w, _ in rects) < body.width() - 10
        # On a HiDPI screen the region is in device pixels.
        assert window._blur_rects(2.0)[-1][2] == pytest.approx(2 * rects[-1][2], abs=1)
    finally:
        _close(window)


def test_the_header_does_not_jump_when_the_state_changes(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""}})
    try:
        window.resize(1000, 284)
        window.show()
        qt_app.processEvents()
        group = window._mode_btn.parentWidget()

        def place():
            qt_app.processEvents()
            run = window._stop if window._stop.isVisible() else window._start
            return group.geometry().getRect(), run.geometry().getRect(), window._input.geometry().getRect()

        idle = place()
        window._start.setEnabled(True)
        window._on_start()
        assert place() == idle, "Start → Stop moved the controls"
        window._toggle_mode()
        assert place() == idle, "Авто → Ручной moved the controls"
        long_error = "Роутер не ответил: " + "очень длинное сообщение " * 20
        window._status_lbl.setText(long_error)
        assert place() == idle, "a long status pushed the controls"
        assert window._status_lbl.text() == long_error, "the status keeps the whole message"
        worker = window._worker
        window._on_stop()
        window._on_worker_finished(worker)  # a shown window that refuses to close blocks quit()
    finally:
        _close(window)


def test_listening_replaces_the_start_hint(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""}})
    try:
        assert "Нажми" in window._answer_area.toPlainText()
        window._on_status("listening")
        assert "Слушаю" in window._answer_area.toPlainText()
    finally:
        _close(window)


# ── settings, snapshot and blur (26.11.2026, second pass) ──

def test_the_blur_region_has_no_gaps_on_a_125_percent_screen(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""}})
    try:
        window.resize(1208, 284)
        rects = sorted(window._blur_rects(1.25), key=lambda r: r[1])
        rows = []
        for _x, y, _w, h in rects:
            rows.extend(range(y, y + h))
        assert rows == list(range(rows[0], rows[-1] + 1)), "every device row is blurred exactly once"
    finally:
        _close(window)


def test_settings_open_in_place_of_the_answer_and_close_again(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"workdir": ""}})
    try:
        assert window._pages.currentIndex() == 0
        window._settings.click()
        assert window._pages.currentIndex() == 1 and window._settings.isChecked()
        window._settings.click()
        assert window._pages.currentIndex() == 0 and not window._settings.isChecked()
    finally:
        _close(window)


def test_choosing_a_model_changes_only_the_model_and_is_remembered(overlay, qt_app, tmp_path):
    profile = {"backend": dict(HTTP_PROFILE["backend"], http_spec=dict(HTTP_PROFILE["backend"]["http_spec"])),
               "overlay": {"control_socket": str(tmp_path / "m.sock")}}
    window = overlay.OverlayWindow(profile)
    try:
        assert window._model_btn.text() == "Модель: gpt-6.2-sol"
        window._on_models(["gpt-6.1-sol", "gpt-6.2-sol", "gpt-6-luna"])
        index = window._http_model.findText("gpt-6-luna")
        window._http_model.setCurrentIndex(index)
        window._choose_http_model(index)
        assert window._cfg["backend"]["model"] == "gpt-6-luna"
        assert window._cfg["backend"]["http_spec"] == HTTP_PROFILE["backend"]["http_spec"]
        assert window._model_btn.text() == "Модель: gpt-6-luna"
    finally:
        _close(window)
    again = overlay.OverlayWindow({"backend": dict(HTTP_PROFILE["backend"]),
                                   "overlay": {"control_socket": str(tmp_path / "m2.sock")}})
    try:
        assert again._cfg["backend"]["model"] == "gpt-6-luna", "the choice survives a restart"
    finally:
        _close(again)


def test_the_mode_segments_and_the_header_switch_agree(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        assert window._mode_auto_seg.isChecked() and not window._mode_manual_seg.isChecked()
        window._mode_manual_seg.click()
        assert window._mode_btn.text() == "Ручной" and window._worker.modes[-1] == "manual"
        window._toggle_mode()
        assert window._mode_auto_seg.isChecked() and window._mode_btn.text() == "Авто"
    finally:
        worker = window._worker
        window._on_stop()
        window._on_worker_finished(worker)
        _close(window)


def test_the_snapshot_button_asks_about_the_screen_at_once(overlay, qt_app):
    window = make(overlay, qt_app)
    try:
        window._snap_btn.click()
        assert window._worker.snaps == 1
        assert window._worker.asked[-1] == overlay.SNAP_QUESTION
        window._input.setText("Что не так с этим запросом?")
        window._snap_btn.click()
        assert window._worker.asked[-1] == "Что не так с этим запросом?"
        assert window._input.text() == ""
    finally:
        worker = window._worker
        window._on_stop()
        window._on_worker_finished(worker)
        _close(window)


def test_the_footer_says_what_its_buttons_are(overlay, qt_app):
    window = overlay.OverlayWindow({"backend": {"provider": "http", "model": "gpt-6.2-sol",
                                                "workdir": ""}})
    try:
        assert window._profile_btn.text() == "Резюме: не выбрано"
        assert window._model_btn.text() == "Модель: gpt-6.2-sol"
        assert window._folder_btn.isHidden(), "an HTTP model never reads the project folder"
    finally:
        _close(window)


def test_the_capture_switch_is_saved_and_reaches_kwin(overlay, qt_app, monkeypatch):
    import kwin_exclude

    calls = []
    monkeypatch.setattr(kwin_exclude, "supported", lambda: True)
    monkeypatch.setattr(kwin_exclude, "set_excluded_async", lambda flag=True: calls.append(flag))
    monkeypatch.setattr(overlay.QApplication, "platformName", staticmethod(lambda: "xcb"))
    window = overlay.OverlayWindow({"backend": {"workdir": ""}})
    try:
        assert window._capture_switch.isChecked(), "hidden from the call by default"
        window._capture_switch.click()
        assert calls[-1] is False and overlay.load_choices()["hide_from_capture"] is False
        window._capture_switch.click()
        assert calls[-1] is True
    finally:
        _close(window)
