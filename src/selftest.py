"""
selftest.py — is Ghost actually wired up, proved without spending a model request.

Every line is a local fact: a loopback source exists, the STT model is on disk,
the HTTP endpoint accepts the key, the screenshot does not contain our own
overlay, the hotkeys can be grabbed. Nothing here calls the microphone or
generates a completion, so it can run before an interview in a couple of seconds.
"""

import os
import socket
import time
from pathlib import Path

OK, WARN, FAIL = "OK  ", "—   ", "FAIL"


def _line(state: str, what: str, detail: str = "") -> str:
    return f"{state} {what}{': ' + detail if detail else ''}"


def run_diagnostics(config: dict) -> int:
    from pathlib import Path as _P

    root = _P(__file__).resolve().parent
    backend = config.get("backend") or {}
    behavior = config.get("behavior") or {}
    provider = backend.get("provider", "claude")
    failures = 0

    print("Ghost — самопроверка сборки\n")

    # ── what will answer ──
    print(_line(OK, f"транспорт ответа: {provider}",
                f"{backend.get('model', '')} · режим {behavior.get('mode', 'auto')}"))
    if provider == "http":
        failures += _check_http(backend)
    else:
        failures += _check_cli(provider, backend)

    # ── what will hear ──
    failures += _check_stt(backend)
    failures += _check_audio_source()

    # ── what the model will see ──
    failures += _check_context(config, root)
    failures += _check_screenshot(config, root)
    failures += _check_hotkeys(config)
    _check_control_socket()
    _check_records(config, root)

    print("\nГотово." if not failures else f"\nТребует внимания: {failures}")
    return 1 if failures else 0


def _check_http(backend: dict) -> int:
    try:
        from llm_http import HTTPConfigurationError, backend_from_spec
    except ImportError as error:
        return _report(FAIL, "http-транспорт не импортируется", type(error).__name__)
    spec = dict(backend.get("http_spec") or {})
    spec.setdefault("model", backend.get("model", ""))
    try:
        client = backend_from_spec(spec)
    except HTTPConfigurationError as error:
        return _report(FAIL, "endpoint не настроен", str(error))
    started = time.monotonic()
    try:
        models = client.list_models()
    except HTTPConfigurationError as error:
        return _report(FAIL, "ключ отклонён", str(error))
    ms = int((time.monotonic() - started) * 1000)
    if not models:
        return _report(WARN, "список моделей недоступен", "ключ и адрес проверятся на первом вопросе")
    allowed = client.model in models
    if allowed:
        return _report(OK, f"endpoint отвечает за {ms} мс", f"{len(models)} моделей, {client.model} среди них")
    return _report(FAIL, f"модель {client.model} не разрешена ключом",
                   "выбери одну из /models")


def _check_cli(provider: str, backend: dict) -> int:
    import shutil

    binary = {"claude": "claude", "codex": "codex"}.get(provider)
    if binary is None:
        command = str(backend.get("command") or "").split()
        binary = command[0] if command else ""
    if binary and (shutil.which(binary) or Path(f"~/.local/bin/{binary}").expanduser().is_file()):
        return _report(OK, f"CLI {binary} найден",
                       "для живых интервью быстрее http-транспорт (behavior/transport)")
    return _report(FAIL, f"CLI {binary or '?'} не найден", "распознавание будет, ответов не будет")


def _check_stt(backend: dict) -> int:
    import glob

    size = backend.get("whisper_model", "small")
    if os.environ.get("GROQ_API_KEY"):
        return _report(OK, "STT: Groq whisper-large-v3-turbo", "облако, ключ в окружении")
    try:
        import faster_whisper  # noqa: F401
    except ImportError:
        return _report(FAIL, "STT: faster-whisper не установлен", "pip install faster-whisper")
    root = Path.home() / f".cache/huggingface/hub/models--Systran--faster-whisper-{size}"
    weights = [entry for entry in glob.glob(str(root / "snapshots" / "*" / "model.bin"))]
    complete = [entry for entry in weights if Path(entry).resolve().stat().st_size > 10_000_000] \
        if weights else []
    if complete:
        megabytes = Path(complete[0]).resolve().stat().st_size // (1024 * 1024)
        return _report(OK, f"STT: локальный faster-whisper/{size}", f"веса на диске: {megabytes} МБ")
    if weights:
        partial = Path(weights[0]).resolve().stat().st_size // 1024
        return _report(WARN, f"STT: модель {size} скачана не вся",
                       f"веса {partial} КБ — перекачай: hf download Systran/faster-whisper-{size}")
    return _report(WARN, f"STT: модели {size} нет в кэше",
                   f"первый вопрос скачает её (hf download Systran/faster-whisper-{size})")


def _check_audio_source() -> int:
    try:
        from audio_capture import AudioCapture
    except ImportError as error:
        return _report(FAIL, "аудиомодуль не импортируется", type(error).__name__)
    try:
        capture = AudioCapture(on_question=lambda _text: None)
        resolved = capture._resolve_source()
    except Exception as error:
        return _report(FAIL, "список аудиовходов недоступен", type(error).__name__)
    if resolved is None:
        return _report(FAIL, "нет loopback-источника",
                       "нужен монитор динамика: PipeWire sink monitor или parec")
    backend, source = resolved
    return _report(OK, f"слышно системный звук ({backend})", str(source))


def _check_context(config: dict, root: Path) -> int:
    from interview_context import InterviewContext

    context = InterviewContext.from_config(config, root)
    status = context.status()
    if not (status["resume_chars"] or status["job_chars"]):
        return _report(WARN, "профиль кандидата пуст",
                       "без резюме ответы будут общими: context.resume / кнопка «Профиль»")
    return _report(OK, "профиль кандидата загружен",
                   f"резюме {status['resume_chars']} зн · вакансия {status['job_chars']} зн "
                   f"· база {status['kb_chunks']} фрагм.")


def _check_screenshot(config: dict, root: Path) -> int:
    from screen_monitor import ScreenGrabber

    ss_cfg = config.get("screenshot") or {}
    out = str(root / "selftest-screen.png")
    try:
        grabber = ScreenGrabber(output_path=out, wayland=str(ss_cfg.get("wayland", "auto")))
    except Exception as error:
        return _report(WARN, "экран не снимается", type(error).__name__)
    region = (40, 40, 400, 300)
    try:
        import kwin_capture

        grabber.set_exclude_rect(region)
        path = grabber.grab_force()
        from PIL import Image

        img = Image.open(path)
        screen = grabber._sct.monitors[0] if grabber._sct is not None else None
        detail = "кадр с деталями"
        if screen is not None:
            center_x = int((region[0] + region[2] / 2) * img.width / screen["width"])
            center_y = int((region[1] + region[3] / 2) * img.height / screen["height"])
            probe = img.convert("RGB").getpixel((min(center_x, img.width - 1),
                                                 min(center_y, img.height - 1)))
            if probe != (255, 255, 255):
                return _report(WARN, "область оверлея не закрыта в снимке", f"пиксель {probe}")
            grabber.set_exclude_rect(None)
            if kwin_capture.looks_empty((root / "selftest-screen.png").read_bytes()):
                detail = ("кадр без деталей — X11-grab под Wayland чёрный; "
                          "поставь jeepney (screenshot.wayland: auto) или работай на X11")
        backend = grabber.backend or "неизвестно"
        if detail.startswith("кадр с"):
            return _report(OK, f"снимок экрана: бэкенд {backend}, оверлей вырезан", str(img.size))
        return _report(WARN, f"снимок экрана: бэкенд {backend}", detail)
    except Exception as error:
        return _report(WARN, "проверка снимка не удалась", type(error).__name__)
    finally:
        grabber.close()
        (root / "selftest-screen.png").unlink(missing_ok=True)


def _check_hotkeys(config: dict) -> int:
    from hotkeys import Hotkeys, available, configured_combos

    combos = configured_combos(config)
    if not available():
        return _report(WARN, "глобальные хоткеи недоступны",
                       "без X11 клавиши работают, только когда оверлей в фокусе; "
                       "надёжнее — привязка ghostctl")
    manager = Hotkeys()
    for action, combo in combos.items():
        manager.bind(combo, lambda: None)
    started = manager.start()
    grabbed = set(manager.names)
    manager.stop()
    missing = [combo for combo in combos.values() if combo not in grabbed]
    wayland = os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland"
    if not started or not grabbed:
        return _report(WARN, "ни одна клавиша не перехвачена",
                       "их заняло другое приложение — поменяй hotkeys в конфиге "
                       "или привяжи ghostctl")
    hint = ("KDE: Global Shortcuts → Command → python3 src/ghostctl.py snap")
    if wayland:
        return _report(WARN, "клавиши перехвачены, но сессия Wayland",
                       "X11-grab видит только X11-окна; нативным приложениям "
                       f"нужна привязка ghostctl ({hint})")
    if missing:
        return _report(WARN, "перехвачены не все клавиши",
                       "не отдали: " + ", ".join(missing) + f"; для них — ghostctl ({hint})")
    return _report(OK, "глобальные клавиши перехватываются",
                   ", ".join(f"{action}={combo}" for action, combo in combos.items()))


def _check_control_socket() -> int:
    from control import default_socket_path

    path = default_socket_path()
    probe = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    probe.settimeout(0.3)
    try:
        probe.connect(str(path))
        return _report(OK, "ghostctl отвечает", f"{path} — запущенный Ghost")
    except OSError:
        return _report(OK, "ghostctl: сокет свободен",
                       f"{path} — привяжи сюда клавишу в KDE (Command: "
                       f"python3 src/ghostctl.py snap)")
    finally:
        probe.close()


def _check_records(config: dict, root: Path) -> None:
    from session_record import InterviewRecord

    directory = Path((config.get("behavior") or {}).get("records_dir", "records"))
    if not directory.is_absolute():
        directory = root / directory
    try:
        InterviewRecord(directory, label="selftest").finalize()
        existing = sorted(directory.glob("*_selftest*"))
        for stale in existing:
            stale.unlink(missing_ok=True)
        _report(OK, "запись собеседования пишется", str(directory))
    except OSError as error:
        _report(WARN, "папка записей недоступна", str(error))


def _report(state: str, what: str, detail: str = "") -> int:
    print(_line(state, what, detail))
    return 1 if state == FAIL else 0
