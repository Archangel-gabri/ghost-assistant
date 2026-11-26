"""Candidate materials, dialogue memory, interview record and screenshot hygiene."""

import os
import sys
from pathlib import Path
from types import SimpleNamespace

from PIL import Image

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from conversation import Conversation  # noqa: E402
from interview_context import BM25Index, InterviewContext, chunk_text, fill  # noqa: E402
from screen_monitor import ScreenGrabber  # noqa: E402
from session_record import InterviewRecord  # noqa: E402


# ── dialogue memory ──

def test_answers_become_the_context_of_the_next_question():
    talk = Conversation()
    talk.add_question("Расскажи про миграцию базы")
    talk.add_answer("Мигрировали на реплики, p95 упал в 8 раз")
    talk.add_question("А почему именно реплики?")
    messages = talk.messages()
    assert messages == [
        {"role": "user", "content": "Расскажи про миграцию базы"},
        {"role": "assistant", "content": "Мигрировали на реплики, p95 упал в 8 раз"},
    ]
    assert "реплики" in talk.transcript()


def test_an_unanswered_question_is_replaced_not_stacked():
    talk = Conversation()
    talk.add_question("Первый вопрос")
    talk.add_question("Второй вопрос")
    talk.add_answer("ответ")
    assert talk.messages() == [{"role": "user", "content": "Второй вопрос"},
                               {"role": "assistant", "content": "ответ"}]


def test_the_oldest_pairs_fall_out_but_the_recent_ones_stay():
    talk = Conversation(max_turns=3)
    for index in range(10):
        talk.add_exchange(f"вопрос {index}", f"ответ {index}")
    kept = talk.window()
    assert len(kept) == 3
    assert kept[-1] == ("вопрос 9", "ответ 9")


def test_a_char_budget_limits_a_long_interview():
    talk = Conversation(max_turns=100, max_chars=400)
    for index in range(40):
        talk.add_exchange("x" * 60, "y" * 60)
    assert sum(len(q) + len(a) for q, a in talk.window()) <= 400 + 120


# ── candidate materials ──

def test_resume_and_vacancy_reach_the_system_prompt():
    context = InterviewContext(resume="Вадим, 4 года Python, мигрировал базу на реплики",
                               job_description="Нужен инженер с опытом highload-сервисов")
    system = context.system_prompt()
    assert "Резюме кандидата" in system and "реплики" in system
    assert "Вакансия" in system and "highload" in system
    assert "невидимый ассистент" in system


def test_knowledge_base_returns_the_passage_that_answers_the_question():
    documents = [
        "Проект кэша. Redis, инвалидация по событиям, p95 84 мс.",
        "Проект отчётности. Airflow, nightly batch, ничего про кэш.",
    ]
    context = InterviewContext(knowledge_documents=documents, kb_chunks=1)
    passages = context.retrieve("как ты инвалидировал кэш")
    assert passages and "Redis" in passages[0]
    assert all("Airflow" not in passage for passage in passages)


def test_bm25_prefers_the_document_that_uses_the_words():
    index = BM25Index(["очереди kafka consumer lag", "отчётность и дашборды"])
    found = index.search("задержки в очередях kafka", k=1)
    assert found and "kafka" in found[0][0]


def test_placeholders_survive_braces_inside_a_transcript():
    assert fill("вопрос: {question}", {"question": "если {x} > 1?"}) == "вопрос: если {x} > 1?"


def test_user_message_carries_dialogue_and_screenshot_note():
    context = InterviewContext()
    message = context.user_message("Как ты тестировал?", transcript="Вопрос: про тесты",
                                   screenshot_path="/tmp/s.png")
    assert "Как ты тестировал?" in message
    assert "про тесты" in message
    assert "/tmp/s.png" in message


def test_from_config_reads_files_relative_to_the_project(tmp_path):
    (tmp_path / "resume.md").write_text("Опыт: 4 года Python", encoding="utf-8")
    materials = tmp_path / "materials"
    materials.mkdir()
    (materials / "company.md").write_text(
        "Компания спрашивает про шардинг и консистентность.", encoding="utf-8")
    context = InterviewContext.from_config({
        "context": {"resume": "resume.md", "knowledge_dir": "materials",
                    "knowledge_chunks": 2, "custom_instructions": "только факты"},
    }, tmp_path)
    assert "4 года Python" in context.system_prompt()
    assert "шардинг" in context.retrieve("про шардинг")[0]
    assert "только факты" in context.system_prompt()


def test_a_missing_file_degrades_to_no_materials_instead_of_crashing(tmp_path):
    context = InterviewContext.from_config({"context": {"resume": "нет-такого.md"}}, tmp_path)
    assert context.resume == ""


def test_chunking_glues_short_paragraphs_and_splits_long_ones():
    chunks = chunk_text("короткий\n\nещё короткий\n\n" + "д" * 2500, max_chars=900)
    assert any("ещё короткий" in chunk for chunk in chunks)
    assert all(len(chunk) <= 900 for chunk in chunks)


# ── interview record ──

def test_record_keeps_the_dialogue_and_the_answer_pace(tmp_path):
    record = InterviewRecord(tmp_path / "records", label="Acme backend", started=1_700_000_000)
    record.transcript("Расскажи про нагрузочное тестирование")
    record.answer("Расскажи про нагрузочное тестирование", "k6, 5k RPS, p99 210 мс", ms=1350)
    saved = record.finalize()
    text = saved.read_text(encoding="utf-8")
    assert "Acme backend" in text
    assert "нагрузочное тестирование" in text
    assert "1.4 с" in text
    assert os.stat(saved).st_mode & 0o077 == 0o000
    jsonl = list((tmp_path / "records").glob("*.jsonl"))
    assert jsonl and "k6" in jsonl[0].read_text(encoding="utf-8")
    assert record.finalize() is None, "a closed record is written once"


def test_record_directory_is_private(tmp_path):
    record = InterviewRecord(tmp_path / "recs", label="x")
    assert os.stat(record.directory).st_mode & 0o077 == 0o000
    record.finalize()


def test_debrief_prompt_carries_the_record_and_a_language():
    record = InterviewRecord(Path("/tmp"), label="")
    record.transcript("вопрос")
    prompt = record.debrief_prompt("ru")
    assert "Разбери" in prompt and "вопрос" in prompt


# ── screenshot must not contain the assistant ──

class FakeCapture:
    """A monitor whose picture is a flat colour, plus a grab counter."""

    def __init__(self, width=800, height=600, left=0, top=0, colour=(20, 40, 60)):
        self.monitors = [{"left": left, "top": top, "width": width, "height": height}]
        self.pixel = bytes((colour[2], colour[1], colour[0], 255)) * (width * height)

    def grab(self, monitor):
        return SimpleNamespace(width=monitor["width"], height=monitor["height"],
                               bgra=self.pixel)

    def close(self):
        pass


def _grabber(tmp_path, **kwargs):
    grabber = ScreenGrabber(output_path=str(tmp_path / "shot.png"), **kwargs)
    grabber._sct = FakeCapture()
    return grabber


def test_the_overlay_region_is_blanked_before_the_image_leaves_the_machine(tmp_path):
    grabber = _grabber(tmp_path)
    grabber.set_exclude_rect((100, 100, 200, 80))
    path = grabber.grab_force()
    img = Image.open(path).convert("RGB")
    assert img.getpixel((150, 120)) == (255, 255, 255)
    assert img.getpixel((50, 50)) != (255, 255, 255)
    grabber.close()


def test_a_rect_outside_the_screen_changes_nothing(tmp_path):
    grabber = _grabber(tmp_path)
    grabber.set_exclude_rect((5000, 5000, 300, 200))
    img = Image.open(grabber.grab_force()).convert("RGB")
    assert img.getpixel((400, 300)) != (255, 255, 255)
    grabber.close()


def test_frames_are_downscaled_for_the_vision_route(tmp_path):
    grabber = ScreenGrabber(output_path=str(tmp_path / "big.png"), max_side=400)
    grabber._sct = FakeCapture(width=1600, height=1000)
    img = Image.open(grabber.grab_force())
    assert max(img.size) <= 400
    grabber.close()


def test_an_unchanged_screen_is_not_sent_twice(tmp_path):
    grabber = _grabber(tmp_path)
    assert grabber.grab() is not None
    assert grabber.grab() is None, "the same picture must not be uploaded again"
    grabber.close()


def test_garbage_exclude_values_are_ignored(tmp_path):
    grabber = _grabber(tmp_path)
    for value in (None, "not a rect", (0, 0, 0, 0), ("a", "b", "c", "d")):
        grabber.set_exclude_rect(value)
    assert grabber._exclude is None
    grabber.close()


# ── Wayland: Spectacle as the second route, never a black frame (26.11.2026) ──

def _busy_png(width=800, height=600) -> bytes:
    import io
    import random
    rnd = random.Random(1)
    img = Image.new("RGB", (width, height))
    img.putdata([(rnd.randrange(256), rnd.randrange(256), rnd.randrange(256))
                 for _ in range(width * height)])
    buffer = io.BytesIO()
    img.save(buffer, "PNG")
    return buffer.getvalue()


def test_when_kwin_refuses_spectacle_takes_the_screen(tmp_path, monkeypatch):
    import screen_monitor

    monkeypatch.setattr(screen_monitor.kwin_capture, "supported", lambda: True)
    monkeypatch.setattr(screen_monitor.kwin_capture, "capture_area", lambda region, transport=None: None)
    monkeypatch.setattr(screen_monitor, "shutil", SimpleNamespace(which=lambda name: "/usr/bin/" + name))
    frame = _busy_png()

    def fake_run(argv, **_kwargs):
        Path(argv[argv.index("--output") + 1]).write_bytes(frame)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(screen_monitor.subprocess, "run", fake_run)
    grabber = ScreenGrabber(output_path=str(tmp_path / "s.png"), spectacle="spectacle")
    grabber._sct = FakeCapture()
    path = grabber.grab_force()
    assert grabber.backend == "spectacle"
    assert Image.open(path).size == (800, 600)
    grabber.close()


def test_a_black_wayland_frame_is_refused_not_sent(tmp_path, monkeypatch):
    import pytest
    import screen_monitor

    monkeypatch.setattr(screen_monitor.kwin_capture, "supported", lambda: True)
    monkeypatch.setattr(screen_monitor.kwin_capture, "capture_area", lambda region, transport=None: None)
    grabber = ScreenGrabber(output_path=str(tmp_path / "b.png"))     # no Spectacle
    grabber._sct = FakeCapture(colour=(0, 0, 0))
    with pytest.raises(RuntimeError, match="black"):
        grabber.grab_force()
    grabber.close()
