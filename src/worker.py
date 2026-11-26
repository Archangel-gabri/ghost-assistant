"""
worker.py — the pipeline of one live interview.

Audio arrives on its own thread, the interviewer's turns are decided by the
question gate, and answers are produced by a single serial request thread: one
answer at a time, queued questions in order, and a newer question able to cancel
an answer that is still streaming. The GUI thread never waits for any of it.
"""

import logging
import queue
import threading
import time
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QThread, Signal

from audio_capture import AudioCapture
from conversation import Conversation
from interview_context import InterviewContext
from orchestrator import LLMSession
from question_gate import QuestionGate
from screen_monitor import ScreenGrabber
from session_record import InterviewRecord

logger = logging.getLogger("worker")

PROJECT_ROOT = Path(__file__).resolve().parent
MAX_QUEUED_QUESTIONS = 3


class PipelineWorker(QThread):
    """Runs capture → gate → model for one Start/Stop cycle."""

    question_detected = Signal(str)
    transcript_received = Signal(str)     # every spoken turn, answered or not
    answer_chunk = Signal(str)            # streaming: each fragment of the answer
    answer_ready = Signal(str)            # final full answer
    status_changed = Signal(str)
    error_occurred = Signal(str)
    metrics = Signal(int, int)            # total ms, first-token ms
    record_saved = Signal(str)            # path of the finished interview record

    def __init__(self, config: dict, parent=None):
        super().__init__(parent)
        self._cfg = config
        behavior = config.get("behavior") or {}
        self.mode = str(behavior.get("mode", "auto")).lower()
        self._interrupt_on_new = bool(behavior.get("interrupt_on_new_question", True))
        self._audio: Optional[AudioCapture] = None
        self._grabber: Optional[ScreenGrabber] = None
        self._session: Optional[LLMSession] = None
        self._gate = QuestionGate(
            fast_ms=int(behavior.get("fast_ms", 150)),
            medium_ms=int(behavior.get("medium_ms", 500)),
            slow_ms=int(behavior.get("slow_ms", 900)))
        self.context = InterviewContext.from_config(config, PROJECT_ROOT)
        self.conversation = Conversation(
            max_turns=int(behavior.get("history_turns", 14)),
            max_chars=int(behavior.get("history_chars", 12000)))
        self._record = self._open_record(behavior)
        self._stop_event = threading.Event()
        self._request_cancel = threading.Event()
        self._questions: queue.Queue = queue.Queue(maxsize=MAX_QUEUED_QUESTIONS)
        self._ask_thread: Optional[threading.Thread] = None
        self._answering = False
        # QThread.finished means run() returned, not that resource cleanup worked.
        self.cleanup_complete = False
        # One answer owns the model session and the screenshot at a time, and
        # cleanup waits for that callback to unwind before closing them.
        self._question_lock = threading.Lock()
        self._screenshot_requested = threading.Event()
        self._exclude_rect = None
        self._last_transcript = ""

    # ------------------------------------------------------------------
    # lifecycle
    # ------------------------------------------------------------------

    def _open_record(self, behavior: dict) -> Optional[InterviewRecord]:
        if not behavior.get("record", True):
            return None
        directory = behavior.get("records_dir", "records")
        path = Path(directory)
        if not path.is_absolute():
            path = PROJECT_ROOT / path
        try:
            return InterviewRecord(path, label=str(behavior.get("label", "")))
        except OSError:
            logger.warning("interview record directory is unusable")
            return None

    def run(self) -> None:
        """Start capture and the request thread; release everything on the way out."""
        try:
            if self._stop_event.is_set():
                return
            ss_cfg = self._cfg.get("screenshot", {})
            if ss_cfg.get("enabled", True) or ss_cfg.get("on_demand", True):
                self._grabber = ScreenGrabber(
                    output_path=str(PROJECT_ROOT / ss_cfg.get("path", "temp_screen.png")),
                    monitor_idx=ss_cfg.get("monitor", 0),
                    hash_threshold=ss_cfg.get("hash_threshold", 5),
                    max_side=int(ss_cfg.get("max_side", 1568)),
                    wayland=str(ss_cfg.get("wayland", "auto")),
                    # Under Wayland KWin refuses us but lets Spectacle take the screen.
                    spectacle="spectacle" if ss_cfg.get("spectacle", True) else None,
                )
            if self._stop_event.is_set():
                return

            be_cfg = self._cfg.get("backend", {})
            self._session = LLMSession(
                provider=be_cfg.get("provider", "claude"),
                model=be_cfg.get("model", "sonnet"),
                workdir=str(be_cfg.get("workdir", str(PROJECT_ROOT))),
                startup_timeout=be_cfg.get("startup_timeout", 15),
                response_timeout=be_cfg.get("response_timeout", 60),
                command=be_cfg.get("command"),
                codex_provider_spec=be_cfg.get("codex_provider_spec"),
                http_spec=be_cfg.get("http_spec"),
                context=self.context,
                conversation=self.conversation,
                prompt_config=self._cfg.get("prompt") or {},
            )
            if self._stop_event.is_set():
                return
            started = self._session.start()
            if self._stop_event.is_set():
                return
            if not started and self._session.mode == "configuration-error":
                self.error_occurred.emit(self._session.startup_error or "LLM configuration error")
                return

            self._ask_thread = threading.Thread(target=self._answer_loop,
                                                daemon=True, name="ghost-answers")
            self._ask_thread.start()

            self._audio = AudioCapture(
                on_question=self._on_question,
                on_error=self._on_audio_error,
                on_transcript=self._on_transcript,
                stop_event=self._stop_event,
                whisper_model=be_cfg.get("whisper_model", "small"),
                stt_backend=be_cfg.get("stt_backend", "faster-whisper"),
                language=be_cfg.get("language", "ru"),
                output_dir=str(PROJECT_ROOT),
                gate=self._gate,
                silence_timeout=float(be_cfg.get("silence_timeout", 0.6)),
            )
            if self._stop_event.is_set():
                return
            if not self._audio.start():
                if not self._stop_event.is_set():
                    self.error_occurred.emit("Audio capture failed — no loopback device")
                return
            if not self._stop_event.is_set():
                self.status_changed.emit("listening")
            self._stop_event.wait()
        except Exception as error:
            logger.error("Worker startup failed: %s", type(error).__name__)
            if not self._stop_event.is_set():
                self.error_occurred.emit(f"[error: {type(error).__name__}]")
        finally:
            self._stop_event.set()
            self._request_cancel.set()
            try:
                self._questions.put_nowait(None)
            except queue.Full:
                pass
            cleanup_complete = True
            # Close the model first: it is what an in-flight answer is waiting on.
            if self._session is not None:
                try:
                    self._session.close()
                except Exception as error:
                    cleanup_complete = False
                    logger.error("Worker cleanup failed: %s", type(error).__name__)
            thread = self._ask_thread
            if thread is not None and thread.is_alive() and thread is not threading.current_thread():
                thread.join(timeout=2)
                if thread.is_alive():
                    cleanup_complete = False
                    logger.error("Answer thread is still running; ownership retained")
            # Audio last: its callback may still be handing a question to the queue.
            if self._audio is not None:
                try:
                    self._audio.stop()
                except Exception as error:
                    cleanup_complete = False
                    logger.error("Worker cleanup failed: %s", type(error).__name__)
            with self._question_lock:
                if self._grabber is not None:
                    try:
                        self._grabber.close()
                    except Exception as error:
                        cleanup_complete = False
                        logger.error("Screen cleanup failed: %s", type(error).__name__)
            if self._record is not None and not self._record.closed:
                saved = self._record.finalize()
                if saved is not None:
                    self.record_saved.emit(str(saved))
            self.cleanup_complete = cleanup_complete
            if cleanup_complete:
                logger.info("Worker stopped")
            else:
                logger.error("Worker cleanup incomplete; resources retained")

    def stop(self) -> None:
        """Request stop without blocking the GUI on audio, processes or QThread."""
        self._stop_event.set()
        self._request_cancel.set()
        try:
            self._questions.put_nowait(None)
        except queue.Full:
            pass

    # ------------------------------------------------------------------
    # GUI-facing commands
    # ------------------------------------------------------------------

    def set_mode(self, mode: str) -> str:
        self.mode = "manual" if str(mode).lower() == "manual" else "auto"
        return self.mode

    def request_screenshot(self) -> None:
        """Attach the screen to the next answer (hotkey path)."""
        self._screenshot_requested.set()

    def set_exclude_rect(self, rect) -> None:
        """Tell the grabber where the overlay sits so it never reads its own answer."""
        self._exclude_rect = rect
        grabber = self._grabber
        if grabber is not None:
            grabber.set_exclude_rect(rect)

    def ask_now(self, text: Optional[str] = None) -> bool:
        """Manual trigger: ask this text, or the last thing the interviewer said."""
        question = (text or "").strip() or self._last_transcript.strip()
        if not question or self._stop_event.is_set():
            return False
        thread = self._ask_thread
        if thread is not None and thread.is_alive():
            return self._enqueue(question)
        self._request(question)
        return True

    def refresh_context(self) -> None:
        """Re-read resume/vacancy/knowledge without restarting the interview.

        The object is updated in place: the model session already holds it.
        """
        fresh = InterviewContext.from_config(self._cfg, PROJECT_ROOT)
        if self.context is not None:
            self.context.__dict__.update(fresh.__dict__)

    @property
    def record_path(self) -> Optional[Path]:
        return self._record.path if self._record is not None else None

    def pending_context(self) -> dict:
        return {"turns": self.conversation.turns, **self.context.status()}

    # ------------------------------------------------------------------
    # audio → queue
    # ------------------------------------------------------------------

    def _on_transcript(self, text: str) -> None:
        if self._stop_event.is_set():
            return
        self._last_transcript = text
        if self._record is not None:
            self._record.transcript(text)
        self.transcript_received.emit(text)

    def _on_question(self, question_text: str) -> None:
        """Called from the audio thread when the gate says the turn is a question."""
        if self._stop_event.is_set():
            return
        if self.mode == "manual":
            return                      # kept as the last transcript; Ask AI uses it
        self._request(question_text)

    def _request(self, question: str) -> None:
        """Answer from the calling thread, serialized against any other answer."""
        self._interrupt_current()
        self._answer(question)

    def _enqueue(self, question: str) -> bool:
        """Answer from the GUI without ever waiting for the model on it."""
        self._interrupt_current()
        try:
            self._questions.put_nowait(question)
            return True
        except queue.Full:
            logger.warning("answer queue is full; question dropped")
            return False

    def _interrupt_current(self) -> None:
        if self._answering and self._interrupt_on_new:
            self._request_cancel.set()   # drop the answer that is already outdated

    def _on_audio_error(self, message: str) -> None:
        if not self._stop_event.is_set():
            self.error_occurred.emit(message)

    # ------------------------------------------------------------------
    # request thread
    # ------------------------------------------------------------------

    def _answer_loop(self) -> None:
        while True:
            try:
                question = self._questions.get(timeout=0.2)
            except queue.Empty:
                if self._stop_event.is_set():
                    return
                continue
            if question is None or self._stop_event.is_set():
                return
            self._request_cancel.clear()
            try:
                self._answer(question)
            except Exception as error:
                logger.error("Answer request failed: %s", type(error).__name__)
                if not self._stop_event.is_set():
                    self.error_occurred.emit(f"[error: {type(error).__name__}]")

    def _answer(self, question_text: str) -> None:
        with self._question_lock:
            if self._stop_event.is_set() or self._session is None:
                return
            self._answering = True
            try:
                self.question_detected.emit(question_text)
                ss_path = self._screenshot_path()
                # Stop during a capture means this answer is already nobody's.
                if self._stop_event.is_set():
                    return
                self.status_changed.emit("processing")
                started = time.monotonic()
                try:
                    answer = self._session.ask_stream(
                        question_text,
                        on_chunk=self._emit_chunk,
                        screenshot_path=ss_path,
                        cancel=self._request_cancel,
                    )
                except Exception as error:
                    logger.error("LLM request failed: %s", type(error).__name__)
                    if not self._stop_event.is_set():
                        self.error_occurred.emit(f"[error: {type(error).__name__}]")
                    return

                if self._stop_event.is_set():
                    return

                total_ms = int((time.monotonic() - started) * 1000)
                first_ms = self._first_token_ms()
                self.metrics.emit(total_ms, first_ms if first_ms is not None else total_ms)

                status = getattr(answer, "status", "success")
                if status == "mock":
                    self.error_occurred.emit(f"[{self._session.provider} offline]")
                elif status != "success":
                    self.error_occurred.emit(str(answer))
                    if self._record is not None:
                        self._record.error(str(answer))
                elif not answer:
                    self.error_occurred.emit(f"[{self._session.provider} failed: no output]")
                else:
                    # The exchange becomes the context of the next question: the
                    # pipeline owns the dialogue, so any transport contributes.
                    self.conversation.add_question(question_text)
                    self.conversation.add_answer(str(answer))
                    self.answer_ready.emit(str(answer))
                    if self._record is not None:
                        self._record.answer(question_text, str(answer), total_ms)
                    self.status_changed.emit("listening")
            finally:
                self._answering = False

    def _first_token_ms(self) -> Optional[int]:
        session = self._session
        timings = getattr(session, "timings", None) if session is not None else None
        if not timings:
            return None
        return timings[-1].get("first_token_ms")

    def _screenshot_path(self) -> Optional[str]:
        """On demand (hotkey) or on every question when the profile asks for it."""
        ss_cfg = self._cfg.get("screenshot", {})
        if self._grabber is None:
            return None
        on_demand = self._screenshot_requested.is_set()
        if not on_demand and not ss_cfg.get("enabled", True):
            return None
        self._screenshot_requested.clear()
        try:
            if self._exclude_rect is not None:
                self._grabber.set_exclude_rect(self._exclude_rect)
            return str(self._grabber.grab_force())
        except Exception as error:
            logger.warning("Screenshot failed: %s", type(error).__name__)
            self.error_occurred.emit("[screenshot failed]")
            return None

    def _emit_chunk(self, chunk: str) -> None:
        if not self._stop_event.is_set():
            self.answer_chunk.emit(chunk)
