"""
overlay_window.py — Ghost overlay in a Glass OS / iOS aesthetic.

Light frosted-glass bar pinned to the bottom of the screen:
controls + answer + history. Tool and model selectors are data-driven from
tools.yaml (see utils.load_tools).
"""

import logging
import os
import time
from pathlib import Path
from collections import deque
from typing import Optional

from PySide6.QtCore import QObject, Qt, QSize, Slot, QTimer
from PySide6.QtGui import (
    QPainter, QColor, QPen, QLinearGradient, QBrush, QTextCursor,
    QTextCharFormat, QKeySequence, QShortcut,
)
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QApplication,
    QPushButton, QLabel, QTextEdit, QComboBox, QFileDialog, QLineEdit,
)

from utils import load_tools
from icons import icon
from cli_contract import CLIContractError, codex_isolation_args

# В Qt6 перечисление переехало внутрь QTextCursor.MoveOperation. Держим ссылку
# одной константой: обращение по старому пути роняло приложение на первом ответе.
_CURSOR_END = QTextCursor.MoveOperation.End

logger = logging.getLogger("overlay")
PROJECT_ROOT = Path(__file__).resolve().parent

# ── geometry ──
WIN_HEIGHT = 250
WIN_WIDTH_RATIO = 0.66
WIN_MIN_WIDTH = 360
WIN_MIN_HEIGHT = 130
WIN_PADDING_BOTTOM = 16
RADIUS = 24
EDGE_DETECT_MARGIN = 8

# ── Glass OS light palette ──
GLASS_TOP = QColor(252, 252, 254, 208)     # frosted white (top of gradient)
GLASS_BOTTOM = QColor(238, 239, 244, 196)  # subtle grey (bottom of gradient)
GLASS_BORDER = QColor(255, 255, 255, 180)  # bright hairline
GLASS_SHADOW = QColor(0, 0, 0, 28)         # faint outer hairline

ACCENT = "#0a84ff"      # iOS blue
GREEN = "#34c759"       # iOS green
RED = "#ff3b30"         # iOS red
TEXT = "#1d1d1f"        # near-black
TEXT_2 = "#6e6e73"      # iOS secondary grey
CTRL_BG = "rgba(255,255,255,0.55)"
CTRL_BG_HOVER = "rgba(255,255,255,0.85)"
CTRL_BORDER = "rgba(0,0,0,0.08)"
FONT = ('font-family: "SF Pro Display", "SF Pro Text", -apple-system, '
        '"Inter", "Segoe UI", sans-serif;')


class _WorkerRelay(QObject):
    """Receive queued signals on the GUI thread for exactly one worker run."""

    def __init__(self, window, worker, generation):
        super().__init__(window)
        self._window = window
        self._worker = worker
        self._generation = generation

    def _dispatch(self, handler, text):
        window = self._window
        if window._worker is self._worker and window._generation == self._generation:
            handler(text)

    @Slot(str)
    def question(self, text):
        self._dispatch(self._window._on_question, text)

    @Slot(str)
    def chunk(self, text):
        self._dispatch(self._window._on_answer_chunk, text)

    @Slot(str)
    def answer(self, text):
        self._dispatch(self._window._on_answer, text)

    @Slot(str)
    def status(self, text):
        self._dispatch(self._window._on_status, text)

    @Slot(str)
    def error(self, text):
        self._dispatch(self._window._on_error, text)

    @Slot(str)
    def transcript(self, text):
        self._dispatch(self._window._on_transcript, text)

    @Slot(int, int)
    def metrics(self, total_ms, first_ms):
        window = self._window
        if window._worker is self._worker and window._generation == self._generation:
            window._on_metrics(total_ms, first_ms)

    @Slot(str)
    def record(self, path):
        self._window._on_record_saved(path)

    @Slot()
    def finished(self):
        # Stop invalidates the generation before this final cleanup notification.
        self._window._on_worker_finished(self._worker)


class OverlayWindow(QWidget):
    """Frosted-glass bottom bar."""

    def __init__(self, config: dict = None, parent=None):
        super().__init__(parent)
        self._cfg = config or {}
        self._worker = None
        self._worker_relay = None
        self._generation = 0
        self._stopping = False
        self._cleanup_failed = False
        self._history = deque(maxlen=6)
        self._tray = None
        self._quit_close = False
        self._has_content = False
        self._got_chunks = False
        self._answer_start = None
        self._answer_pending = False
        self._tools = [dict(tool, models=list(tool.get("models", []))) for tool in load_tools()]
        self._initial_tool_index = self._restore_backend_selection()

        self._hidden_by_user = False
        self._hotkeys = None
        self._control = None
        self._shortcuts = []
        self._hotkey_timer = None
        self._mode = "auto"
        self._mode_btn = None
        overlay_cfg = self._cfg.setdefault("overlay", {})
        self.setWindowTitle(str(overlay_cfg.get("title", "Ghost")))
        self.setWindowFlags(self._window_flags(str(overlay_cfg.get("stealth", "none"))))
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        self._build_ui()
        self._position()
        self._setup_tray()
        if self._autostart_requested():
            QTimer.singleShot(300, self._autostart)

    def _autostart_requested(self) -> bool:
        return str((self._cfg.get("overlay") or {}).get("autostart", "")).lower() \
            in {"1", "true", "yes", "on"}

    def _autostart(self):
        """No click before the interview: overlay.autostart starts listening."""
        if self._worker is None and not self._stopping:
            self._on_start()

    # ── window layer ──

    @staticmethod
    def _window_flags(stealth: str):
        """Tool window by default; "bypass" drops it off the window manager entirely."""
        flags = (Qt.Tool | Qt.FramelessWindowHint | Qt.WindowStaysOnTopHint
                 | Qt.NoDropShadowWindowHint)
        if stealth in {"bypass", "override"}:
            return flags | Qt.X11BypassWindowManagerHint
        return flags

    # ── positioning ──

    def _position(self):
        s = QApplication.primaryScreen()
        if not s:
            return
        g = s.availableGeometry()
        w = int(g.width() * WIN_WIDTH_RATIO)
        h = WIN_HEIGHT
        x = g.x() + (g.width() - w) // 2
        y = g.y() + g.height() - h - WIN_PADDING_BOTTOM
        self.setMinimumSize(WIN_MIN_WIDTH, WIN_MIN_HEIGHT)
        self.resize(w, h)
        self.move(x, y)
        logger.info(f"Overlay: {w}x{h}+{x}+{y}")

    # ── UI ──

    def _build_ui(self):
        outer = QVBoxLayout(self)
        outer.setContentsMargins(18, 14, 18, 12)
        outer.setSpacing(8)

        # ── top row ──
        top = QHBoxLayout()
        top.setSpacing(8)

        wd = self._cfg.get("backend", {}).get("workdir", "")
        self._folder_btn = QPushButton("  " + (self._short_path(wd) or "Проект"))
        self._folder_btn.setIcon(icon("folder", TEXT_2, 17))
        self._folder_btn.setIconSize(QSize(17, 17))
        self._folder_btn.setStyleSheet(self._chip_style())
        self._folder_btn.setToolTip(wd or "Выбрать папку проекта")
        self._folder_btn.clicked.connect(self._pick_folder)
        top.addWidget(self._folder_btn)

        top.addStretch()

        # Tool and model pickers belong to the CLI adapters. With the HTTP
        # profile the config already says which model answers, and a dropdown
        # that silently rewrites it is how an interview loses its transport.
        if not self._pickers_visible():
            self._tool = None
            self._model = None
        else:
            self._build_backend_pickers(top)

        # screenshot toggle (pill)
        self._scr = QPushButton()
        self._scr.setCheckable(True)
        self._scr.setChecked(self._cfg.get("screenshot", {}).get("enabled", True))
        self._scr.setIcon(icon("camera", ACCENT if self._scr.isChecked() else "#8e8e93", 18))
        self._scr.setIconSize(QSize(18, 18))
        self._scr.setToolTip("Захват экрана для вопросов по коду")
        self._scr.setStyleSheet(self._toggle_style())
        self._scr.toggled.connect(
            lambda on: self._scr.setIcon(icon("camera", ACCENT if on else "#8e8e93", 18)))
        top.addWidget(self._scr)

        # settings
        self._settings = QPushButton()
        self._settings.setIcon(icon("gear", TEXT_2, 18))
        self._settings.setIconSize(QSize(18, 18))
        self._settings.setToolTip("Изменить инструменты (tools.yaml)")
        self._settings.setStyleSheet(self._icon_style())
        self._settings.clicked.connect(self._open_settings)
        top.addWidget(self._settings)

        # start / stop
        self._start = QPushButton()
        self._start.setIcon(icon("play", "#ffffff", 16))
        self._start.setIconSize(QSize(16, 16))
        self._start.setToolTip("Начать слушать")
        self._start.setStyleSheet(self._primary_style(ACCENT))
        self._start.clicked.connect(self._on_start)
        top.addWidget(self._start)

        self._stop = QPushButton()
        self._stop.setIcon(icon("stop", "#ffffff", 15))
        self._stop.setIconSize(QSize(15, 15))
        self._stop.setEnabled(False)
        self._stop.setToolTip("Остановить")
        self._stop.setStyleSheet(self._primary_style(RED))
        self._stop.clicked.connect(self._on_stop)
        top.addWidget(self._stop)

        outer.addLayout(top)

        # ── answer area ──
        self._answer_area = QTextEdit()
        self._answer_area.setReadOnly(True)
        self._answer_area.setStyleSheet(f"""
            QTextEdit {{
                background: rgba(255,255,255,0.45);
                border: 1px solid rgba(255,255,255,0.6);
                border-radius: 16px; padding: 10px 12px;
                font-size: 14px; color: {TEXT}; {FONT}
            }}
            QScrollBar:vertical {{ background: transparent; width: 6px; margin: 4px; }}
            QScrollBar::handle:vertical {{
                background: rgba(0,0,0,0.18); border-radius: 3px; min-height: 24px;
            }}
            QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
        """)
        self._answer_area.setHtml(self._welcome_html())
        outer.addWidget(self._answer_area, 1)

        # ── what the interviewer said, and the typed question ──
        caption_row = QHBoxLayout()
        caption_row.setSpacing(8)
        self._caption = QLabel("")
        self._caption.setStyleSheet(f"color: {TEXT_2}; font-size: 11px; {FONT}")
        caption_row.addWidget(self._caption, 1)
        self._pace_lbl = QLabel("")
        self._pace_lbl.setStyleSheet(f"color: {GREEN}; font-size: 11px; {FONT}")
        caption_row.addWidget(self._pace_lbl)
        outer.addLayout(caption_row)

        ask_row = QHBoxLayout()
        ask_row.setSpacing(8)
        self._input = QLineEdit()
        self._input.setPlaceholderText("Вопрос или задача — Enter спрашивает, Esc прячет")
        self._input.setStyleSheet(f"""
            QLineEdit {{
                background: {CTRL_BG}; border: 1px solid {CTRL_BORDER};
                border-radius: 13px; padding: 6px 12px; color: {TEXT};
                font-size: 13px; {FONT}
            }}
        """)
        self._input.returnPressed.connect(self._ask_from_input)
        ask_row.addWidget(self._input, 1)

        self._ask_btn = QPushButton("Спросить")
        self._ask_btn.setStyleSheet(self._primary_style(GREEN))
        self._ask_btn.setToolTip("Спросить сейчас (Ctrl+Enter)")
        self._ask_btn.clicked.connect(self._ask_from_input)
        ask_row.addWidget(self._ask_btn)
        outer.addLayout(ask_row)

        # ── status row ──
        status_row = QHBoxLayout()
        status_row.setSpacing(8)

        self._mode_btn = QPushButton()
        self._mode_btn.setCheckable(True)
        self._mode_btn.setStyleSheet(self._toggle_style())
        self._mode_btn.clicked.connect(self._toggle_mode)
        status_row.addWidget(self._mode_btn)
        self._set_mode_ui(str(self._cfg.get("behavior", {}).get("mode", "auto")))

        self._snap_btn = QPushButton()
        self._snap_btn.setIcon(icon("camera", "#8e8e93", 18))
        self._snap_btn.setIconSize(QSize(18, 18))
        self._snap_btn.setStyleSheet(self._icon_style())
        self._snap_btn.setToolTip("Снять экран к следующему ответу (Ctrl+Shift+S)")
        self._snap_btn.clicked.connect(self._snap_now)
        status_row.addWidget(self._snap_btn)

        self._hide_btn = QPushButton()
        self._hide_btn.setIcon(icon("eye", "#8e8e93", 18))
        self._hide_btn.setIconSize(QSize(18, 18))
        self._hide_btn.setStyleSheet(self._icon_style())
        self._hide_btn.setToolTip("Скрыть оверлей (Ctrl+Shift+H)")
        self._hide_btn.clicked.connect(self.toggle_hide)
        status_row.addWidget(self._hide_btn)

        self._profile_btn = QPushButton("Профиль")
        self._profile_btn.setStyleSheet(self._chip_style())
        self._profile_btn.setToolTip("Резюме и вакансия, по которым отвечают")
        self._profile_btn.clicked.connect(self._pick_profile)
        status_row.addWidget(self._profile_btn)

        self._status_lbl = QLabel(self._stt_badge())
        self._status_lbl.setAlignment(Qt.AlignCenter)
        self._status_lbl.setStyleSheet(f"color: {TEXT_2}; font-size: 11px; {FONT}")
        status_row.addWidget(self._status_lbl, 1)
        outer.addLayout(status_row)

        self._setup_hotkeys()

    # ── style helpers ──

    def _chip_style(self):
        return f"""
            QPushButton {{
                background: {CTRL_BG}; border: 1px solid {CTRL_BORDER};
                border-radius: 13px; padding: 5px 12px; color: {TEXT};
                font-size: 12px; font-weight: 500; {FONT}
            }}
            QPushButton:hover {{ background: {CTRL_BG_HOVER}; }}
        """

    def _combo_style(self):
        return f"""
            QComboBox {{
                background: {CTRL_BG}; border: 1px solid {CTRL_BORDER};
                border-radius: 12px; padding: 5px 10px; color: {TEXT};
                font-size: 12px; font-weight: 500; {FONT}
            }}
            QComboBox:hover {{ background: {CTRL_BG_HOVER}; }}
            QComboBox::drop-down {{ border: none; width: 16px; }}
            QComboBox QAbstractItemView {{
                background: #fbfbfd; color: {TEXT}; border: 1px solid {CTRL_BORDER};
                border-radius: 12px; padding: 4px; outline: none;
                selection-background-color: {ACCENT}; selection-color: white;
            }}
        """

    def _toggle_style(self):
        return f"""
            QPushButton {{
                background: {CTRL_BG}; border: 1px solid {CTRL_BORDER};
                border-radius: 13px; padding: 5px 9px; font-size: 13px; {FONT}
            }}
            QPushButton:hover {{ background: {CTRL_BG_HOVER}; }}
            QPushButton:checked {{
                background: rgba(10,132,255,0.18);
                border: 1px solid rgba(10,132,255,0.5);
            }}
        """

    def _icon_style(self):
        return f"""
            QPushButton {{
                background: {CTRL_BG}; border: 1px solid {CTRL_BORDER};
                border-radius: 13px; padding: 5px 9px; color: {TEXT_2};
                font-size: 14px; {FONT}
            }}
            QPushButton:hover {{ background: {CTRL_BG_HOVER}; }}
        """

    def _primary_style(self, color):
        return f"""
            QPushButton {{
                background: {color}; border: none; border-radius: 13px;
                padding: 5px 14px; color: white; font-size: 13px;
                font-weight: 600; {FONT}
            }}
            QPushButton:hover {{ background: {color}; }}
            QPushButton:disabled {{ background: rgba(0,0,0,0.12); color: rgba(0,0,0,0.3); }}
        """

    # ── content helpers ──

    @staticmethod
    def _short_path(p: str) -> str:
        if not p:
            return ""
        p = p.rstrip("/")
        return "…/" + "/".join(p.split("/")[-2:]) if p.count("/") > 2 else p

    def _welcome_html(self):
        return (f'<p style="color:{ACCENT};text-align:center;font-size:14px;">'
                f'✦ Готово — нажми ▶, чтобы слушать</p>')

    def _stt_badge(self):
        stt = "Groq ⚡" if os.environ.get("GROQ_API_KEY") else "локально"
        return f"STT: {stt}"

    # ── data-driven tool/model ──

    def _pickers_visible(self) -> bool:
        configured = (self._cfg.get("overlay") or {}).get("pickers")
        if configured is not None:
            return bool(configured)
        provider = str((self._cfg.get("backend") or {}).get("provider", "claude")).lower()
        return provider != "http"

    def _build_backend_pickers(self, top):
        self._tool = QComboBox()
        self._tool.addItems([t["label"] for t in self._tools])
        self._tool.setCurrentIndex(self._initial_tool_index)
        self._tool.setStyleSheet(self._combo_style())
        self._tool.currentIndexChanged.connect(self._on_tool_changed)
        top.addWidget(self._tool)

        self._model = QComboBox()
        self._model.setMinimumWidth(118)
        self._model.setStyleSheet(self._combo_style())
        top.addWidget(self._model)
        self._refresh_models()
        configured_model = self._cfg.get("backend", {}).get("model")
        if isinstance(configured_model, str) and configured_model:
            self._model.setCurrentText(configured_model)

    def _restore_backend_selection(self) -> int:
        """Retain an explicit backend even if it is absent from tools.yaml."""
        backend = self._cfg.get("backend", {})
        provider = backend.get("provider", "claude")
        model = backend.get("model")
        for index, tool in enumerate(self._tools):
            if tool.get("provider") != provider:
                continue
            if provider == "codex" and tool.get("codex_provider_spec") != backend.get("codex_provider_spec"):
                continue
            if provider == "generic" and tool.get("command") != backend.get("command"):
                continue
            configured_spec = backend.get("http_spec")
            if provider == "http" and tool.get("http_spec") not in (None, {}, configured_spec):
                continue
            if provider == "codex":
                # Python equality considers 1 == True. Keep the original
                # metadata so strict preflight still rejects an invalid type.
                tool["codex_provider_spec"] = backend.get("codex_provider_spec")
            if provider == "http":
                tool["http_spec"] = configured_spec or tool.get("http_spec")
            if isinstance(model, str) and model and model not in tool["models"]:
                tool["models"].append(model)
            return index
        # A transient entry preserves the configured metadata in memory; it
        # does not migrate config or make a different provider the fallback.
        self._tools.append({
            "id": "__configured_backend__",
            "label": "Codex (configured)" if provider == "codex" else "Configured backend",
            "provider": provider,
            "models": [model if isinstance(model, str) and model else ("sonnet" if provider == "claude" else "")],
            "command": backend.get("command"),
            "codex_provider_spec": backend.get("codex_provider_spec"),
            "http_spec": backend.get("http_spec"),
        })
        return len(self._tools) - 1

    def _current_tool(self) -> dict:
        if self._tool is None:
            backend = self._cfg.get("backend", {})
            return {"id": "__profile__", "label": str(backend.get("provider", "")),
                    "provider": backend.get("provider"), "models": [backend.get("model") or ""],
                    "http_spec": backend.get("http_spec")}
        idx = self._tool.currentIndex()
        return self._tools[idx] if 0 <= idx < len(self._tools) else self._tools[0]

    def _refresh_models(self):
        if self._model is None:
            return
        self._model.clear()
        self._model.addItems([str(m) for m in self._current_tool().get("models", [])])

    def _on_tool_changed(self, _idx):
        self._refresh_models()

    # ── folder / settings ──

    def _pick_folder(self):
        start = self._cfg.get("backend", {}).get("workdir") or os.path.expanduser("~")
        d = QFileDialog.getExistingDirectory(self, "Папка проекта", start)
        if d:
            self._folder_btn.setText("📁  " + self._short_path(d))
            self._folder_btn.setToolTip(d)
            self._cfg.setdefault("backend", {})["workdir"] = d

    def _open_settings(self):
        import subprocess
        path = PROJECT_ROOT / "tools.yaml"
        try:
            subprocess.Popen(["xdg-open", str(path)])
        except Exception as e:
            logger.warning(f"cannot open tools.yaml: {e}")

    # ── tray ──

    def _setup_tray(self):
        from tray_icon import TrayIcon
        self._tray = TrayIcon(QApplication.instance(), self._show, self._quit)
        self._tray.setup()

    def _show(self):
        self.show()
        self.raise_()

    def _quit(self):
        self._quit_close = True
        self._teardown_hotkeys()
        self._on_stop()
        if self._worker is None:
            self._finish_close()

    def _finish_close(self):
        if self._tray:
            self._tray.dispose()
            self._tray = None
        if self.close():
            QApplication.quit()

    def closeEvent(self, e):
        if self._quit_close:
            if self._worker is None:
                e.accept()
            else:
                e.ignore()
            return
        self.hide()
        e.ignore()

    # ── start / stop ──

    def _on_start(self):
        if self._worker is not None or self._quit_close:
            return
        tool = self._current_tool()
        be = self._cfg.setdefault("backend", {})
        if self._model is None:
            model = str(be.get("model") or "")
        else:
            model = self._model.currentText()
        if tool.get("provider") == "codex":
            try:
                codex_isolation_args(Path(be.get("workdir") or PROJECT_ROOT), tool.get("codex_provider_spec"))
            except CLIContractError as error:
                self._on_error(f"{error.code}: {error}")
                return
        from worker import PipelineWorker
        self._start.setEnabled(False)

        if self._tool is not None:
            be["provider"] = tool.get("provider", "claude")
            be["model"] = model
            be["command"] = tool.get("command")
            be["codex_provider_spec"] = tool.get("codex_provider_spec")
            be["http_spec"] = tool.get("http_spec")
        self._cfg.setdefault("screenshot", {})["enabled"] = self._scr.isChecked()

        self._status_lbl.setText(f"○ Запуск {tool['label']} · {model}…")

        self._generation += 1
        self._stopping = False
        self._worker = PipelineWorker(self._cfg)
        relay = _WorkerRelay(self, self._worker, self._generation)
        self._worker_relay = relay
        self._worker.question_detected.connect(relay.question, Qt.QueuedConnection)
        self._worker.answer_chunk.connect(relay.chunk, Qt.QueuedConnection)
        self._worker.answer_ready.connect(relay.answer, Qt.QueuedConnection)
        self._worker.status_changed.connect(relay.status, Qt.QueuedConnection)
        self._worker.error_occurred.connect(relay.error, Qt.QueuedConnection)
        self._worker.finished.connect(relay.finished, Qt.QueuedConnection)
        for name, handler in (("transcript_received", relay.transcript),
                              ("metrics", relay.metrics),
                              ("record_saved", relay.record)):
            signal = getattr(self._worker, name, None)
            if signal is not None:
                signal.connect(handler, Qt.QueuedConnection)
        setter = getattr(self._worker, "set_mode", None)
        if setter is not None:
            setter(self._mode)
        self._worker.start()
        self._push_exclude_rect()
        self._stop.setEnabled(True)

    def _on_stop(self):
        if self._cleanup_failed:
            return
        if self._worker is not None and not self._stopping:
            self._generation += 1
            self._stopping = True
            self._worker.stop()
        self._close_control_socket()
        self._start.setEnabled(self._worker is None and not self._quit_close)
        self._stop.setEnabled(False)
        self._status_lbl.setText(self._stt_badge())
        self._answer_area.setHtml(self._welcome_html())
        self._has_content = False
        self._got_chunks = False
        self._answer_start = None
        self._answer_pending = False
        self._caption.setText("")
        self._pace_lbl.setText("")

    def _on_worker_finished(self, worker):
        if self._worker is not worker:
            return
        if getattr(worker, "cleanup_complete", False) is not True:
            self._cleanup_failed = True
            self._generation += 1
            self._stopping = True
            self._start.setEnabled(False)
            self._stop.setEnabled(False)
            self._on_error("Очистка ресурсов не завершена; перезапуск и выход заблокированы.")
            return
        self._cleanup_failed = False
        self._worker = None
        self._stopping = False
        if self._worker_relay is not None:
            self._worker_relay.deleteLater()
            self._worker_relay = None
        self._start.setEnabled(not self._quit_close)
        self._stop.setEnabled(False)
        if self._quit_close:
            self._finish_close()

    # ── pipeline signal handlers ──

    def _on_question(self, text):
        self._status_lbl.setText("◐ Печатаю…")
        self._append_answer(f"Q: {text}", color=TEXT_2)
        self._begin_answer_block()           # empty paragraph for live streaming
        self._got_chunks = False
        self._answer_pending = True

    def _begin_answer_block(self):
        if not self._has_content:
            self._answer_area.clear()
            self._has_content = True
        cur = self._answer_area.textCursor()
        cur.movePosition(_CURSOR_END)
        if self._answer_area.toPlainText().strip():
            cur.insertBlock()
        self._answer_start = cur.position()
        self._answer_area.setTextCursor(cur)

    def _on_answer_chunk(self, text):
        """A streamed token — append inline so the answer types out live."""
        if not self._answer_pending:
            return
        self._got_chunks = True
        cur = self._answer_area.textCursor()
        cur.movePosition(_CURSOR_END)
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(TEXT))
        cur.insertText(text, fmt)
        self._answer_area.setTextCursor(cur)
        self._answer_area.ensureCursorVisible()

    def _on_answer(self, text):
        if not self._answer_pending:
            return
        self._replace_answer(text, TEXT)
        self._answer_pending = False
        self._status_lbl.setText(f"● Ответ · {time.strftime('%H:%M')}")
        self._history.append(text)
        self.raise_()

    def _on_error(self, text):
        if self._answer_pending:
            self._replace_answer(text, RED)
        else:
            self._append_answer(text, color=RED)
        self._answer_pending = False
        self._status_lbl.setText(f"● {text}")

    def _replace_answer(self, text, color):
        """Replace the provisional answer with its authoritative final outcome."""
        cur = self._answer_area.textCursor()
        cur.setPosition(self._answer_start)
        cur.movePosition(_CURSOR_END, QTextCursor.MoveMode.KeepAnchor)
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        cur.insertText(text, fmt)
        self._answer_area.setTextCursor(cur)
        self._answer_area.ensureCursorVisible()
        self._answer_start = None

    def _append_answer(self, text, color=TEXT):
        if not self._has_content:            # drop the welcome placeholder
            self._answer_area.clear()
            self._has_content = True
        cur = self._answer_area.textCursor()
        cur.movePosition(_CURSOR_END)
        if self._answer_area.toPlainText().strip():
            cur.insertBlock()                # force a new paragraph (real line break)
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        cur.insertText(text, fmt)
        self._answer_area.setTextCursor(cur)
        self._answer_area.ensureCursorVisible()

    def _on_status(self, s):
        if s == "listening":
            self._status_lbl.setText("● Слушаю…")

    # ── interview controls ──

    def _ask_from_input(self):
        text = self._input.text().strip()
        worker = self._worker
        if worker is None:
            self._status_lbl.setText("● Сначала нажми ▶ — я должен слушать интервью")
            return
        ask = getattr(worker, "ask_now", None)
        if ask is None or not ask(text or None):
            self._status_lbl.setText("● Пока нечего спрашивать")
            return
        self._input.clear()
        self._snap_btn.setIcon(icon("camera", "#8e8e93", 18))

    def _snap_now(self):
        worker = self._worker
        request = getattr(worker, "request_screenshot", None)
        if request is None:
            self._status_lbl.setText("● Снимок нужен во время интервью")
            return
        request()
        self._snap_btn.setIcon(icon("camera", ACCENT, 18))
        self._status_lbl.setText("● Снимок экрана пойдёт в следующий ответ")

    def _toggle_mode(self):
        self._set_mode_ui("manual" if self._mode == "auto" else "auto")
        setter = getattr(self._worker, "set_mode", None)
        if setter is not None:
            setter(self._mode)

    def _set_mode_ui(self, mode: str):
        self._mode = "manual" if str(mode).lower() == "manual" else "auto"
        if self._mode_btn is None:
            return
        self._mode_btn.setText("Ручной" if self._mode == "manual" else "Авто")
        self._mode_btn.setChecked(self._mode == "manual")
        self._mode_btn.setToolTip(
            "Отвечаю только по кнопке или Ctrl+Enter" if self._mode == "manual"
            else "Отвечаю сам, когда интервьюер закончил вопрос")

    def _pick_profile(self):
        start = os.path.expanduser("~")
        resume, _ = QFileDialog.getOpenFileName(
            self, "Резюме (md или txt)", start, "Текст (*.md *.txt);;Все файлы (*)")
        if not resume:
            return
        context = self._cfg.setdefault("context", {})
        context["resume"] = resume
        vacancy, _ = QFileDialog.getOpenFileName(
            self, "Вакансия (md или txt)", start, "Текст (*.md *.txt);;Все файлы (*)")
        if vacancy:
            context["job_description"] = vacancy
        self._profile_btn.setText(Path(resume).stem[:18] or "Профиль")
        refresh = getattr(self._worker, "refresh_context", None)
        if refresh is not None:
            refresh()
            self._status_lbl.setText("● Профиль обновлён: ответы опираются на него")

    def _on_transcript(self, text: str):
        short = text if len(text) <= 120 else text[:117] + "…"
        self._caption.setText(f"Слышу: {short}")

    def _on_metrics(self, total_ms: int, first_ms: int):
        if total_ms >= 4000:
            colour = RED
        elif total_ms >= 2000:
            colour = "#ff9f0a"
        else:
            colour = GREEN
        self._pace_lbl.setText(f"первый ответ {first_ms / 1000:.1f} с · всего {total_ms / 1000:.1f} с")
        self._pace_lbl.setStyleSheet(f"color: {colour}; font-size: 11px; {FONT}")

    def _on_record_saved(self, path: str):
        self._caption.setText(f"Запись: {Path(path).name}")

    # ── hiding and window exclusion ──

    def toggle_hide(self):
        """Emergency hide: the answer must not be visible when someone shares."""
        if self.isVisible():
            self.hide()
            self._hidden_by_user = True
        else:
            self.show()
            self.raise_()
            self._hidden_by_user = False

    def _push_exclude_rect(self):
        """Keep our own answer out of every screenshot we send to the model."""
        setter = getattr(self._worker, "set_exclude_rect", None)
        if setter is None:
            return
        if self.isVisible():
            geometry = self.frameGeometry()
            setter((geometry.x(), geometry.y(), geometry.width(), geometry.height()))
        else:
            setter(None)

    def showEvent(self, event):
        super().showEvent(event)
        self._push_exclude_rect()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._push_exclude_rect()

    # ── hotkeys ──

    def _setup_hotkeys(self):
        # The socket works everywhere, including Wayland, where the compositor
        # refuses to hand global keys to an X11 window.
        self._start_control_socket()
        if QApplication.platformName() == "offscreen":
            return
        from hotkeys import Hotkeys, available, configured_combos
        configured = configured_combos(self._cfg)
        if available():
            manager = Hotkeys()
            bound = 0
            bound += manager.bind(configured["ask"], self._ask_from_input)
            bound += manager.bind(configured["screenshot"], self._snap_now)
            bound += manager.bind(configured["hide"], self.toggle_hide)
            bound += manager.bind(configured["mode"], self._toggle_mode)
            if bound and manager.start():
                self._hotkeys = manager
                self._ensure_drain_timer()
                logger.info("global hotkeys: %s", ", ".join(manager.names))
                return
            manager.stop()
        self._setup_fallback_shortcuts(configured)

    def _setup_fallback_shortcuts(self, configured: dict):
        """No X grab: keys work only while the overlay itself is focused."""
        for combo, handler in ((configured["ask"], self._ask_from_input),
                               (configured["screenshot"], self._snap_now),
                               (configured["hide"], self.toggle_hide),
                               (configured["mode"], self._toggle_mode)):
            sequence = QKeySequence(combo)
            if sequence.isEmpty():
                continue
            shortcut = QShortcut(sequence, self)
            shortcut.setContext(Qt.ApplicationShortcut)
            shortcut.activated.connect(handler)
            self._shortcuts.append(shortcut)

    def _ensure_drain_timer(self):
        """One poll drives both key grabs and the command socket."""
        if self._hotkey_timer is not None:
            return
        timer = QTimer(self)

        def drain():
            if self._hotkeys is not None:
                self._hotkeys.drain()
            if self._control is not None:
                self._control.drain()

        timer.timeout.connect(drain)
        timer.start(60)
        self._hotkey_timer = timer

    # ── remote commands (ghostctl) ──

    def _start_control_socket(self):
        from control import ControlSocket
        configured = (self._cfg.get("overlay") or {}).get("control_socket")
        socket_ = ControlSocket(
            {"ask": self._remote_ask, "snap": self._snap_now, "hide": self.toggle_hide,
             "mode": self._remote_mode, "status": self._remote_status},
            path=str(configured) if configured else None)
        started = socket_.start()
        if started is None:
            return
        self._control = socket_
        self._status_lbl.setToolTip(f"ghostctl: {started}")
        logger.info("ghostctl commands on %s", started)
        self._ensure_drain_timer()

    def _remote_ask(self, text=None):
        text = str(text).strip() if text else ""
        if text:
            self._input.setText(text)
        self._ask_from_input()
        return {"sent": bool(self._worker is not None)}

    def _remote_mode(self, mode):
        self._set_mode_ui(str(mode))
        setter = getattr(self._worker, "set_mode", None)
        if setter is not None:
            setter(self._mode)
        return {"mode": self._mode}

    def _remote_status(self):
        worker = self._worker
        state = {"running": worker is not None, "mode": self._mode,
                 "hidden": not self.isVisible(),
                 "hotkeys": bool(self._hotkeys),
                 "socket": str(self._control.path) if self._control else None}
        pending = getattr(worker, "pending_context", None)
        if pending is not None:
            state.update(pending())
        record = getattr(worker, "record_path", None)
        if record:
            state["record"] = str(record)
        return state

    def _close_control_socket(self):
        """No interview, no command channel: `ghostctl` must fail loudly instead."""
        if self._control is not None:
            self._control.close()
            self._control = None

    def _teardown_hotkeys(self):
        self._close_control_socket()
        if self._hotkey_timer is not None:
            self._hotkey_timer.stop()
            self._hotkey_timer = None
        if self._hotkeys is not None:
            self._hotkeys.stop()
            self._hotkeys = None
        self._shortcuts.clear()

    # ── frosted-glass background ──

    def paintEvent(self, e):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        rect = self.rect().adjusted(1, 1, -1, -1)

        grad = QLinearGradient(0, 0, 0, rect.height())
        grad.setColorAt(0.0, GLASS_TOP)
        grad.setColorAt(1.0, GLASS_BOTTOM)
        p.setBrush(QBrush(grad))
        p.setPen(QPen(GLASS_SHADOW, 1))
        p.drawRoundedRect(rect, RADIUS, RADIUS)

        # bright top highlight for the "glass" edge
        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(GLASS_BORDER, 1))
        p.drawRoundedRect(rect.adjusted(1, 1, -1, -1), RADIUS - 1, RADIUS - 1)

    # ── backward compat ──

    def show_answer(self, text):
        if not self._answer_pending:
            self._begin_answer_block()
            self._answer_pending = True
        self._on_answer(text)

    def force_hide(self):
        """Kept for callers: hide the overlay instead of ending the session."""
        self.toggle_hide()

    # ── drag & resize ──
    _drag_pos = None
    _resize_edge = None

    def _get_edge(self, pos) -> Optional[str]:
        r = self.rect()
        x, y, w, h = pos.x(), pos.y(), r.width(), r.height()
        edge = ""
        if y < EDGE_DETECT_MARGIN:
            edge += "n"
        if y > h - EDGE_DETECT_MARGIN:
            edge += "s"
        if x < EDGE_DETECT_MARGIN:
            edge += "w"
        if x > w - EDGE_DETECT_MARGIN:
            edge += "e"
        return edge or None

    def mousePressEvent(self, e):
        if e.button() == Qt.LeftButton:
            self._resize_edge = self._get_edge(e.pos())
            if self._resize_edge:
                self._drag_pos = e.globalPosition().toPoint()
            else:
                self._drag_pos = e.globalPosition().toPoint() - self.frameGeometry().topLeft()

    def mouseMoveEvent(self, e):
        if self._drag_pos is not None and self._resize_edge:
            new_pos = e.globalPosition().toPoint()
            delta = new_pos - self._drag_pos
            g = self.geometry()
            edge = self._resize_edge
            if 'n' in edge:
                g.setTop(g.top() + delta.y())
            if 's' in edge:
                g.setBottom(g.bottom() + delta.y())
            if 'w' in edge:
                g.setLeft(g.left() + delta.x())
            if 'e' in edge:
                g.setRight(g.right() + delta.x())
            if g.width() < WIN_MIN_WIDTH:
                g.setWidth(WIN_MIN_WIDTH)
            if g.height() < WIN_MIN_HEIGHT:
                g.setHeight(WIN_MIN_HEIGHT)
            self.setGeometry(g)
            self._drag_pos = new_pos
        elif self._drag_pos is not None and e.buttons() & Qt.LeftButton:
            self.move(e.globalPosition().toPoint() - self._drag_pos)
        else:
            edge = self._get_edge(e.pos())
            cursors = {
                'n': Qt.SizeVerCursor, 's': Qt.SizeVerCursor,
                'e': Qt.SizeHorCursor, 'w': Qt.SizeHorCursor,
                'ne': Qt.SizeBDiagCursor, 'sw': Qt.SizeBDiagCursor,
                'nw': Qt.SizeFDiagCursor, 'se': Qt.SizeFDiagCursor,
            }
            self.setCursor(cursors.get(edge, Qt.ArrowCursor))

    def mouseReleaseEvent(self, e):
        self._drag_pos = None
        self._resize_edge = None
        self._push_exclude_rect()
