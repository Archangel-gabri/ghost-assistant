"""
question_gate.py — decides when a spoken turn is worth an answer.

Silence is not a question. Interviewers pause mid-thought, say "угу", ask
"меня слышно?" and re-ask the same thing twice. Answering every transcript
burns the one resource an interview has — a couple of seconds of silence.

The gate keeps unfinished text, merges continuations, drops acknowledgements
and small talk, fires quickly on a closed question and waits longer when the
speaker may still be thinking. It owns no thread: the audio loop feeds it and
asks it for anything that has come due.
"""

import re
import time
from typing import Callable, Optional

FAST_MS = 150          # a finished question — answer almost at once
MEDIUM_MS = 500        # an interrogative word, but the sentence may still grow
SLOW_MS = 900          # the thought may continue — hold and merge
MIN_CHARS = 12         # shorter fragments are noise unless they look like a question
MAX_PENDING_CHARS = 4000

_ACKNOWLEDGEMENTS = {
    "да", "нет", "ага", "угу", "ну", "ок", "окей", "хорошо", "ясно", "понятно",
    "спасибо", "thanks", "thank you", "ok", "okay", "yeah", "yes", "no", "right",
    "got it", "cool", "well", "мм", "м", "э", "эм", "так", "вот", "значит",
}

_SMALL_TALK = (
    "слышно меня", "слышно вас", "меня слышно", "вас слышно", "слышно?", "слышно",
    "видно меня", "меня видно", "видно?", "можно экран", "шумит", "помехи",
    "can you hear me", "can you see me", "am i muted", "you're muted", "screen share",
    "looks good", "let me know", "grab a coffee", "одну секунду", "секундочку",
    "сейчас подключусь", "перезвоню", "давайте позже",
)

_IMPERATIVE_CUES = (
    "расскажи", "расскажите", "опиши", "опишите", "напиши", "назови", "покажи",
    "сравни", "оцени", "разбери", "придумай", "спроектируй", "представь", "реши",
    "решим", "сформулируй", "перечисли",
    "tell me", "walk me through", "explain", "describe", "design", "compare",
    "write", "give me", "imagine", "solve", "list",
)

_INTERROGATIVES = (
    "почему", "зачем", "как", "какой", "какие", "какое", "какая", "каким", "каких",
    "сколько", "когда", "где", "кто", "что", "чем", "куда", "откуда", "каково",
    "много ли", "как думаешь", "что бы ты", "что вы бы", "согласен", "согласна",
    "справедливо", "верно ли", "правильно ли",
    "how", "what", "why", "when", "where", "which", "who", "whom", "whether",
    "can you", "could you", "would you", "do you", "are you", "have you", "is it",
    "tell me",
)

_REPHRASE_RE = re.compile(
    r"^(?:то\s+есть|вернее|точнее|имею\s+в\s+виду|а\s+именно|другими\s+словами|"
    r"i\s+mean|actually|what\s+i\s+mean|in\s+other\s+words)[,\s:]", re.I)


def _cue_pattern(cues) -> re.Pattern:
    return re.compile(
        r"(?:^|\s)(?:" + "|".join(re.escape(c.strip()) for c in cues) + r")(?:\s|$|[?:,.!?])",
        re.I)


_IMPERATIVE_RE = _cue_pattern(_IMPERATIVE_CUES)
_INTERROGATIVE_RE = _cue_pattern(_INTERROGATIVES)


def _normalise(text: str) -> str:
    return re.sub(r"\s+", " ", (text or "").strip())


def is_small_talk(text: str) -> bool:
    lowered = _normalise(text).lower().strip(" .,!?)")
    if not lowered:
        return True
    if lowered in _ACKNOWLEDGEMENTS:
        return True
    if len(lowered.split()) <= 2 and not looks_like_question(text):
        return True
    return any(mark in lowered for mark in _SMALL_TALK)


def looks_like_question(text: str) -> bool:
    stripped = _normalise(text)
    if stripped.rstrip().endswith("?"):
        return True
    return bool(_IMPERATIVE_RE.search(stripped) or _INTERROGATIVE_RE.search(stripped))


def classify(text: str) -> str:
    """How complete this turn looks: "fast", "medium" or "slow"."""
    stripped = _normalise(text)
    if stripped.rstrip().endswith("?"):
        return "fast"
    if _IMPERATIVE_RE.search(stripped):
        return "fast"
    if _INTERROGATIVE_RE.search(stripped):
        return "medium"
    return "slow"


class QuestionGate:
    """Turn transcript fragments into at most one answerable question."""

    def __init__(self, fast_ms: int = FAST_MS, medium_ms: int = MEDIUM_MS,
                 slow_ms: int = SLOW_MS, min_chars: int = MIN_CHARS,
                 on_held: Optional[Callable[[str], None]] = None):
        self.fast_ms = max(0, int(fast_ms))
        self.medium_ms = max(self.fast_ms, int(medium_ms))
        self.slow_ms = max(self.medium_ms, int(slow_ms))
        self.min_chars = max(1, int(min_chars))
        self._on_held = on_held
        self._pending = ""
        self._due_at: Optional[float] = None
        self._last_fired = ""

    # ---- input ----

    def feed(self, text: str, timestamp: Optional[float] = None) -> None:
        """A transcript arrived. Arm, merge or drop; nothing is returned here."""
        fragment = _normalise(text)
        if not fragment:
            return
        now = self._now(timestamp)

        if not self._pending and is_small_talk(fragment):
            self._pending = ""
            self._due_at = None
            return

        if _REPHRASE_RE.match(fragment):
            # The speaker restarted the sentence: keep only what they mean now.
            self._pending = _REPHRASE_RE.sub("", fragment, count=1).strip(" ,.")
        elif self._pending:
            if fragment.lower() != self._pending.lower():
                merged = f"{self._pending} {fragment}"
                self._pending = merged[-MAX_PENDING_CHARS:]
        else:
            self._pending = fragment

        kind = classify(self._pending)
        delay = {"fast": self.fast_ms, "medium": self.medium_ms, "slow": self.slow_ms}[kind]
        if len(self._pending) < self.min_chars and kind == "slow":
            delay = self.slow_ms
        self._due_at = now + delay / 1000.0
        if self._on_held:
            self._on_held(self._pending)

    def note_speech(self, timestamp: Optional[float] = None) -> None:
        """The speaker is talking again: the thought is not finished."""
        if self._pending:
            self._due_at = self._now(timestamp) + self.slow_ms / 1000.0

    # ---- output ----

    def due(self, timestamp: Optional[float] = None) -> Optional[str]:
        """The question that has come due, or None."""
        if not self._pending or self._due_at is None:
            return None
        if self._now(timestamp) < self._due_at:
            return None
        return self.take()

    def take(self) -> Optional[str]:
        text, self._pending, self._due_at = self._pending, "", None
        text = _normalise(text)
        if not text:
            return None
        if text.lower() == self._last_fired.lower():
            return None           # the same turn arrived twice from two backends
        self._last_fired = text
        return text

    def flush(self) -> Optional[str]:
        """End of session: hand over whatever is still held."""
        return self.take() if self._pending else None

    @property
    def pending(self) -> str:
        return self._pending

    def reset(self) -> None:
        self._pending = ""
        self._due_at = None

    # ---- clock: whichever clock the caller uses, it uses it consistently ----

    def _now(self, timestamp: Optional[float]) -> float:
        return time.monotonic() if timestamp is None else float(timestamp)
