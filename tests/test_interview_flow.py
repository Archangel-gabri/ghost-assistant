"""Live-interview behaviour of the worker: modes, memory, pace, on-demand screen."""

import sys
import threading
import time
from collections import deque
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import worker as worker_module  # noqa: E402


class Result(str):
    def __new__(cls, text, status="success"):
        instance = super().__new__(cls, text)
        instance.status = status
        return instance


@pytest.fixture(scope="module")
def app():
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("QT_QPA_PLATFORM", "offscreen")
        application = QApplication.instance() or QApplication([])
    return application


def wait_for(app, predicate, timeout=2):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        app.processEvents()
        if predicate():
            return
        threading.Event().wait(0.005)
    assert predicate(), "the interview pipeline did not reach the expected state"


@pytest.fixture
def harness(monkeypatch, app, tmp_path):
    state = SimpleNamespace(sessions=[], audio=[], grabbers=[], workers=[], behavior=None,
                            answer=Result("кэш по репликам"), resumes=[], app=app)

    class FakeSession:
        provider = "fake"

        def __init__(self, **kwargs):
            self.kwargs = kwargs
            self.context = kwargs.get("context")
            self.conversation = kwargs.get("conversation")
            self.timings = deque(maxlen=20)
            self.calls = []
            self.closed = 0
            state.sessions.append(self)

        def start(self):
            return True

        def ask_stream(self, question, on_chunk, screenshot_path=None, cancel=None):
            started = time.monotonic()
            self.calls.append((question, screenshot_path))
            if state.behavior:
                return state.behavior(self, question, on_chunk, cancel)
            on_chunk("черновик")
            answer = state.answer
            self.timings.append({
                "ms": int((time.monotonic() - started) * 1000),
                "first_token_ms": 1, "status": "success"})
            return answer

        def close(self):
            self.closed += 1

    class FakeAudio:
        def __init__(self, on_question, **kwargs):
            self.callback = on_question
            self.transcript = kwargs.get("on_transcript")
            self.gate = kwargs.get("gate")
            self.silence_timeout = kwargs.get("silence_timeout")
            self.whisper_model = kwargs.get("whisper_model")
            self.started = False
            self.stopped = 0
            state.audio.append(self)

        def say(self, text):
            """What the real capture does: caption first, then the gated question."""
            if self.transcript:
                self.transcript(text)
            self.callback(text)

        def start(self):
            self.started = True
            return True

        def stop(self):
            self.stopped += 1

    class FakeGrabber:
        def __init__(self, **kwargs):
            self.calls = []
            self.excluded = []
            self.closed = 0
            state.grabbers.append(self)

        def grab_force(self):
            self.calls.append(len(self.excluded))
            return tmp_path / "shot.png"

        def set_exclude_rect(self, rect):
            self.excluded.append(rect)

        def close(self):
            self.closed += 1

    monkeypatch.setattr(worker_module, "LLMSession", FakeSession)
    monkeypatch.setattr(worker_module, "AudioCapture", FakeAudio)
    monkeypatch.setattr(worker_module, "ScreenGrabber", FakeGrabber)

    def new_worker(**behavior):
        config = {
            "screenshot": {"enabled": False, "on_demand": True, "path": "unused.png",
                           "monitor": 0, "hash_threshold": 5},
            "backend": {"provider": "fake", "response_timeout": 5},
            "behavior": {"record": True, "records_dir": str(tmp_path / "records"),
                         "label": "acme", **behavior},
        }
        resume = tmp_path / "resume.md"
        state.resumes.append(resume)
        config["context"] = {"resume": str(resume), "language": "ru"}
        worker = worker_module.PipelineWorker(config)
        state.workers.append(worker)
        return worker

    state.new_worker = new_worker
    state.tmp = tmp_path
    yield state
    for worker in state.workers:
        worker._stop_event.set()
        worker._request_cancel.set()


def started_worker(harness, **behavior):
    worker = harness.new_worker(**behavior)
    worker.start()
    wait_for(harness.app, lambda: bool(harness.audio) and harness.audio[0].started)
    return worker


def test_auto_mode_answers_the_interviewer_without_a_click(harness):
    worker = started_worker(harness, mode="auto")
    ready = []
    worker.answer_ready.connect(ready.append)
    harness.audio[0].say("Как вы инвалидируете кэш?")
    wait_for(harness.app, lambda: ready == ["кэш по репликам"])
    assert harness.sessions[0].calls[0][0] == "Как вы инвалидируете кэш?"
    worker.stop()


def test_manual_mode_only_shows_the_caption_until_the_candidate_asks(harness):
    worker = started_worker(harness, mode="manual")
    ready, captions = [], []
    worker.answer_ready.connect(ready.append)
    worker.transcript_received.connect(captions.append)
    harness.audio[0].say("Расскажи про миграцию")
    wait_for(harness.app, lambda: captions == ["Расскажи про миграцию"])
    assert ready == []
    assert harness.sessions[0].calls == []

    assert worker.ask_now() is True
    wait_for(harness.app, lambda: harness.sessions[0].calls)
    assert harness.sessions[0].calls[0][0] == "Расскажи про миграцию"
    worker.stop()


def test_typed_question_does_not_wait_for_the_microphone(harness):
    worker = started_worker(harness, mode="manual")
    worker.ask_now("Сколько времени заняла миграция?")
    wait_for(harness.app, lambda: harness.sessions[0].calls)
    assert harness.sessions[0].calls[0][0] == "Сколько времени заняла миграция?"
    worker.stop()


def test_the_answer_pace_is_reported_for_the_pace_label(harness):
    worker = started_worker(harness)
    seen = []
    worker.metrics.connect(lambda total, first: seen.append((total, first)))
    harness.audio[0].say("вопрос")
    wait_for(harness.app, lambda: seen)
    total, first = seen[0]
    assert first == 1, "time to the first characters is what the transport reports"
    assert total >= harness.sessions[0].timings[-1]["ms"], \
        "the worker must measure the whole request, not reuse the transport's number"
    worker.stop()


def test_the_previous_exchange_is_carried_into_the_next_one(harness):
    worker = started_worker(harness)
    ready = []
    worker.answer_ready.connect(ready.append)
    harness.audio[0].say("Расскажи про миграцию")
    wait_for(harness.app, lambda: ready)
    conversation = harness.sessions[0].conversation
    assert conversation.turns == 1
    assert "миграцию" in conversation.transcript()
    worker.stop()


def test_screen_is_captured_only_when_the_candidate_asks_for_it(harness):
    worker = started_worker(harness)
    ready = []
    worker.answer_ready.connect(ready.append)

    harness.audio[0].say("Первый вопрос")
    wait_for(harness.app, lambda: ready)
    assert harness.grabbers[0].calls == [], "the screen must not be sent with every question"

    worker.request_screenshot()
    ready.clear()
    harness.audio[0].say("Вот задача на экране")
    wait_for(harness.app, lambda: ready)
    assert len(harness.grabbers[0].calls) == 1
    assert harness.sessions[0].calls[-1][1] is not None
    worker.stop()


def test_the_overlay_geometry_is_excluded_from_the_screenshot(harness):
    worker = started_worker(harness)
    worker.set_exclude_rect((100, 900, 800, 200))
    ready = []
    worker.answer_ready.connect(ready.append)
    harness.audio[0].say("что на экране?")
    wait_for(harness.app, lambda: ready)
    assert (100, 900, 800, 200) in harness.grabbers[0].excluded
    worker.stop()


def test_the_dialogue_is_written_down_for_the_debrief(harness):
    worker = started_worker(harness)
    ready = []
    worker.answer_ready.connect(ready.append)
    saved = []
    worker.record_saved.connect(saved.append)
    harness.audio[0].say("Почему реплики, а не шардинг?")
    wait_for(harness.app, lambda: ready)
    worker.stop()
    wait_for(harness.app, lambda: saved)
    text = Path(saved[0]).read_text(encoding="utf-8")
    assert "Почему реплики" in text
    assert "кэш по репликам" in text


def test_a_resume_written_after_the_start_is_picked_up_without_restarting(harness):
    worker = started_worker(harness)
    session = harness.sessions[0]
    assert "Резюме кандидата" not in session.context.system_prompt()
    (harness.tmp / "resume.md").write_text("4 года Python, миграции баз данных", encoding="utf-8")
    worker.refresh_context()
    prompt = session.context.system_prompt()
    assert "Резюме кандидата" in prompt
    assert "миграции баз данных" in prompt
    worker.stop()


def test_a_newer_question_interrupts_an_outdated_answer(harness):
    inside = threading.Event()

    def slow(session, question, on_chunk, cancel):
        if question == "первый":
            inside.set()
            assert cancel.wait(2), "the answer that fell behind must be cancelled"
            return Result("[cancelled]", "cancelled")
        return Result("второй ответ")

    harness.behavior = slow
    worker = started_worker(harness)
    ready = []
    worker.answer_ready.connect(ready.append)

    first = threading.Thread(target=lambda: worker._on_question("первый"), daemon=True)
    first.start()
    assert inside.wait(2)
    worker._on_question("второй")
    assert worker._request_cancel.wait(2), "a new question must cancel the stale answer"
    first.join(3)
    wait_for(harness.app, lambda: ready == ["второй ответ"])
    worker.stop()
