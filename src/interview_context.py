"""
interview_context.py — what Ghost knows about this candidate and this role.

A generic model answers a spoken question with a generic essay. An interview
answer has to sound like the person wearing the headphones, so the resume, the
job description and the candidate's own notes travel with every request: the
static part as the system prompt (identical all session long, so upstream prompt
caching can hit), the changing part — the dialogue so far and passages retrieved
from the knowledge base — in the user turn.
"""

import math
import re
from pathlib import Path
from typing import Iterable, Optional

DEFAULT_LANGUAGE = "ru"
MAX_RESUME_CHARS = 12000
MAX_JD_CHARS = 4000
MAX_NOTES_CHARS = 3000
MAX_CHUNK_CHARS = 900
MAX_RETRIEVED_CHARS = 1200
DEFAULT_KB_CHUNKS = 3
TEXT_SUFFIXES = {".md", ".txt", ".markdown", ".rst", ".csv", ".json", ".yaml", ".yml"}

SYSTEM_TEMPLATE = """Ты — невидимый ассистент кандидата во время живого собеседования. \
Ты не собеседуешь сам: ты даёшь подсказку, которую кандидат успевает прочитать \
одним взглядом и сказать своими словами, пока интервьюер ждёт ответа.

Как отвечать:
- 3-5 коротких пунктов, каждый с новой строки; без вступления и без заключения
- сначала суть, потом детали; точные термины, настоящие числа и названия
- вопрос про опыт строй так: ситуация → что сделал кандидат → результат в цифрах
- вопрос по коду: короткий рабочий фрагмент и сложность, без рассуждений о выборе языка
- бери факты только из материалов кандидата; если такого опыта нет, скажи прямо \
и предложи ближайший реальный опыт
- не выдумывай компании, сроки, команды и метрики
- язык ответа: {language}
{custom}
{resume}
{job}
{notes}"""

USER_TEMPLATE = """{dialogue}{retrieved}Вопрос интервьюера: {question}{screenshot}
Дай подсказку по правилам выше."""

_DIALOGUE_TEMPLATE = """Что уже звучало в этом интервью (вопрос → что ты подсказал):
{turns}

"""
_RETRIEVED_TEMPLATE = """Фрагменты из материалов кандидата по теме вопроса:
{passages}

"""
_CUSTOM_TEMPLATE = """\nОсобые пожелания кандидата к форме ответа:\n{instructions}\n"""
_SECTION_TEMPLATE = """\n## {title}\n{body}\n"""
_SCREENSHOT_TEMPLATE = "\nПлюс снимок экрана с задачей, который видит кандидат: {path}\nРазбери то, что на нём.\n"


def fill(template: str, values: dict) -> str:
    """Substitute {name} placeholders without str.format(): transcripts contain braces."""
    out = template
    for key, value in values.items():
        out = out.replace("{" + key + "}", "" if value is None else str(value))
    return re.sub(r"\n{3,}", "\n\n", out).strip()


_TOKEN_RE = re.compile(r"[а-яёa-z0-9_]+", re.IGNORECASE)

# The interviewer says "инвалидировал", the resume says "инвалидация". Exact tokens
# would miss that, so both are reduced to a stem before they are compared.
_ENDINGS = (
    "иями", "ями", "ами", "ами", "ого", "его", "ыми", "ими", "ов", "ев", "ам", "ям",
    "ами", "ять", "уть", "ять", "ется", "ется", "аться", "ться", "ала", "яла", "ало",
    "яло", "али", "яли", "ели", "ил", "ала", "ует", "ует", "ют", "ут", "ат", "ят",
    "ет", "ут", "ла", "ло", "ли", "ло", "ая", "яя", "ое", "ее", "ые", "ие", "ий",
    "ый", "ой", "ую", "юю", "ах", "ях", "ох", "ия", "ия", "ей", "ей", "ов", "ев",
    "ах", "ях", "ам", "ям", "ом", "ем", "ём", "ой", "ей", "а", "я", "ы", "и", "у",
    "ю", "о", "е", "ь",
    "ing", "edly", "ers", "er", "es", "ed", "tion", "sion", "ment", "ness", "able",
    "ible", "ally", "ly", "al", "ic", "es", "s",
)
_VERB_AND_CASE_ENDINGS = (
    "ал", "ел", "ол", "ул", "ыл", "ала", "яла", "ало", "яло", "али", "яли",
    "ать", "оть", "уть", "еть", "ти", "ся", "сь", "ву", "лу", "ну",
    "ов", "ев", "ам", "ям", "ом", "ем", "ах", "ях", "ми", "ви", "ых", "их",
)
_ENDINGS = tuple(sorted(set(_ENDINGS) | set(_VERB_AND_CASE_ENDINGS), key=len, reverse=True))
_MIN_STEM = 3


def _stem(token: str) -> str:
    if len(token) <= _MIN_STEM:
        return token
    for ending in _ENDINGS:
        if token.endswith(ending) and len(token) - len(ending) >= _MIN_STEM:
            return token[: -len(ending)]
    return token


def _tokenize(text: str) -> list:
    return [_stem(token) for token in _TOKEN_RE.findall((text or "").lower())]


class BM25Index:
    """Small dependency-free BM25 over text chunks."""

    def __init__(self, documents: Iterable[str], k1: float = 1.5, b: float = 0.75):
        self.k1 = k1
        self.b = b
        self.documents = [doc for doc in documents if doc and doc.strip()]
        self.lengths = []
        self.term_counts = []
        self.document_frequency: dict = {}
        for document in self.documents:
            counts: dict = {}
            for token in _tokenize(document):
                counts[token] = counts.get(token, 0) + 1
            self.term_counts.append(counts)
            self.lengths.append(sum(counts.values()))
            for token in counts:
                self.document_frequency[token] = self.document_frequency.get(token, 0) + 1
        self.avg_length = (sum(self.lengths) / len(self.lengths)) if self.lengths else 0.0

    def __bool__(self) -> bool:
        return bool(self.documents)

    def search(self, query: str, k: int = 3) -> list:
        if not self.documents or k <= 0:
            return []
        total = len(self.documents)
        scores: dict = {}
        for token in set(_tokenize(query)):
            matched = {token} if token in self.document_frequency else set()
            if not matched and len(token) >= 6:
                # Same root, different ending: "инвалидир" vs "инвалидац".
                prefix = token[:6]
                matched = {known for known in self.document_frequency
                           if known.startswith(prefix)}
            if not matched:
                continue
            weight = 1.0 if token in matched else 0.5
            df = sum(self.document_frequency[name] for name in matched)
            idf = math.log(1 + (total - df + 0.5) / (df + 0.5))
            for name in matched:
                self._accumulate(scores, name, idf * weight)
        ranked = sorted(scores.items(), key=lambda item: item[1], reverse=True)[:k]
        return [(self.documents[number], score) for number, score in ranked]

    def _accumulate(self, scores: dict, token: str, weight: float) -> None:
        for number, counts in enumerate(self.term_counts):
                frequency = counts.get(token)
                if not frequency:
                    continue
                if not counts.get(token):
                    continue
                length = self.lengths[number] or 1
                norm = self.k1 * (1 - self.b + self.b * length / (self.avg_length or 1))
                frequency = counts[token]
                scores[number] = scores.get(number, 0.0) + weight * frequency * (self.k1 + 1) / (frequency + norm)


def chunk_text(text: str, max_chars: int = MAX_CHUNK_CHARS) -> list:
    """Split on blank lines and glue short neighbours into readable passages."""
    blocks = [re.sub(r"\s+", " ", block).strip() for block in re.split(r"\n\s*\n", text or "")]
    blocks = [block for block in blocks if block]
    chunks: list = []
    current = ""
    for block in blocks:
        if len(block) > max_chars:
            for start in range(0, len(block), max_chars):
                piece = block[start:start + max_chars].strip()
                if piece:
                    chunks.append(piece)
            continue
        if current and len(current) + len(block) + 1 > max_chars:
            chunks.append(current)
            current = block
        else:
            current = f"{current} {block}".strip()
    if current:
        chunks.append(current)
    return chunks


class InterviewContext:
    """Materials, knowledge base and the two prompt templates of one interview."""

    def __init__(self, *, resume: str = "", job_description: str = "", notes: str = "",
                 knowledge_documents: Optional[Iterable[str]] = None,
                 custom_instructions: str = "", language: str = DEFAULT_LANGUAGE,
                 system_template: Optional[str] = None, user_template: Optional[str] = None,
                 kb_chunks: int = DEFAULT_KB_CHUNKS,
                 max_resume_chars: int = MAX_RESUME_CHARS,
                 max_job_chars: int = MAX_JD_CHARS, max_notes_chars: int = MAX_NOTES_CHARS):
        self.language = language or DEFAULT_LANGUAGE
        self.custom_instructions = (custom_instructions or "").strip()
        self.resume = (resume or "").strip()[:max_resume_chars]
        self.job_description = (job_description or "").strip()[:max_job_chars]
        self.notes = (notes or "").strip()[:max_notes_chars]
        self.kb_chunks = max(0, int(kb_chunks))
        self.system_template = system_template or SYSTEM_TEMPLATE
        self.user_template = user_template or USER_TEMPLATE
        documents = [doc for doc in (knowledge_documents or []) if doc and doc.strip()]
        chunks = []
        for document in documents:
            chunks.extend(chunk_text(document))
        self.index = BM25Index(chunks) if chunks else None

    # ---- construction ----

    @classmethod
    def from_config(cls, config: dict, base_dir: Path) -> "InterviewContext":
        """Read the `context` block: file paths are relative to the project root."""
        cfg = config.get("context") or {}
        base = Path(base_dir)

        def read(value) -> str:
            if not value:
                return ""
            path = Path(value).expanduser()
            if not path.is_absolute():
                path = base / path
            try:
                return path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return ""

        documents = []
        for entry in cls._knowledge_sources(cfg, base):
            documents.extend(cls._read_source(entry))
        return cls(
            resume=read(cfg.get("resume")),
            job_description=read(cfg.get("job_description")),
            notes=read(cfg.get("notes")),
            knowledge_documents=documents,
            custom_instructions=cfg.get("custom_instructions", ""),
            language=cfg.get("language", DEFAULT_LANGUAGE),
            system_template=(config.get("prompt") or {}).get("system"),
            user_template=(config.get("prompt") or {}).get("user"),
            kb_chunks=int(cfg.get("knowledge_chunks", DEFAULT_KB_CHUNKS)),
            max_resume_chars=int(cfg.get("max_resume_chars", MAX_RESUME_CHARS)),
        )

    @staticmethod
    def _knowledge_sources(cfg: dict, base: Path) -> list:
        directory = cfg.get("knowledge_dir")
        sources = list(cfg.get("knowledge_files") or [])
        if directory:
            path = Path(directory).expanduser()
            if not path.is_absolute():
                path = base / path
            if path.is_dir():
                sources.extend(sorted(str(item) for item in path.rglob("*")
                                      if item.suffix.lower() in TEXT_SUFFIXES))
        return sources

    @staticmethod
    def _read_source(entry) -> list:
        path = Path(str(entry)).expanduser()
        try:
            return [path.read_text(encoding="utf-8", errors="replace")]
        except OSError:
            return []

    # ---- prompts ----

    def retrieve(self, query: str, k: Optional[int] = None) -> list:
        if not self.index:
            return []
        limit = self.kb_chunks if k is None else max(0, int(k))
        passages = []
        used = 0
        for document, _score in self.index.search(query, limit):
            piece = document[:MAX_RETRIEVED_CHARS]
            if used + len(piece) > MAX_RETRIEVED_CHARS * max(1, limit):
                break
            passages.append(piece)
            used += len(piece)
        return passages

    def system_prompt(self) -> str:
        custom = fill(_CUSTOM_TEMPLATE, {"instructions": self.custom_instructions}) \
            if self.custom_instructions else ""
        return fill(self.system_template, {
            "language": self.language,
            "custom": custom,
            "resume": fill(_SECTION_TEMPLATE, {"title": "Резюме кандидата", "body": self.resume})
            if self.resume else "",
            "job": fill(_SECTION_TEMPLATE, {"title": "Вакансия", "body": self.job_description})
            if self.job_description else "",
            "notes": fill(_SECTION_TEMPLATE, {"title": "Заметки кандидата", "body": self.notes})
            if self.notes else "",
        })

    def user_message(self, question: str, transcript: str = "",
                     screenshot_path: Optional[str] = None) -> str:
        dialogue = fill(_DIALOGUE_TEMPLATE, {"turns": transcript}) if transcript.strip() else ""
        passages = self.retrieve(question)
        retrieved = fill(_RETRIEVED_TEMPLATE, {
            "passages": "\n\n".join(f"— {passage}" for passage in passages)}) if passages else ""
        screenshot = fill(_SCREENSHOT_TEMPLATE, {"path": screenshot_path}) if screenshot_path else ""
        return fill(self.user_template, {
            "dialogue": dialogue,
            "retrieved": retrieved,
            "question": (question or "").strip(),
            "screenshot": screenshot,
            "language": self.language,
        })

    # ---- diagnostics ----

    def status(self) -> dict:
        return {
            "resume_chars": len(self.resume),
            "job_chars": len(self.job_description),
            "notes_chars": len(self.notes),
            "kb_chunks": len(self.index.documents) if self.index else 0,
            "language": self.language,
        }
