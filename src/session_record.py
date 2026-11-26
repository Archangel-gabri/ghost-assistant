"""
session_record.py — the interview kept as a document, and the debrief after it.

Nothing is useful after the call if it evaporated with the window: what was asked,
what was suggested, how long each answer took. Records are written as plain Markdown
plus a machine-readable JSONL next to it, in a private directory, never in Git.
"""

import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Optional

MAX_RECORD_CHARS = 24_000

DEBRIEF_TEMPLATE = """Ниже — запись собеседования: вопросы интервьюера и подсказки, \
которые ассистент успел показать кандидату.

Разбери её для кандидата на {language}:
- 3 сильных места: что уже звучит убедительно и на что опираться дальше
- где ответ был слабым или неточным и как его переформулировать
- 5 вопросов, которые вероятнее всего зададут в следующий раз, с короткими тезисами
- что подтянуть в первую очередь (конкретно, не «в целом теорию»)

Опирайся только на запись; там, чего в ней нет, не выдумывай.

Запись:
{record}"""


def _private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class InterviewRecord:
    """Append-only Markdown/JSONL record of one live interview."""

    def __init__(self, directory, *, label: str = "", started: Optional[float] = None):
        self.directory = Path(directory)
        self.started = started if started is not None else time.time()
        self.label = (label or "").strip()
        stamp = datetime.fromtimestamp(self.started).strftime("%Y-%m-%d_%H%M")
        slug = "".join(ch for ch in self.label.lower().replace(" ", "-") if ch.isalnum() or ch == "-")[:40]
        name = f"{stamp}_{slug}" if slug else stamp
        self.directory.mkdir(mode=0o700, parents=True, exist_ok=True)
        try:
            os.chmod(self.directory, 0o700)
        except OSError:
            pass
        self.path = self.directory / f"{name}.md"
        self.jsonl_path = self.directory / f"{name}.jsonl"
        self._events: list = []
        self._closed = False

    # ---- writing ----

    def transcript(self, text: str, when: Optional[float] = None) -> None:
        self._append("transcript", text, when)

    def answer(self, question: str, text: str, ms: Optional[float] = None,
               when: Optional[float] = None) -> None:
        self._append("answer", text, when, {"question": question, "ms": ms})

    def note(self, text: str, when: Optional[float] = None) -> None:
        self._append("note", text, when)

    def error(self, text: str, when: Optional[float] = None) -> None:
        self._append("error", text, when)

    def _append(self, kind: str, text: str, when: Optional[float] = None,
                extra: Optional[dict] = None) -> None:
        if self._closed or not (text or "").strip():
            return
        moment = when if when is not None else time.time()
        event = {"at": moment, "kind": kind, "text": text.strip()}
        event.update(extra or {})
        self._events.append(event)
        try:
            with open(self.jsonl_path, "a", encoding="utf-8") as handle:
                handle.write(json.dumps(event, ensure_ascii=False) + "\n")
            _private(self.jsonl_path)
        except OSError:
            pass

    # ---- reading ----

    def markdown(self) -> str:
        header = [f"# Собеседование · {datetime.fromtimestamp(self.started).strftime('%d.%m.%Y %H:%M')}"]
        if self.label:
            header.append(f"Компания/роль: {self.label}")
        header.append(f"Реплик: {len(self._events)}")
        lines = []
        for event in self._events:
            clock = datetime.fromtimestamp(event["at"]).strftime("%H:%M:%S")
            kind = event["kind"]
            if kind == "transcript":
                lines.append(f"\n**{clock} · Интервьюер.** {event['text']}")
            elif kind == "answer":
                took = event.get("ms")
                pace = f" · {took / 1000:.1f} с" if took else ""
                lines.append(f"{clock} · **Подсказка**{pace}: {event['text']}")
            elif kind == "error":
                lines.append(f"{clock} · Ошибка: {event['text']}")
            else:
                lines.append(f"{clock} · {event['text']}")
        return "\n".join(header + lines).strip() + "\n"

    @property
    def events(self) -> list:
        return list(self._events)

    def finalize(self) -> Optional[Path]:
        """Write the Markdown document and close the record."""
        if self._closed:
            return None
        self._closed = True
        try:
            self.path.write_text(self.markdown(), encoding="utf-8")
            _private(self.path)
            return self.path
        except OSError:
            return None

    @property
    def closed(self) -> bool:
        return self._closed

    def debrief_prompt(self, language: str = "ru") -> str:
        return self.debrief_prompt_static(self.markdown(), language)

    @staticmethod
    def debrief_prompt_static(markdown_text: str, language: str = "ru") -> str:
        return DEBRIEF_TEMPLATE.format(language=language,
                                       record=markdown_text[-MAX_RECORD_CHARS:])
