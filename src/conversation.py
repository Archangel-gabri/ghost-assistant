"""
conversation.py — the running dialogue behind a live interview.

An interview is not a list of unrelated questions: "а почему именно так?" means
nothing without the turn before it. Turns are kept as pairs (what the interviewer
said, what Ghost suggested) and trimmed from the oldest pair so a long interview
stays inside the context budget.
"""

from typing import Optional

DEFAULT_MAX_TURNS = 14
DEFAULT_MAX_CHARS = 12_000


class Conversation:
    """Ordered question/answer pairs with a bounded window."""

    def __init__(self, max_turns: int = DEFAULT_MAX_TURNS, max_chars: int = DEFAULT_MAX_CHARS):
        self.max_turns = max(1, int(max_turns))
        self.max_chars = max(200, int(max_chars))
        self._turns: list[list[Optional[str]]] = []

    # ---- writing ----

    def add_question(self, text: str) -> None:
        """Open a turn. A question that never got an answer is replaced, not stacked."""
        text = (text or "").strip()
        if not text:
            return
        if self._turns and not self._turns[-1][1]:
            self._turns[-1][0] = text
        else:
            self._turns.append([text, None])
        self._trim()

    def add_answer(self, text: str) -> None:
        """Close the open turn with the answer that was actually shown."""
        text = (text or "").strip()
        if not text or not self._turns:
            return
        self._turns[-1][1] = text
        self._trim()

    def add_exchange(self, question: str, answer: str) -> None:
        self.add_question(question)
        self.add_answer(answer)

    def clear(self) -> None:
        self._turns.clear()

    # ---- reading ----

    @property
    def turns(self) -> int:
        return len(self._turns)

    def window(self) -> list[tuple[str, str]]:
        """Closed pairs inside the budget, oldest first."""
        kept: list[tuple[str, str]] = []
        used = 0
        for question, answer in reversed(self._turns):
            if not answer:
                continue
            cost = len(question) + len(answer)
            if kept and (used + cost > self.max_chars or len(kept) >= self.max_turns):
                break
            kept.append((question, answer))
            used += cost
        kept.reverse()
        return kept

    def messages(self) -> list[dict]:
        """Chat messages for a stateless HTTP backend: user = interviewer, assistant = Ghost."""
        out: list[dict] = []
        for question, answer in self.window():
            out.append({"role": "user", "content": question})
            out.append({"role": "assistant", "content": answer})
        return out

    def transcript(self, question_label: str = "Вопрос", answer_label: str = "Подсказка") -> str:
        """Plain text of the same window, for CLI backends that cannot take messages."""
        lines = []
        for question, answer in self.window():
            lines.append(f"{question_label}: {question}")
            lines.append(f"{answer_label}: {answer}")
        return "\n".join(lines)

    def _trim(self) -> None:
        while len(self._turns) > self.max_turns * 2:
            self._turns.pop(0)
