#!/usr/bin/env python3
"""
main.py — Ghost — invisible interview assistant.
Qt6 desktop application: listens to the call, keeps the dialogue, answers in an
overlay that only the candidate can see.

Usage:
    python main.py                 # the overlay
    python main.py --selftest      # what is wired up, what is not (no model call)
    python main.py --snapshot p.png  # the overlay as it looks, for docs and bug reports
    python main.py --once "Q"      # one question through the configured transport
    python main.py --cli           # terminal loop
    python main.py --debrief       # разbor of the newest interview record
    python main.py --debrief path/to/record.md
"""

import argparse
from contextlib import contextmanager
import logging
import os
import sys
from pathlib import Path

import yaml
from PySide6.QtWidgets import QApplication

PROJECT_ROOT = Path(__file__).resolve().parent

# Force X11 backend on Wayland for reliable overlay behavior
if "WAYLAND_DISPLAY" in os.environ and "DISPLAY" in os.environ:
    os.environ.setdefault("GDK_BACKEND", "x11")
    os.environ.setdefault("QT_QPA_PLATFORM", "xcb")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)-12s] %(levelname)s: %(message)s",
)
log = logging.getLogger("ghost")


def load_config(path: Path = None) -> dict:
    if path is None:
        path = PROJECT_ROOT / "config.yaml"
    with open(path) as f:
        return yaml.safe_load(f)


# ---------------------------------------------------------------------------
# GUI mode
# ---------------------------------------------------------------------------

def show_running_ghost(cfg: dict) -> bool:
    """A second launch brings the running Ghost forward instead of a copy on top."""
    from control import send_command

    configured = (cfg.get("overlay") or {}).get("control_socket")
    path = str(configured) if configured else None
    state = send_command({"cmd": "status"}, path=path, timeout=1.0)
    if not state.get("ok"):
        return False
    if state.get("hidden"):
        send_command({"cmd": "hide"}, path=path, timeout=3.0)   # hide toggles back
    print("Ghost уже запущен — показал его окно.", file=sys.stderr)
    return True


def run_gui(cfg: dict) -> int:
    from overlay_window import OverlayWindow

    if show_running_ghost(cfg):
        return 0

    app = QApplication(sys.argv)
    app.setApplicationName("Ghost")
    app.setOrganizationName("ghost")
    app.setQuitOnLastWindowClosed(False)

    icon_path = PROJECT_ROOT / "ghost.png"
    if icon_path.exists():
        from PySide6.QtGui import QIcon
        app.setWindowIcon(QIcon(str(icon_path)))

    window = OverlayWindow(cfg)
    window.show()

    return app.exec()


# ---------------------------------------------------------------------------
# CLI fallback
# ---------------------------------------------------------------------------

@contextmanager
def _cli_resources(cfg: dict):
    """Check LLM configuration before optional capture; always release resources."""
    from config_helper import ConfigBuilder

    builder = ConfigBuilder(cfg)
    session = builder.create_llm_session()
    grabber = None
    try:
        if not session.start() and session.mode == "configuration-error":
            raise ValueError(session.startup_error or "LLM configuration error")
        if cfg.get("screenshot", {}).get("enabled", True):
            grabber = builder.create_screen_grabber()
        yield session, grabber
    finally:
        try:
            if grabber is not None:
                grabber.close()
        finally:
            session.close()


def run_cli(cfg: dict) -> None:
    """Legacy terminal mode (kept for debugging)."""
    with _cli_resources(cfg) as (session, grabber):
        log.info(f"LLM: {session.provider}/{session.model} ({session.mode})")

        print("═" * 48)
        print("  Ghost — terminal mode")
        print(f"  LLM: {session.provider}/{session.model} ({session.mode})")
        print("  Type question, Enter to send, Ctrl+C to exit")
        print("═" * 48)

        try:
            while True:
                question = input("❯❯ ").strip()
                if not question:
                    continue
                if question.lower() in ("q", "quit", "exit", "выход"):
                    break
                ss_path = str(grabber.grab_force()) if grabber is not None else None
                answer = session.ask(question, screenshot_path=ss_path)
                print(f"\n  {answer}\n")
        except KeyboardInterrupt:
            print()


def run_once_cli(cfg: dict, question: str) -> None:
    with _cli_resources(cfg) as (session, grabber):
        ss_path = str(grabber.grab_force()) if grabber is not None else None
        answer = session.ask(question, screenshot_path=ss_path)
        print(answer)


# ---------------------------------------------------------------------------
# interview record debrief
# ---------------------------------------------------------------------------

def run_debrief(cfg: dict, record_path: str = "") -> None:
    """Ask the model to analyse a saved interview instead of answering a question."""
    from session_record import InterviewRecord

    path = Path(record_path) if record_path else _newest_record(cfg)
    if path is None or not path.is_file():
        raise SystemExit("Записей собеседования нет — сначала проведи интервью.")
    prompt = InterviewRecord.debrief_prompt_static(path.read_text(encoding="utf-8"),
                                                   language=(cfg.get("context") or {}).get("language", "ru"))
    with _cli_resources(cfg) as (session, _grabber):
        print(session.ask(prompt))


def _newest_record(cfg: dict):
    directory = Path((cfg.get("behavior") or {}).get("records_dir", "records"))
    if not directory.is_absolute():
        directory = PROJECT_ROOT / directory
    records = sorted(directory.glob("*.md")) if directory.is_dir() else []
    return records[-1] if records else None


# ---------------------------------------------------------------------------
# snapshot: the overlay as it really looks on this desktop
# ---------------------------------------------------------------------------

DEMO_QUESTION = "Расскажи, как ты тестировал REST API в Golf CRM"
DEMO_ANSWER = ("Golf CRM — REST API: 53 эндпоинта, FastAPI и PostgreSQL.\n"
               "Тесты: TestClient — успешный запрос, 422 на битом теле, доступ без авторизации; "
               "фикстура поднимает чистый стенд на каждый прогон.\n"
               "Практику с pytest-плагинами — проверить: в материалах подтверждённого списка нет.")


def run_snapshot(cfg: dict, path: str) -> int:
    """Open the overlay with a demo exchange, save a PNG, quit. No model, no audio."""
    from PySide6.QtCore import QTimer
    from overlay_window import OverlayWindow

    app = QApplication.instance() or QApplication(sys.argv)
    window = OverlayWindow(dict(cfg, overlay={**(cfg.get("overlay") or {}), "stealth": "none"}))
    window.show()

    def fill():
        window._on_transcript(DEMO_QUESTION)
        window._on_status("listening")
        window.show_answer(DEMO_ANSWER)
        window._on_metrics(4647, 3408)

    def capture():
        if window.grab().save(path):
            print(f"snapshot: {path}")
        else:
            print(f"snapshot failed: {path}", file=sys.stderr)
        window._quit_close = True
        window.close()
        app.quit()

    QTimer.singleShot(700, fill)
    QTimer.singleShot(1700, capture)
    return app.exec()


# ---------------------------------------------------------------------------
# selftest: everything that can be proven without spending a model request
# ---------------------------------------------------------------------------

def run_selftest(cfg: dict) -> int:
    from selftest import run_diagnostics

    return run_diagnostics(cfg)


# ---------------------------------------------------------------------------
# entry
# ---------------------------------------------------------------------------

def main():
    parser = argparse.ArgumentParser(description="Ghost — voice + screen assistant")
    parser.add_argument("--cli", action="store_true", help="Terminal-only mode")
    parser.add_argument("--once", type=str, metavar="QUESTION", help="Single-shot CLI")
    parser.add_argument("--debrief", nargs="?", const="", default=None, metavar="RECORD",
                        help="Разбор записанного собеседования")
    parser.add_argument("--selftest", action="store_true",
                        help="Проверить сборку: звук, STT, транспорт, экран, хоткеи")
    parser.add_argument("--snapshot", metavar="PATH", type=str, default=None,
                        help="Открыть оверлей с демо-ответом и сохранить PNG")
    parser.add_argument("--config", type=str, default=None, help="Path to config.yaml")
    args = parser.parse_args()

    cfg = load_config(Path(args.config) if args.config else None)

    if args.selftest:
        sys.exit(run_selftest(cfg))
    elif args.snapshot:
        sys.exit(run_snapshot(cfg, args.snapshot))
    elif args.debrief is not None:
        run_debrief(cfg, args.debrief)
    elif args.once:
        run_once_cli(cfg, args.once)
    elif args.cli:
        run_cli(cfg)
    else:
        sys.exit(run_gui(cfg))


if __name__ == "__main__":
    main()
