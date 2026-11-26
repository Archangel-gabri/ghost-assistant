"""Question gate: when a spoken turn deserves an answer, and when it does not."""

import sys
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from question_gate import QuestionGate, classify, is_small_talk, looks_like_question  # noqa: E402


def test_closed_question_fires_immediately():
    gate = QuestionGate()
    gate.feed("Почему кэш инвалидируют по TTL, а не по событию?", timestamp=100.0)
    assert gate.due(100.05) is None
    assert gate.due(100.2) == "Почему кэш инвалидируют по TTL, а не по событию?"


def test_imperative_request_is_fast_too():
    gate = QuestionGate()
    gate.feed("Расскажи про твой опыт с очередями", timestamp=0.0)
    assert classify("Расскажи про твой опыт с очередями") == "fast"
    assert gate.due(0.3) == "Расскажи про твой опыт с очередями"


def test_interrogative_mid_sentence_waits_longer_than_a_question_mark():
    assert classify("Как ты думаешь, мы успеем до релиза") == "medium"
    assert classify("сегодня вторник") == "slow"
    gate = QuestionGate()
    gate.feed("Как ты думаешь", timestamp=0.0)
    assert gate.due(0.3) is None
    assert gate.due(0.6) == "Как ты думаешь"


def test_pause_in_the_middle_is_merged_into_one_question():
    gate = QuestionGate()
    gate.feed("Расскажи про кэш", timestamp=0.0)
    gate.feed("и как ты его инвалидировал", timestamp=0.4)
    fired = gate.due(1.4)
    assert fired == "Расскажи про кэш и как ты его инвалидировал"
    assert gate.due(2.0) is None, "the same turn must not fire twice"


def test_speaker_talking_again_pushes_the_deadline_back():
    gate = QuestionGate()
    gate.feed("Объясни как устроен", timestamp=0.0)
    gate.note_speech(1.0)
    assert gate.due(1.2) is None
    assert gate.due(2.0) == "Объясни как устроен"


def test_acknowledgements_and_small_talk_never_reach_the_model():
    gate = QuestionGate()
    for noise in ("Ага", "угу", "ясно", "ok", "thanks"):
        gate.feed(noise, timestamp=0.0)
        assert gate.pending == "", f"{noise} must be dropped"
        assert gate.due(10.0) is None


def test_can_you_hear_me_is_not_an_interview_question():
    assert is_small_talk("Меня слышно?")
    assert is_small_talk("Can you hear me?")
    gate = QuestionGate()
    gate.feed("Вас слышно?", timestamp=0.0)
    assert gate.due(5.0) is None


def test_rephrasing_replaces_the_abandoned_sentence():
    gate = QuestionGate()
    gate.feed("Как вы кэшируете ответы?", timestamp=0.0)
    gate.feed("то есть я про ответы на HTTP-запросы", timestamp=0.2)
    fired = gate.due(1.2)
    assert fired == "я про ответы на HTTP-запросы"
    assert "Как вы кэшируете" not in fired


def test_a_finished_question_is_answered_before_a_late_correction():
    gate = QuestionGate()
    gate.feed("Как вы кэшируете ответы?", timestamp=0.0)
    assert gate.due(0.2) == "Как вы кэшируете ответы?"
    gate.feed("то есть я про ответы на HTTP-запросы", timestamp=0.3)
    assert gate.due(1.3) == "я про ответы на HTTP-запросы"


def test_identical_transcription_from_two_backends_fires_once():
    gate = QuestionGate()
    gate.feed("Что такое консистентность?", timestamp=0.0)
    assert gate.due(0.5) == "Что такое консистентность?"
    gate.feed("Что такое консистентность?", timestamp=1.0)
    assert gate.due(3.0) is None


def test_flush_hands_over_a_held_turn_at_the_end():
    gate = QuestionGate()
    gate.feed("Объясни про реплики базы", timestamp=0.0)
    assert gate.flush() == "Объясни про реплики базы"
    assert gate.flush() is None


def test_looks_like_question_accepts_both_languages():
    assert looks_like_question("walk me through your design")
    assert looks_like_question("а почему именно так?")
    assert not looks_like_question("в прошлом квартале мы мигрировали базу")
