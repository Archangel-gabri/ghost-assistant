"""
overlay_window.py — Ghost overlay: a bar pinned to the bottom of the screen.

Header: status and the interview controls. Body: the answer. Then the typed
question, and a quiet footer with the project, profile and pace. The look
comes from one theme (overlay.theme in the config). Tool and model selectors
are data-driven from tools.yaml (see utils.load_tools).
"""

import json
import logging
import math
import os
import threading
import time
from pathlib import Path
from collections import deque
from typing import Optional

from PySide6.QtCore import QObject, Qt, QSize, Slot, QTimer, QRectF, Signal
from PySide6.QtGui import (
    QPainter, QColor, QPen, QLinearGradient, QBrush, QTextCursor,
    QTextCharFormat, QKeySequence, QShortcut, QPainterPath, QTextBlockFormat,
)
from PySide6.QtWidgets import (
    QWidget, QVBoxLayout, QHBoxLayout, QApplication, QSizePolicy, QFrame,
    QStackedWidget, QGridLayout, QAbstractButton,
    QPushButton, QLabel, QTextEdit, QComboBox, QFileDialog, QLineEdit,
)

from utils import load_tools
from icons import icon, icon_file
from cli_contract import CLIContractError, codex_isolation_args

# В Qt6 перечисление переехало внутрь QTextCursor.MoveOperation. Держим ссылку
# одной константой: обращение по старому пути роняло приложение на первом ответе.
_CURSOR_END = QTextCursor.MoveOperation.End

logger = logging.getLogger("overlay")
PROJECT_ROOT = Path(__file__).resolve().parent

# ── geometry ──
WIN_HEIGHT = 256          # the glass itself; the shadow adds a margin
WIN_WIDTH_RATIO = 0.66
WIN_MAX_WIDTH = 1180     # wider lines stop being readable at a glance
WIN_MIN_WIDTH = 360
WIN_MIN_HEIGHT = 130
WIN_PADDING_BOTTOM = 16
EDGE_DETECT_MARGIN = 8

# ── themes ──
# Apple-style materials. QPainter colours are #AARRGGBB, the rest go to style
# sheets. KWin blurs what is behind the window, so "fill" tints a blurred
# backdrop rather than covering raw content.
SHADOW_MARGIN = 14
TEXT_INSET = 8            # status, answer and field text share one left edge
_SYSTEM_FONT = '"SF Pro Text", "Adwaita Sans", "Inter", "Noto Sans", sans-serif'

THEMES = {
    # Liquid Glass: almost clear, a specular rim, controls as glass capsules.
    "liquid": {
        "fill_top": "#7AFFFFFF", "fill_bottom": "#66FFFFFF",
        "rim_top": "#FFFFFFFF", "rim_bottom": "#59FFFFFF", "rim_w": 1.6, "rim_diagonal": True,
        "hairline": "#1F000000", "shadow_alpha": 60, "radius": 30,
        "text": "#0B0B0F", "text_2": "#2C2C31", "text_3": "#48484E", "icon": "#1C1C1E",
        "accent": "#007AFF", "accent_text": "#FFFFFF", "accent_fill": "rgba(0,122,255,0.88)", "button_rim": "rgba(255,255,255,0.70)",
        "accent_press": "#0062CC",
        "stop_bg": "rgba(255,59,48,0.88)", "stop_fg": "#FFFFFF", "stop_press": "rgba(215,0,21,0.95)",
        "ok": "#1B7A35", "warn": "#9A4A00", "danger": "#C4000F",
        "group_bg": "rgba(255,255,255,0.40)", "group_border": "rgba(255,255,255,0.90)",
        "hover": "rgba(255,255,255,0.50)", "press": "rgba(255,255,255,0.75)",
        "checked_bg": "rgba(0,122,255,0.20)", "checked_fg": "#0050C8",
        "field_bg": "rgba(255,255,255,0.45)", "field_border": "rgba(255,255,255,0.90)",
        "field_text": "#0B0B0F", "field_hint": "#3C3C43",
        "answer_size": 16, "answer_weight": 500,
        "selection": "#007AFF", "scroll": "rgba(0,0,0,0.25)",
        "disabled_fg": "rgba(60,60,67,0.35)", "font": _SYSTEM_FONT,
    },
    # macOS light material: frosted, a bright top edge, dark text.
    "light": {
        "fill_top": "#D6FBFBFD", "fill_bottom": "#C4F0F0F4",
        "rim_top": "#F2FFFFFF", "rim_bottom": "#40FFFFFF", "rim_w": 1.0, "rim_diagonal": False,
        "hairline": "#26000000", "shadow_alpha": 70, "radius": 26,
        "text": "#1D1D1F", "text_2": "#4E4E53", "text_3": "#7C7C82", "icon": "#3A3A3F",
        "accent": "#007AFF", "accent_text": "#FFFFFF", "accent_fill": "#007AFF", "button_rim": "rgba(0,0,0,0)",
        "accent_press": "#0062CC",
        "stop_bg": "rgba(255,59,48,0.14)", "stop_fg": "#D70015", "stop_press": "rgba(255,59,48,0.24)",
        "ok": "#248A3D", "warn": "#B25000", "danger": "#D70015",
        "group_bg": "rgba(118,118,128,0.13)", "group_border": "rgba(0,0,0,0)",
        "hover": "rgba(0,0,0,0.06)", "press": "rgba(0,0,0,0.12)",
        "checked_bg": "#FFFFFF", "checked_fg": "#1D1D1F",
        "field_bg": "rgba(255,255,255,0.72)", "field_border": "rgba(0,0,0,0.07)",
        "field_text": "#1D1D1F", "field_hint": "#8E8E93",
        "answer_size": 16, "answer_weight": 400,
        "selection": "#007AFF", "scroll": "rgba(0,0,0,0.22)",
        "disabled_fg": "rgba(60,60,67,0.30)", "font": _SYSTEM_FONT,
    },
    # macOS dark material: graphite glass, light text.
    "dark": {
        "fill_top": "#C2242427", "fill_bottom": "#B81A1A1C",
        "rim_top": "#47FFFFFF", "rim_bottom": "#0FFFFFFF", "rim_w": 1.0, "rim_diagonal": False,
        "hairline": "#80000000", "shadow_alpha": 110, "radius": 26,
        "text": "#F5F5F7", "text_2": "#B4B4BA", "text_3": "#8E8E93", "icon": "#E5E5EA",
        "accent": "#0A84FF", "accent_text": "#FFFFFF", "accent_fill": "#0A84FF", "button_rim": "rgba(0,0,0,0)",
        "accent_press": "#0070E0",
        "stop_bg": "rgba(255,69,58,0.22)", "stop_fg": "#FF6961", "stop_press": "rgba(255,69,58,0.34)",
        "ok": "#30D158", "warn": "#FF9F0A", "danger": "#FF6961",
        "group_bg": "rgba(118,118,128,0.24)", "group_border": "rgba(0,0,0,0)",
        "hover": "rgba(255,255,255,0.08)", "press": "rgba(255,255,255,0.16)",
        "checked_bg": "rgba(255,255,255,0.24)", "checked_fg": "#FFFFFF",
        "field_bg": "rgba(255,255,255,0.08)", "field_border": "rgba(255,255,255,0.10)",
        "field_text": "#F5F5F7", "field_hint": "#8E8E93",
        "answer_size": 16, "answer_weight": 400,
        "selection": "#0A84FF", "scroll": "rgba(255,255,255,0.28)",
        "disabled_fg": "rgba(235,235,245,0.30)", "font": _SYSTEM_FONT,
    },
}
DEFAULT_THEME = "liquid"


def theme(name: str = "") -> dict:
    """Unknown names fall back to the default instead of failing the overlay."""
    return THEMES.get(str(name or "").strip().lower(), THEMES[DEFAULT_THEME])


# Older callers import these names; they follow the default theme.
ACCENT = THEMES[DEFAULT_THEME]["accent"]
GREEN = THEMES[DEFAULT_THEME]["ok"]
RED = THEMES[DEFAULT_THEME]["danger"]
TEXT = THEMES[DEFAULT_THEME]["text"]
TEXT_2 = THEMES[DEFAULT_THEME]["text_2"]

SNAP_QUESTION = "Посмотри на снимок экрана: что на нём и как мне ответить или решить задачу?"


def _choices_path() -> Path:
    base = os.environ.get("XDG_STATE_HOME") or os.path.join(os.path.expanduser("~"), ".local", "state")
    return Path(base) / "ghost" / "choices.json"


def load_choices() -> dict:
    """What the person picked in Settings last time (model, mode, switches)."""
    try:
        data = json.loads(_choices_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def save_choices(choices: dict) -> None:
    path = _choices_path()
    try:
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(choices, ensure_ascii=False, indent=1), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as error:
        logger.warning("settings not saved: %s", type(error).__name__)


class _Switch(QAbstractButton):
    """An Apple-style on/off switch."""

    def __init__(self, on_colour: str, parent=None):
        super().__init__(parent)
        self.setCheckable(True)
        self.setFixedSize(40, 24)
        self.setCursor(Qt.PointingHandCursor)
        self._on = QColor(on_colour)

    def sizeHint(self):
        return QSize(40, 24)

    def paintEvent(self, event):
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        track = QRectF(0.5, 0.5, self.width() - 1, self.height() - 1)
        p.setPen(Qt.NoPen)
        p.setBrush(self._on if self.isChecked() else QColor(120, 120, 128, 80))
        p.drawRoundedRect(track, track.height() / 2, track.height() / 2)
        knob = self.height() - 4
        x = self.width() - knob - 2 if self.isChecked() else 2
        p.setBrush(QColor(0, 0, 0, 40))
        p.drawEllipse(QRectF(x, 2.6, knob, knob))
        p.setBrush(QColor("#ffffff"))
        p.drawEllipse(QRectF(x, 2, knob, knob))


class _ModelRelay(QObject):
    """Brings the model list from a background request to the GUI thread."""

    ready = Signal(list)


class _ElidedLabel(QLabel):
    """One-line status: a long message ends with … instead of a cut letter.

    text() keeps the whole message; only the drawing is shortened.
    """

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setPen(self.palette().color(self.foregroundRole()))
        rect = self.contentsRect()
        shown = self.fontMetrics().elidedText(self.text(), Qt.ElideRight, rect.width())
        painter.drawText(rect, int(self.alignment()), shown)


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
        self._blur_timer = None
        self._http_model = None
        self._models_loading = False
        self._model_relay = _ModelRelay(self)
        self._model_relay.ready.connect(self._on_models)
        self._choices = load_choices()
        self._apply_choices()
        overlay_cfg = self._cfg.setdefault("overlay", {})
        self._t = theme(overlay_cfg.get("theme"))
        self.setWindowTitle(str(overlay_cfg.get("title", "Ghost")))
        self.setWindowFlags(self._window_flags(str(overlay_cfg.get("stealth", "none"))))
        self.setAttribute(Qt.WA_TranslucentBackground, True)
        self.setAttribute(Qt.WA_ShowWithoutActivating, True)

        self._build_ui()
        self._position()
        self._setup_tray()
        if self._autostart_requested():
            QTimer.singleShot(300, self._autostart)

    def _apply_choices(self):
        """Settings picked in the panel win over the profile file, and survive a restart."""
        choices = self._choices
        backend = self._cfg.setdefault("backend", {})
        if choices.get("model") and str(backend.get("provider", "")).lower() == "http":
            backend["model"] = str(choices["model"])
        if choices.get("mode") in ("auto", "manual"):
            self._cfg.setdefault("behavior", {})["mode"] = choices["mode"]
        if isinstance(choices.get("screenshot_each"), bool):
            self._cfg.setdefault("screenshot", {})["enabled"] = choices["screenshot_each"]
        if isinstance(choices.get("hide_from_capture"), bool):
            self._cfg.setdefault("overlay", {})["hide_from_capture"] = choices["hide_from_capture"]

    def _remember(self, **values):
        self._choices.update(values)
        save_choices(self._choices)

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
        m = SHADOW_MARGIN
        w = max(WIN_MIN_WIDTH, min(int(g.width() * WIN_WIDTH_RATIO), WIN_MAX_WIDTH)) + 2 * m
        h = WIN_HEIGHT + 2 * m
        x = g.x() + (g.width() - w) // 2
        y = g.y() + g.height() - h - WIN_PADDING_BOTTOM + m
        self.setMinimumSize(WIN_MIN_WIDTH + 2 * m, WIN_MIN_HEIGHT + 2 * m)
        self.resize(w, h)
        self.move(x, y)
        logger.info(f"Overlay: {w}x{h}+{x}+{y}")

    # ── UI ──

    def _build_ui(self):
        t = self._t
        m = SHADOW_MARGIN
        outer = QVBoxLayout(self)
        outer.setContentsMargins(m + 18, m + 12, m + 18, m + 12)
        outer.setSpacing(8)

        # ── header: status on the left, the interview controls on the right ──
        self._header = QWidget()
        top = QHBoxLayout(self._header)
        top.setContentsMargins(0, 0, 0, 0)
        top.setSpacing(8)

        self._status_lbl = _ElidedLabel(self._stt_badge())
        self._status_lbl.setStyleSheet(
            f"color: {t['text_2']}; font-size: 13px; font-weight: 600; font-family: {t['font']};"
            f" padding-left: {TEXT_INSET}px;")
        # A long error must not push the controls off the bar.
        self._status_lbl.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        top.addWidget(self._status_lbl, 1)

        self._mode_btn = QPushButton()
        self._mode_btn.setCheckable(True)
        self._mode_btn.setFixedHeight(28)
        self._mode_btn.setStyleSheet(self._segment_style())
        self._mode_btn.setFixedWidth(self._widest(self._mode_btn, "Авто", "Ручной"))
        self._mode_btn.clicked.connect(self._toggle_mode)

        # Every tool says what it does: in an interview there is no time to
        # hover for a tooltip.
        self._snap_btn = self._tool_button(
            "camera", "Снимок", "Снять экран и сразу спросить про него (Ctrl+Shift+S)", self._snap_now)
        self._hide_btn = self._tool_button(
            "eye-off", "Скрыть",
            "Спрятать окно от себя (Ctrl+Shift+H — вернуть). На демонстрации экрана Ghost "
            "не виден и без этого", self.toggle_hide)
        self._settings = self._tool_button(
            "gear", "Настройки", "Модель, режим ответа, снимки, резюме, скрытие от демонстрации",
            self._toggle_settings)
        self._settings.setCheckable(True)

        # One glass capsule holds the tools, like a toolbar group on macOS.
        group = QWidget()
        group.setObjectName("toolGroup")
        group.setAttribute(Qt.WA_StyledBackground, True)
        group.setStyleSheet(
            f"#toolGroup {{ background: {t['group_bg']}; border: 1px solid {t['group_border']};"
            f" border-radius: 17px; }}")
        group.setFixedHeight(34)
        tools = QHBoxLayout(group)
        tools.setContentsMargins(3, 3, 3, 3)
        tools.setSpacing(2)
        for button in (self._mode_btn, self._snap_btn, self._hide_btn, self._settings):
            tools.addWidget(button)
        top.addWidget(group)
        top.addSpacing(4)

        # Start and stop share one place: only the one that applies is shown.
        self._start = QPushButton(" Слушать")
        self._start.setIcon(icon("play", t["accent_text"], 14))
        self._start.setIconSize(QSize(14, 14))
        self._start.setFixedHeight(34)
        self._start.setToolTip("Начать слушать")
        self._start.setStyleSheet(self._capsule_style(t["accent_fill"], t["accent_text"], t["accent_press"]))
        self._start.clicked.connect(self._on_start)
        top.addWidget(self._start)

        self._stop = QPushButton(" Стоп")
        self._stop.setIcon(icon("stop", t["stop_fg"], 14))
        self._stop.setIconSize(QSize(14, 14))
        self._stop.setFixedHeight(34)
        self._stop.setEnabled(False)
        self._stop.setToolTip("Остановить")
        self._stop.setStyleSheet(self._capsule_style(t["stop_bg"], t["stop_fg"], t["stop_press"]))
        self._stop.clicked.connect(self._on_stop)
        top.addWidget(self._stop)
        run_width = max(self._widest(self._start, self._start.text()),
                        self._widest(self._stop, self._stop.text()))
        self._start.setFixedWidth(run_width)
        self._stop.setFixedWidth(run_width)

        outer.addWidget(self._header)

        # ── the answer sits on the glass itself: no box inside the box ──
        self._answer_area = QTextEdit()
        self._answer_area.setReadOnly(True)
        self._answer_area.setFrameShape(QFrame.NoFrame)
        self._answer_area.viewport().setAutoFillBackground(False)
        self._answer_area.document().setDocumentMargin(0)
        self._answer_area.setStyleSheet(f"""
            QTextEdit {{
                background: transparent; border: none;
                padding: 0 4px 0 {TEXT_INSET}px;
                font-size: {t['answer_size']}px; font-weight: {t['answer_weight']};
                color: {t['text']}; font-family: {t['font']};
                selection-background-color: {t['selection']}; selection-color: #ffffff;
            }}
            QScrollBar:vertical {{ background: transparent; width: 6px; margin: 2px; }}
            QScrollBar::handle:vertical {{
                background: {t['scroll']}; border-radius: 3px; min-height: 24px;
            }}
            QScrollBar::add-line, QScrollBar::sub-line {{ height: 0; }}
        """)
        self._answer_area.setHtml(self._welcome_html())

        # Settings open in place of the answer, like a sheet: one window, no dialogs.
        self._pages = QStackedWidget()
        self._pages.addWidget(self._answer_area)
        self._pages.addWidget(self._build_settings_page())
        outer.addWidget(self._pages, 1)
        self._set_mode_ui(str(self._cfg.get("behavior", {}).get("mode", "auto")))

        # ── the typed question: a capsule field and a round send button ──
        ask_row = QHBoxLayout()
        ask_row.setSpacing(8)
        self._input = QLineEdit()
        self._input.setPlaceholderText("Вопрос или задача — Enter спрашивает, Esc прячет")
        self._input.setMinimumHeight(34)
        self._input.setStyleSheet(f"""
            QLineEdit {{
                background: {t['field_bg']}; border: 1px solid {t['field_border']};
                border-radius: 17px; padding: 0 {TEXT_INSET - 1}px; color: {t['field_text']};
                font-size: 14px; font-family: {t['font']};
                selection-background-color: {t['selection']}; selection-color: #ffffff;
            }}
        """)
        hint = self._input.palette()
        hint.setColor(hint.ColorRole.PlaceholderText, QColor(t["field_hint"]))
        self._input.setPalette(hint)
        self._input.returnPressed.connect(self._ask_from_input)
        ask_row.addWidget(self._input, 1)

        self._ask_btn = QPushButton()
        self._ask_btn.setIcon(icon("arrow-up", t["accent_text"], 16))
        self._ask_btn.setIconSize(QSize(16, 16))
        self._ask_btn.setFixedSize(34, 34)
        self._ask_btn.setAccessibleName("Спросить")
        self._ask_btn.setToolTip("Спросить сейчас (Enter, Ctrl+Enter)")
        self._ask_btn.setStyleSheet(f"""
            QPushButton {{ background: {t['accent_fill']}; border: 1px solid {t['button_rim']};
                           border-radius: 17px; }}
            QPushButton:pressed {{ background: {t['accent_press']}; }}
        """)
        self._ask_btn.clicked.connect(self._ask_from_input)
        ask_row.addWidget(self._ask_btn)
        outer.addLayout(ask_row)

        # ── footer: what the answers rest on, what Ghost heard, the pace ──
        footer = QHBoxLayout()
        footer.setSpacing(2)

        wd = self._cfg.get("backend", {}).get("workdir", "")
        self._folder_btn = QPushButton(" " + (self._short_path(wd) or "Проект"))
        self._folder_btn.setIcon(icon("folder", t["text_3"], 14))
        self._folder_btn.setIconSize(QSize(14, 14))
        self._folder_btn.setFixedHeight(24)
        self._folder_btn.setStyleSheet(self._link_style())
        self._folder_btn.setToolTip(wd or "Папка проекта, в которой работает CLI-модель")
        self._folder_btn.clicked.connect(self._pick_folder)
        # The folder matters to the CLI tools only; an HTTP model never reads it.
        self._folder_btn.setVisible(self._pickers_visible())

        self._profile_btn = QPushButton(self._profile_text())
        self._profile_btn.setFixedHeight(24)
        self._profile_btn.setStyleSheet(self._link_style())
        self._profile_btn.setToolTip("Резюме и вакансия, на которые опираются ответы — нажми, чтобы выбрать")
        self._profile_btn.clicked.connect(self._pick_profile)

        self._model_btn = QPushButton(self._model_text())
        self._model_btn.setFixedHeight(24)
        self._model_btn.setStyleSheet(self._link_style())
        self._model_btn.setToolTip("Кто отвечает — нажми, чтобы выбрать другую модель")
        self._model_btn.clicked.connect(self._open_settings_page)
        for button in (self._folder_btn, self._profile_btn, self._model_btn):
            footer.addWidget(button)

        self._caption = QLabel("")
        self._caption.setStyleSheet(self._footer_text_style(t["text_3"]))
        self._caption.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        footer.addSpacing(8)
        footer.addWidget(self._caption, 1)
        self._pace_lbl = QLabel("")
        self._pace_lbl.setStyleSheet(self._footer_text_style(t["text_3"]))
        footer.addWidget(self._pace_lbl)
        outer.addLayout(footer)

        self._sync_run_buttons()
        self._setup_hotkeys()

    def _build_settings_page(self) -> QWidget:
        t = self._t
        page = QWidget()
        grid = QGridLayout(page)
        grid.setContentsMargins(TEXT_INSET, 2, 4, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(8)

        def name(text, tip=""):
            label = QLabel(text)
            label.setStyleSheet(f"color: {t['text']}; font-size: 13px; font-weight: 600;"
                                f" font-family: {t['font']};")
            label.setToolTip(tip)
            return label

        # Who answers.
        grid.addWidget(name("Модель"), 0, 0)
        models = QHBoxLayout()
        models.setSpacing(6)
        # Tool and model pickers belong to the CLI adapters. With the HTTP
        # profile only the model name changes: rewriting the whole tool entry
        # is how an interview lost its transport on 2026-11-23.
        if self._pickers_visible():
            self._build_backend_pickers(models)
            self._http_model = None
        else:
            self._tool = None
            self._model = None
            self._http_model = QComboBox()
            self._http_model.setStyleSheet(self._combo_style())
            self._http_model.setMinimumWidth(200)
            self._http_model.addItem(str(self._cfg.get("backend", {}).get("model") or ""))
            self._http_model.setToolTip("Список моделей приходит с сервера при открытии настроек")
            self._http_model.activated.connect(self._choose_http_model)
            models.addWidget(self._http_model)
        models.addStretch(1)
        grid.addLayout(models, 0, 1)

        # When it answers.
        grid.addWidget(name("Отвечать", "Авто — сам, как только интервьюер договорил вопрос.\n"
                                        "Ручной — только по кнопке «спросить» или Ctrl+Enter."), 0, 2)
        segments = QWidget()
        segments.setObjectName("modeSegments")
        segments.setAttribute(Qt.WA_StyledBackground, True)
        segments.setStyleSheet(f"#modeSegments {{ background: {t['group_bg']};"
                               f" border: 1px solid {t['group_border']}; border-radius: 15px; }}")
        segments.setFixedHeight(30)
        row = QHBoxLayout(segments)
        row.setContentsMargins(2, 2, 2, 2)
        row.setSpacing(2)
        self._mode_auto_seg = QPushButton("Сам, когда вопрос закончен")
        self._mode_manual_seg = QPushButton("Только по кнопке")
        for button, mode in ((self._mode_auto_seg, "auto"), (self._mode_manual_seg, "manual")):
            button.setCheckable(True)
            button.setFixedHeight(26)
            button.setStyleSheet(self._segment_style())
            button.clicked.connect(lambda _checked=False, chosen=mode: self._choose_mode(chosen))
            row.addWidget(button)
        grid.addWidget(segments, 0, 3, Qt.AlignLeft)

        # What the answers rest on.
        grid.addWidget(name("Резюме и вакансия", "Текстовые файлы, по которым Ghost отвечает о тебе"), 1, 0)
        self._profile_pick = QPushButton("Выбрать файлы…")
        self._profile_pick.setFixedHeight(26)
        self._profile_pick.setStyleSheet(self._link_style())
        self._profile_pick.clicked.connect(self._pick_profile)
        grid.addWidget(self._profile_pick, 1, 1, Qt.AlignLeft)

        # A screenshot with every question, not only on «Снимок».
        grid.addWidget(name("Снимок экрана к каждому вопросу",
                            "Выключено — экран уходит модели только по кнопке «Снимок».\n"
                            "Включено — с каждым вопросом, медленнее."), 1, 2)
        self._scr = _Switch(t["accent"])
        self._scr.setChecked(bool(self._cfg.get("screenshot", {}).get("enabled", True)))
        self._scr.toggled.connect(self._choose_screenshot_each)
        grid.addWidget(self._scr, 1, 3, Qt.AlignLeft)

        # Invisible to the call, visible to me.
        grid.addWidget(name("Скрывать Ghost на демонстрации экрана",
                            "В Zoom, Meet и скриншотах окна нет, а ты его видишь (KDE Plasma 6)"), 2, 2)
        self._capture_switch = _Switch(t["accent"])
        self._capture_switch.setChecked(self._hide_from_capture())
        self._capture_switch.toggled.connect(self._choose_hide_from_capture)
        grid.addWidget(self._capture_switch, 2, 3, Qt.AlignLeft)

        keys = QLabel("Ctrl+Enter — ответить · Ctrl+Shift+S — снимок · "
                      "Ctrl+Shift+H — спрятать · Ctrl+Shift+A — Авто/Ручной")
        keys.setStyleSheet(self._footer_text_style(t["text_3"]))
        grid.addWidget(keys, 3, 0, 1, 4)
        grid.setColumnStretch(1, 1)
        grid.setColumnStretch(3, 1)
        grid.setRowStretch(4, 1)
        return page

    @staticmethod
    def _widest(button: QPushButton, *texts: str) -> int:
        """Width that fits every label the button will ever show."""
        current = button.text()
        button.ensurePolished()
        widths = []
        for text in texts:
            button.setText(text if text.startswith(" ") or not current.startswith(" ") else " " + text)
            widths.append(button.sizeHint().width())
        button.setText(current)
        return max(widths)

    def _sync_run_buttons(self):
        """One run button at a time: Start while idle, Stop while listening."""
        running = self._stop.isEnabled()
        self._start.setVisible(not running)
        self._stop.setVisible(running)

    def _tool_button(self, name: str, text: str, tip: str, slot) -> QPushButton:
        button = QPushButton(" " + text)
        button.setIcon(icon(name, self._t["icon"], 17))
        button.setIconSize(QSize(17, 17))
        button.setToolTip(tip)
        button.setFixedHeight(28)
        button.setStyleSheet(self._segment_style())
        button.clicked.connect(slot)
        return button

    # ── blur behind the glass ──

    def _schedule_blur(self):
        if QApplication.platformName() != "xcb":
            return
        if self._blur_timer is None:
            self._blur_timer = QTimer(self)
            self._blur_timer.setSingleShot(True)
            self._blur_timer.timeout.connect(self._apply_blur_behind)
        self._blur_timer.start(40)

    def _blur_rects(self, scale: float = 1.0) -> list:
        """The rounded body as one-pixel strips in device pixels, the region KWin reads.

        The strips are cut after scaling: cut before, a 125 % screen leaves every
        fourth row of the corners unblurred, which shows as stripes.
        """
        body = self._body_rect()
        left, right = round(body.left() * scale), round(body.right() * scale)
        top, bottom = round(body.top() * scale), round(body.bottom() * scale)
        r = self._t["radius"] * scale
        rows = min(int(math.ceil(r)), (bottom - top) // 2)
        rects = []
        for row in range(rows):
            dy = r - row - 0.5
            inset = int(round(r - math.sqrt(max(r * r - dy * dy, 0.0))))
            rects.append((left + inset, top + row, right - left - 2 * inset, 1))
            rects.append((left + inset, bottom - row - 1, right - left - 2 * inset, 1))
        rects.append((left, top + rows, right - left, bottom - top - 2 * rows))
        return rects

    def _apply_blur_behind(self):
        """Ask KWin to blur what is behind the glass (the hint KWindowEffects sets)."""
        try:
            from Xlib import Xatom
            from Xlib.display import Display
        except ImportError:
            return
        data = [value for rect in self._blur_rects(self.devicePixelRatioF()) for value in rect]
        display = None
        try:
            display = Display()
            window = display.create_resource_object("window", int(self.winId()))
            atom = display.intern_atom("_KDE_NET_WM_BLUR_BEHIND_REGION")
            window.change_property(atom, Xatom.CARDINAL, 32, data)
            display.flush()
        except Exception as error:   # no X server, no KWin: plain tint still works
            logger.debug("blur behind unavailable: %s", error)
        finally:
            if display is not None:
                display.close()

    # ── style helpers ──

    def _segment_style(self):
        t = self._t
        return f"""
            QPushButton {{
                background: transparent; border: none; border-radius: 14px;
                padding: 5px 11px; color: {t['text']}; font-size: 13px; font-weight: 600;
                font-family: {t['font']};
            }}
            QPushButton:hover {{ background: {t['hover']}; }}
            QPushButton:pressed {{ background: {t['press']}; }}
            QPushButton:checked {{ background: {t['checked_bg']}; color: {t['checked_fg']}; }}
        """

    def _capsule_style(self, background, colour, pressed):
        t = self._t
        return f"""
            QPushButton {{
                background: {background}; border: 1px solid {t['button_rim']};
                border-radius: 17px;
                padding: 0 16px; color: {colour}; font-size: 13px; font-weight: 600;
                font-family: {t['font']};
            }}
            QPushButton:pressed {{ background: {pressed}; }}
            QPushButton:disabled {{ background: {t['group_bg']}; color: {t['disabled_fg']}; }}
        """

    def _link_style(self):
        t = self._t
        return f"""
            QPushButton {{
                background: transparent; border: none; border-radius: 9px;
                padding: 0 {TEXT_INSET}px; color: {t['text_2']}; font-size: 12px; font-weight: 500;
                font-family: {t['font']};
            }}
            QPushButton:hover {{ background: {t['hover']}; color: {t['text']}; }}
            QPushButton:pressed {{ background: {t['press']}; }}
            QPushButton:checked {{ color: {t['accent']}; }}
        """

    def _footer_text_style(self, color: str) -> str:
        return f"color: {color}; font-size: 12px; font-family: {self._t['font']};"

    def _combo_style(self):
        t = self._t
        return f"""
            QComboBox {{
                background: {t['field_bg']}; border: 1px solid {t['field_border']};
                border-radius: 13px; padding: 3px 26px 3px 12px; min-height: 20px;
                color: {t['text']}; font-size: 13px; font-weight: 600; font-family: {t['font']};
            }}
            QComboBox:hover {{ background: {t['hover']}; }}
            QComboBox::drop-down {{ border: none; width: 22px; subcontrol-position: center right; }}
            QComboBox::down-arrow {{ image: url("{icon_file('chevron-down', t['text_2'])}");
                                     width: 12px; height: 12px; }}
            QComboBox QAbstractItemView {{
                background: #ffffff; color: #1d1d1f; border: 1px solid rgba(0,0,0,0.12);
                padding: 4px; outline: none;
                selection-background-color: {t['selection']}; selection-color: white;
            }}
        """

    # ── content helpers ──

    @staticmethod
    def _short_path(p: str) -> str:
        if not p:
            return ""
        p = p.rstrip("/")
        return "…/" + "/".join(p.split("/")[-2:]) if p.count("/") > 2 else p

    def _welcome_html(self, listening: bool = False):
        hint = ("Слушаю. Ответ появится здесь, как только прозвучит вопрос." if listening
                else "Нажми «Слушать» — ответ появится здесь.")
        return f'<p style="color:{self._t["text_3"]}; line-height:135%;">{hint}</p>'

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
        if getattr(self, "_model_btn", None) is not None:
            self._model_btn.setText(self._model_text())

    # ── folder / settings ──

    def _pick_folder(self):
        start = self._cfg.get("backend", {}).get("workdir") or os.path.expanduser("~")
        d = QFileDialog.getExistingDirectory(self, "Папка проекта", start)
        if d:
            self._folder_btn.setText("  " + self._short_path(d))
            self._folder_btn.setToolTip(d)
            self._cfg.setdefault("backend", {})["workdir"] = d

    def _toggle_settings(self):
        if self._pages.currentIndex() == 1:
            self._show_answers()
        else:
            self._open_settings_page()

    def _open_settings_page(self):
        self._pages.setCurrentIndex(1)
        self._settings.setChecked(True)
        self._refresh_model_list()

    def _show_answers(self):
        self._pages.setCurrentIndex(0)
        self._settings.setChecked(False)

    def _profile_text(self) -> str:
        resume = (self._cfg.get("context") or {}).get("resume")
        return f"Резюме: {Path(str(resume)).stem[:18]}" if resume else "Резюме: не выбрано"

    def _model_text(self) -> str:
        if self._tool is not None and self._model is not None:
            return f"Модель: {self._current_tool().get('label', '')} · {self._model.currentText()}"
        return f"Модель: {self._cfg.get('backend', {}).get('model') or 'не выбрана'}"

    def _refresh_model_list(self):
        """Ask the endpoint which models it has; the answer arrives on the GUI thread."""
        if self._http_model is None or self._models_loading:
            return
        self._models_loading = True
        backend = dict(self._cfg.get("backend") or {})
        spec = dict(backend.get("http_spec") or {})
        spec.setdefault("model", backend.get("model") or "")
        relay = self._model_relay

        def fetch():
            names = []
            try:
                from llm_http import backend_from_spec
                names = backend_from_spec(spec).list_models()
            except Exception as error:          # noqa: BLE001 - an empty list is the honest answer
                logger.warning("model list unavailable: %s", type(error).__name__)
            relay.ready.emit([str(name) for name in names if name])

        threading.Thread(target=fetch, daemon=True, name="ghost-models").start()

    def _on_models(self, names: list):
        self._models_loading = False
        combo = self._http_model
        if combo is None:
            return
        current = combo.currentText()
        ordered = [current] + sorted(name for name in set(names) if name != current)
        combo.blockSignals(True)
        combo.clear()
        combo.addItems(ordered)
        combo.setCurrentIndex(0)
        combo.blockSignals(False)
        if not names:
            combo.setToolTip("Сервер не прислал список моделей — осталась текущая")

    def _choose_http_model(self, index: int):
        name = self._http_model.itemText(index)
        if not name:
            return
        # Only the name: the transport (http_spec) is never rewritten from the UI.
        self._cfg.setdefault("backend", {})["model"] = name
        self._remember(model=name)
        self._model_btn.setText(self._model_text())
        later = " — со следующего «Слушать»" if self._worker is not None else ""
        self._status_lbl.setText(f"● Модель: {name}{later}")

    def _choose_mode(self, mode: str):
        self._set_mode_ui(mode)
        setter = getattr(self._worker, "set_mode", None)
        if setter is not None:
            setter(self._mode)
        self._remember(mode=self._mode)

    def _choose_screenshot_each(self, on: bool):
        self._cfg.setdefault("screenshot", {})["enabled"] = bool(on)
        self._remember(screenshot_each=bool(on))

    def _hide_from_capture(self) -> bool:
        return bool((self._cfg.get("overlay") or {}).get("hide_from_capture", True))

    def _choose_hide_from_capture(self, on: bool):
        self._cfg.setdefault("overlay", {})["hide_from_capture"] = bool(on)
        self._remember(hide_from_capture=bool(on))
        self._apply_capture_flag()

    def _apply_capture_flag(self):
        """KDE: keep the overlay out of screen sharing and screenshots (or let it back)."""
        if QApplication.platformName() == "offscreen":
            return
        import kwin_exclude
        if kwin_exclude.supported():
            kwin_exclude.set_excluded_async(self._hide_from_capture())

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
        self._sync_run_buttons()

    def _on_stop(self):
        if self._cleanup_failed:
            return
        if self._worker is not None and not self._stopping:
            self._generation += 1
            self._stopping = True
            self._worker.stop()
        self._start.setEnabled(self._worker is None and not self._quit_close)
        self._stop.setEnabled(False)
        self._sync_run_buttons()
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
            self._sync_run_buttons()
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
        self._sync_run_buttons()
        if self._quit_close:
            self._finish_close()

    # ── pipeline signal handlers ──

    def _on_question(self, text):
        self._show_answers()
        self._status_lbl.setText("◐ Печатаю…")
        self._append_answer(f"Q: {text}", color=self._t["text_2"])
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
        self._leading(cur)
        self._answer_start = cur.position()
        self._answer_area.setTextCursor(cur)

    @staticmethod
    def _leading(cur):
        """Comfortable reading: 135% line height for answer paragraphs."""
        block = QTextBlockFormat()
        block.setLineHeight(135, QTextBlockFormat.LineHeightTypes.ProportionalHeight.value)
        cur.mergeBlockFormat(block)

    def _on_answer_chunk(self, text):
        """A streamed token — append inline so the answer types out live."""
        if not self._answer_pending:
            return
        self._got_chunks = True
        cur = self._answer_area.textCursor()
        cur.movePosition(_CURSOR_END)
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(self._t["text"]))
        cur.insertText(text, fmt)
        self._answer_area.setTextCursor(cur)
        self._answer_area.ensureCursorVisible()

    def _on_answer(self, text):
        if not self._answer_pending:
            return
        self._replace_answer(text, self._t["text"])
        self._answer_pending = False
        self._status_lbl.setText(f"● Ответ · {time.strftime('%H:%M')}")
        self._history.append(text)
        self.raise_()

    def _on_error(self, text):
        if self._answer_pending:
            self._replace_answer(text, self._t["danger"])
        else:
            self._append_answer(text, color=self._t["danger"])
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

    def _append_answer(self, text, color=None):
        color = color or self._t["text"]
        if not self._has_content:            # drop the welcome placeholder
            self._answer_area.clear()
            self._has_content = True
        cur = self._answer_area.textCursor()
        cur.movePosition(_CURSOR_END)
        if self._answer_area.toPlainText().strip():
            cur.insertBlock()                # force a new paragraph (real line break)
        self._leading(cur)
        fmt = QTextCharFormat()
        fmt.setForeground(QColor(color))
        cur.insertText(text, fmt)
        self._answer_area.setTextCursor(cur)
        self._answer_area.ensureCursorVisible()

    def _on_status(self, s):
        if s == "listening":
            self._status_lbl.setText("● Слушаю…")
            if not self._has_content:
                self._answer_area.setHtml(self._welcome_html(listening=True))

    # ── interview controls ──

    def _ask_from_input(self):
        text = self._input.text().strip()
        worker = self._worker
        if worker is None:
            self._status_lbl.setText("● Сначала нажми ▶ Слушать — я должен слушать интервью")
            return
        ask = getattr(worker, "ask_now", None)
        if ask is None or not ask(text or None):
            self._status_lbl.setText("● Пока нечего спрашивать")
            return
        self._input.clear()
        self._snap_btn.setIcon(icon("camera", self._t["icon"], 17))

    def _snap_now(self):
        """Take the screen and ask about it right away; a typed question goes with it."""
        worker = self._worker
        request = getattr(worker, "request_screenshot", None)
        if request is None:
            self._status_lbl.setText("● Снимок работает во время интервью — нажми ▶ Слушать")
            return
        request()
        self._snap_btn.setIcon(icon("camera", self._t["accent"], 17))
        ask = getattr(worker, "ask_now", None)
        typed = self._input.text().strip()
        if ask is not None and ask(typed or SNAP_QUESTION):
            self._input.clear()
            self._show_answers()
            self._status_lbl.setText("◐ Смотрю на экран…")
        else:
            self._status_lbl.setText("● Снимок экрана пойдёт в следующий ответ")

    def _toggle_mode(self):
        self._choose_mode("manual" if self._mode == "auto" else "auto")

    def _set_mode_ui(self, mode: str):
        self._mode = "manual" if str(mode).lower() == "manual" else "auto"
        for segment, value in ((getattr(self, "_mode_auto_seg", None), "auto"),
                               (getattr(self, "_mode_manual_seg", None), "manual")):
            if segment is not None:
                segment.setChecked(self._mode == value)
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
        self._profile_btn.setText(self._profile_text())
        refresh = getattr(self._worker, "refresh_context", None)
        if refresh is not None:
            refresh()
            self._status_lbl.setText("● Резюме обновлено: ответы опираются на него")

    def _on_transcript(self, text: str):
        short = text if len(text) <= 120 else text[:117] + "…"
        self._caption.setText(f"Слышу: {short}")

    def _on_metrics(self, total_ms: int, first_ms: int):
        # Colour tells about the first words, which is what the listener waits for.
        if first_ms >= 4000:
            colour = self._t["danger"]
        elif first_ms >= 2500:
            colour = self._t["warn"]
        else:
            colour = self._t["ok"]
        self._pace_lbl.setText(f"● первый ответ {first_ms / 1000:.1f} с · всего {total_ms / 1000:.1f} с")
        self._pace_lbl.setStyleSheet(self._footer_text_style(colour))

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
        self._schedule_blur()
        # An override-redirect window is a new KWin object after every map.
        QTimer.singleShot(300, self._apply_capture_flag)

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
            {"ask": self._remote_ask, "snap": self._remote_snap, "hide": self.toggle_hide,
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
        if self._worker is None:
            self._ask_from_input()                 # the overlay shows why
            return {"ok": False, "sent": False, "error": "нет интервью: сначала «Слушать»"}
        self._ask_from_input()
        return {"sent": True}

    def _remote_snap(self):
        """Answer the caller honestly: a snapshot needs a running interview."""
        armed = getattr(self._worker, "request_screenshot", None) is not None
        self._snap_now()
        if not armed:
            return {"ok": False, "armed": False, "error": "снимок нужен во время интервью"}
        return {"armed": True}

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
        """Ghost is quitting: `ghostctl` must fail loudly instead of hanging."""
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

    # ── background ──

    def _body_rect(self) -> QRectF:
        m = SHADOW_MARGIN
        return QRectF(self.rect()).adjusted(m, m, -m, -m)

    def paintEvent(self, e):
        t = self._t
        p = QPainter(self)
        p.setRenderHint(QPainter.Antialiasing)
        body = self._body_rect()
        radius = t["radius"]
        glass = QPainterPath()
        glass.addRoundedRect(body, radius, radius)

        # Soft shadow: rings that fade outwards, kept off the glass itself so
        # the tint over the blur stays clean.
        outside = QPainterPath()
        outside.addRect(QRectF(self.rect()))
        p.save()
        p.setClipPath(outside.subtracted(glass))
        p.setPen(Qt.NoPen)
        steps = SHADOW_MARGIN
        for i in range(steps, 0, -1):
            p.setBrush(QColor(0, 0, 0, max(1, t["shadow_alpha"] // steps)))
            p.drawRoundedRect(body.adjusted(-i, -i + 4, i, i + 2), radius + i, radius + i)
        p.restore()

        fill = QLinearGradient(0, body.top(), 0, body.bottom())
        fill.setColorAt(0.0, QColor(t["fill_top"]))
        fill.setColorAt(1.0, QColor(t["fill_bottom"]))
        p.fillPath(glass, QBrush(fill))

        p.setBrush(Qt.NoBrush)
        p.setPen(QPen(QColor(t["hairline"]), 1))
        p.drawRoundedRect(body, radius, radius)

        # The rim: light catching the edge of the material.
        if t.get("rim_diagonal"):
            rim = QLinearGradient(body.topLeft(), body.bottomRight())
            rim.setColorAt(0.0, QColor(t["rim_top"]))
            rim.setColorAt(0.45, QColor(t["rim_bottom"]))
            rim.setColorAt(1.0, QColor(t["rim_top"]))
        else:
            rim = QLinearGradient(0, body.top(), 0, body.bottom())
            rim.setColorAt(0.0, QColor(t["rim_top"]))
            rim.setColorAt(1.0, QColor(t["rim_bottom"]))
        inset = 0.5 + t["rim_w"] / 2
        p.setPen(QPen(QBrush(rim), t["rim_w"]))
        p.drawRoundedRect(body.adjusted(inset, inset, -inset, -inset), radius - inset, radius - inset)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._schedule_blur()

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
