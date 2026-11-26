"""
llm_http.py — streaming answers straight from an HTTP model endpoint.

Spawning a coding CLI for every spoken question costs seconds of process start
and gives back the whole answer at once. An interview cannot wait that long, so
this transport talks to the OpenAI-compatible endpoints directly and forwards
deltas as they arrive: the first characters reach the overlay while the rest is
still being generated.

Only the key *name* is configured; the value is read from the environment and
never appears in a diagnostic.
"""

import json
import logging
import os
import socket
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Callable, Iterable, Optional

from llm_result import LLMResult

logger = logging.getLogger("llm_http")

MAX_REQUEST_BYTES = 8 * 1024 * 1024
MAX_RESPONSE_BYTES = 2 * 1024 * 1024
MAX_ERROR_BYTES = 8192
MAX_IMAGE_BYTES = 4 * 1024 * 1024
DEFAULT_TIMEOUT = 20.0
WIRE_APIS = ("chat", "responses", "anthropic")



class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """A redirect would carry the Authorization header to whatever host it names."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None                      # urllib turns the 3xx into an HTTPError


def _redact(url: str) -> str:
    """scheme://host:port/path — never the user:password or the query of a URL."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "<unparsable url>"
    host = parts.hostname or ""
    if parts.port:
        host = f"{host}:{parts.port}"
    return urllib.parse.urlunsplit((parts.scheme, host, parts.path, "", ""))

class HTTPConfigurationError(Exception):
    """The endpoint cannot be used as configured; nothing was sent."""


class _ProtocolError(Exception):
    pass


def _data_url(media_type: str, raw: bytes) -> str:
    from base64 import b64encode
    return f"data:{media_type};base64,{b64encode(raw).decode('ascii')}"


def _detect_media_type(raw: bytes) -> str:
    if raw[:8] == b"\x89PNG\r\n\x1a\n":
        return "image/png"
    if raw[:3] == b"\xff\xd8\xff":
        return "image/jpeg"
    if raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    raise HTTPConfigurationError("image_unsupported: only PNG, JPEG or WebP can be attached")


class HTTPBackend:
    """Streaming chat over OpenAI-compatible and Anthropic message endpoints."""

    def __init__(self, *, base_url: str, api_key: str, model: str, wire_api: str = "chat",
                 timeout: float = DEFAULT_TIMEOUT, first_token_timeout: Optional[float] = None,
                 attempts: int = 2,
                 max_tokens: Optional[int] = None, max_tokens_field: Optional[str] = None,
                 temperature: Optional[float] = None, image_mode: str = "attach",
                 opener=None, user_agent: str = "ghost-assistant",
                 fallback_proxy: Optional[str] = None, proxy_opener=None,
                 fallback_models: Optional[Iterable[str]] = None):
        if not base_url:
            raise HTTPConfigurationError("base_url_missing")
        if not api_key:
            raise HTTPConfigurationError("api_key_missing")
        if not model:
            raise HTTPConfigurationError("model_missing")
        if wire_api not in WIRE_APIS:
            raise HTTPConfigurationError(f"wire_api_unknown: {wire_api}")
        if image_mode not in {"attach", "none"}:
            raise HTTPConfigurationError(f"image_mode_unknown: {image_mode}")
        self.base_url = base_url.rstrip("/")
        self.model = model
        self.wire_api = wire_api
        self.timeout = max(1.0, float(timeout))
        self.first_token_timeout = first_token_timeout
        self.attempts = max(1, int(attempts))
        self.max_tokens = max_tokens
        self.max_tokens_field = max_tokens_field or "max_tokens"
        self.temperature = temperature
        self.image_mode = image_mode
        self.api_key = api_key
        self.user_agent = user_agent
        self._opener = opener or urllib.request.build_opener(_NoRedirect())
        self.fallback_proxy = (fallback_proxy or "").strip() or None
        self._proxy_opener = proxy_opener
        self.fallback_models = [str(name).strip() for name in (fallback_models or [])
                                if str(name).strip()]

    def _fallback_opener(self):
        """A second way out when the direct route is dead (Happ local proxy)."""
        if not self.fallback_proxy:
            return None
        if self._proxy_opener is None:
            self._proxy_opener = urllib.request.build_opener(_NoRedirect(), urllib.request.ProxyHandler(
                {"http": self.fallback_proxy, "https": self.fallback_proxy}))
        return self._proxy_opener

    # ---- request shape ----

    def _endpoint(self) -> str:
        if self.wire_api == "anthropic":
            base = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
            return f"{base}/v1/messages"
        return f"{self.base_url}/{'responses' if self.wire_api == 'responses' else 'chat/completions'}"

    def _headers(self) -> dict:
        headers = {
            "Content-Type": "application/json",
            "Accept": "text/event-stream",
            "User-Agent": self.user_agent,
        }
        if self.wire_api == "anthropic":
            headers["x-api-key"] = self.api_key
            headers["anthropic-version"] = "2023-06-01"
        else:
            headers["Authorization"] = f"Bearer {self.api_key}"
        return headers

    def build_body(self, *, system: str, history: Iterable[dict], user_text: str,
                   image: Optional[bytes] = None) -> dict:
        """Request body with the static part first, so upstream caching can reuse it."""
        if image and self.image_mode == "none":
            raise HTTPConfigurationError("screenshot_unsupported: this route has no image transport")
        media_type = _detect_media_type(image) if image else None
        attachment = _data_url(media_type, image) if image else None

        if self.wire_api == "anthropic":
            messages = []
            for turn in history:
                messages.append({"role": turn["role"], "content": turn["content"]})
            messages.append({"role": "user", "content": self._anthropic_content(user_text, attachment)})
            body = {"model": self.model, "messages": messages, "stream": True,
                    "max_tokens": int(self.max_tokens or 512)}
            if system:
                body["system"] = [{"type": "text", "text": system,
                                   "cache_control": {"type": "ephemeral"}}]
            if self.temperature is not None:
                body["temperature"] = self.temperature
            return body

        if self.wire_api == "responses":
            payload = []
            for turn in history:
                payload.append({"role": turn["role"], "content": turn["content"]})
            payload.append({"role": "user",
                            "content": self._openai_input_parts(user_text, attachment)})
            body = {"model": self.model, "input": payload, "stream": True}
            if system:
                body["instructions"] = system
            if self.max_tokens:
                body["max_output_tokens"] = int(self.max_tokens)
            if self.temperature is not None:
                body["temperature"] = self.temperature
            return body

        messages = ([{"role": "system", "content": system}] if system else []) + list(history)
        messages.append({"role": "user",
                         "content": self._openai_chat_content(user_text, attachment)})
        body = {"model": self.model, "messages": messages, "stream": True}
        if self.max_tokens:
            body[self.max_tokens_field] = int(self.max_tokens)
        if self.temperature is not None:
            body["temperature"] = self.temperature
        return body

    @staticmethod
    def _openai_chat_content(text: str, attachment: Optional[str]):
        if not attachment:
            return text
        return [{"type": "text", "text": text},
                {"type": "image_url", "image_url": {"url": attachment}}]

    @staticmethod
    def _openai_input_parts(text: str, attachment: Optional[str]):
        if not attachment:
            return text
        return [{"type": "input_text", "text": text},
                {"type": "input_image", "image_url": attachment}]

    @staticmethod
    def _anthropic_content(text: str, attachment: Optional[str]):
        if not attachment:
            return text
        header, _, data = attachment.partition(";base64,")
        media_type = header.partition(":")[2]
        return [{"type": "image", "source": {"type": "base64", "media_type": media_type,
                                             "data": data}},
                {"type": "text", "text": text}]

    # ---- transport ----

    def stream(self, *, system: str = "", history: Optional[Iterable[dict]] = None,
               user_text: str = "", image: Optional[bytes] = None,
               on_chunk: Optional[Callable[[str], None]] = None,
               cancel: Optional[object] = None) -> LLMResult:
        """Ask one question; on_chunk(text) runs for every delta that arrives."""
        if cancel is not None and getattr(cancel, "is_set", lambda: False)():
            return LLMResult("[cancelled]", "cancelled")
        try:
            body = self.build_body(system=system, history=list(history or []),
                                   user_text=user_text, image=image)
        except HTTPConfigurationError as error:
            return LLMResult(f"[http {error}]", "error")

        if len(json.dumps(body, ensure_ascii=False).encode("utf-8")) > MAX_REQUEST_BYTES:
            return LLMResult("[http request_too_large]", "error")
        deadline = time.monotonic() + self.timeout
        models = [self.model] + self.fallback_models
        failure = None

        for index, model in enumerate(models):
            body["model"] = model
            payload = json.dumps(body, ensure_ascii=False).encode("utf-8")
            result, failure, streamed = self._ask_model(model, payload, deadline, on_chunk, cancel)
            if result is not None:
                return result
            if failure is None:
                break
            if streamed:
                # Characters reached the screen and the route died. The draft was
                # replaced by the error, so a fresh model starts from nothing.
                logger.warning("model %s streamed %d characters and then dropped",
                               model, streamed)
            # A router that stalls is not a bad question. One more model on the
            # same deadline is what keeps the interview moving.
            if index + 1 < len(models) and time.monotonic() < deadline:
                logger.warning("model %s did not answer in time — trying %s",
                               model, models[index + 1])
                continue
            break

        return self._transport_failure(failure)

    def _read_timeout(self) -> float:
        budget = self.timeout
        if self.first_token_timeout:
            budget = min(budget, float(self.first_token_timeout))
        return max(1.0, budget)

    def _routes(self) -> list:
        routes = [(self._opener, "direct")]
        if self._fallback_opener() is not None:
            routes.append((self._proxy_opener, f"proxy {_redact(self.fallback_proxy)}"))
        return routes

    def _ask_model(self, model: str, payload: bytes, deadline: float, on_chunk, cancel):
        """One model over every available route: (answer or None, transport failure)."""
        first_deadline = (deadline if not self.first_token_timeout
                          else time.monotonic() + float(self.first_token_timeout))
        failure = None
        streamed_characters = 0
        routes = self._routes()
        for opener, label in routes:
            for attempt in range(self.attempts):
                outcome, value, got_first, streamed = self._attempt(
                    opener, model, payload, deadline, first_deadline, on_chunk, cancel)
                streamed_characters = max(streamed_characters, streamed)
                if outcome in ("result", "ok"):
                    if outcome == "ok" and label != "direct":
                        logger.info("answer arrived over %s", label)
                    return value, None, streamed_characters
                failure = value
                # Nothing was shown yet, so asking again is safe. After the first
                # characters a retry would repeat half an answer on the screen.
                if got_first or time.monotonic() > deadline:
                    return None, failure, streamed_characters
                if cancel is not None and cancel.is_set():
                    return LLMResult("[cancelled]", "cancelled"), None, streamed_characters
                if attempt + 1 < self.attempts:
                    logger.debug("attempt %s over %s failed (%s), asking again",
                                 attempt + 1, label, type(failure).__name__)
            if len(routes) > 1 and label == "direct":
                logger.warning("direct route to %s failed (%s) — trying %s",
                               _redact(self.base_url), type(failure).__name__, routes[-1][1])
        return None, failure or TimeoutError("no attempt ran"), streamed_characters

    @staticmethod
    def _transport_failure(failure) -> LLMResult:
        if failure is None:
            return LLMResult("[http failed: empty completion]", "error")
        if isinstance(failure, (TimeoutError, socket.timeout)):
            return LLMResult("[timeout]", "timeout")
        if isinstance(failure, urllib.error.URLError):
            reason = getattr(failure, "reason", None)
            if isinstance(reason, (socket.timeout, TimeoutError)):
                return LLMResult("[timeout]", "timeout")
            name = type(reason).__name__ if reason is not None else "unreachable"
            return LLMResult(f"[http unreachable: {name}]", "error")
        return LLMResult(f"[http transport_error: {type(failure).__name__}]", "error")

    def _attempt(self, opener, model: str, payload: bytes, deadline: float,
                 first_deadline: float, on_chunk: Optional[Callable[[str], None]], cancel):
        """One request.

        Returns (outcome, value, got_first, characters_streamed) where outcome is
        "result" (terminal answer/error), "ok" (answer) or "retry" (transport error).
        """
        request = urllib.request.Request(self._endpoint(), data=payload,
                                         headers=self._headers(), method="POST")
        deltas: list = []
        seen = 0
        authoritative: Optional[str] = None
        got_first = False
        try:
            # A silent stream must end at the first-token deadline, not at the
            # total budget: an abandoned route is worth abandoning early.
            with opener.open(request, timeout=self._read_timeout()) as response:
                content_type = (response.headers.get("Content-Type") or "").lower()
                if "text/event-stream" not in content_type:
                    raw = response.read(MAX_RESPONSE_BYTES + 1)
                    if len(raw) > MAX_RESPONSE_BYTES:
                        return "result", LLMResult("[http response_too_large]", "error"), False, 0
                    return "result", self._from_json(raw), False, 0
                while True:
                    # Bounded read: an endless line must not grow in memory.
                    line = response.readline(MAX_RESPONSE_BYTES + 1)
                    if not line:
                        break
                    if cancel is not None and cancel.is_set():
                        return "result", LLMResult("[cancelled]", "cancelled"), got_first, len(deltas)
                    now = time.monotonic()
                    if now > deadline:
                        return "result", LLMResult("[timeout]", "timeout"), got_first, len(deltas)
                    if not got_first and self.first_token_timeout and now > first_deadline:
                        return "result", LLMResult("[timeout: first token]", "timeout"), got_first, len(deltas)
                    if len(line) > MAX_RESPONSE_BYTES:
                        raise _ProtocolError()
                    seen += len(line)
                    if seen > MAX_RESPONSE_BYTES:
                        return ("result", LLMResult("[http response_too_large]", "error"),
                                got_first, len(deltas))
                    piece, final, closed, failed = _parse_event(line.decode("utf-8", "replace"))
                    if failed:
                        return "result", LLMResult(f"[http {failed}]", "error"), got_first, len(deltas)
                    if piece:
                        deltas.append(piece)
                        if not got_first:
                            got_first = True
                            if now >= first_deadline:
                                first_deadline = deadline
                        if on_chunk:
                            on_chunk(piece)
                    if final is not None:
                        authoritative = final
                    if closed:
                        break
        except urllib.error.HTTPError as error:
            return ("result", LLMResult(f"[http {error.code}: {_read_error(error)}]", "error"),
                    got_first, len(deltas))
        except _ProtocolError:
            return "result", LLMResult("[http protocol_error]", "error"), got_first, len(deltas)
        except (TimeoutError, socket.timeout, urllib.error.URLError, OSError) as error:
            return "retry", error, got_first, len(deltas)

        text = (authoritative if authoritative is not None else "".join(deltas)).strip()
        if not text:
            return "result", LLMResult("[http failed: empty completion]", "error"), got_first, len(deltas)
        return "ok", LLMResult(text), got_first, len(deltas)

    def ask(self, *, system: str = "", history: Optional[Iterable[dict]] = None,
            user_text: str = "", image: Optional[bytes] = None) -> LLMResult:
        return self.stream(system=system, history=history, user_text=user_text, image=image)

    def list_models(self) -> list:
        """Cheap metadata check: proves the endpoint and the key without generating."""
        base = self.base_url[:-3] if self.base_url.endswith("/v1") else self.base_url
        request = urllib.request.Request(
            f"{self.base_url}/models" if self.wire_api != "anthropic" else f"{base}/v1/models",
            headers=self._headers(), method="GET")
        try:
            with self._opener.open(request, timeout=min(10.0, self.timeout)) as response:
                data = json.loads(response.read(MAX_ERROR_BYTES * 32).decode("utf-8", "replace"))
        except urllib.error.HTTPError as error:
            if error.code in (401, 403):
                raise HTTPConfigurationError(f"auth_rejected: HTTP {error.code}") from None
            return []
        except (OSError, ValueError):
            return []
        entries = data.get("data") or data.get("models") or []
        return [entry.get("id") or entry.get("name") for entry in entries if isinstance(entry, dict)]

    def _from_json(self, raw: bytes) -> LLMResult:
        try:
            data = json.loads(raw.decode("utf-8", "replace"))
        except ValueError:
            return LLMResult("[http protocol_error: expected an event stream]", "error")
        if isinstance(data, dict) and data.get("error"):
            detail = data["error"]
            message = detail.get("message") if isinstance(detail, dict) else str(detail)
            return LLMResult(f"[http error: {str(message)[:MAX_ERROR_BYTES]}]", "error")
        try:
            text = data["choices"][0]["message"]["content"]
        except (KeyError, IndexError, TypeError):
            try:
                text = "".join(part.get("text", "") for part in data["output_text"]) \
                    if isinstance(data.get("output_text"), list) else data.get("output_text")
            except (KeyError, TypeError):
                text = None
        if not isinstance(text, str) or not text.strip():
            return LLMResult("[http failed: empty completion]", "error")
        return LLMResult(text.strip())


def _parse_event(line: str):
    """Return (delta, authoritative_text, stream_closed, error) for one SSE line."""
    line = line.strip()
    if not line or line.startswith(":") or line.startswith("event:"):
        return None, None, False, None
    if not line.startswith("data:"):
        return None, None, False, None
    payload = line[5:].strip()
    if payload == "[DONE]":
        return None, None, True, None
    try:
        event = json.loads(payload)
    except ValueError:
        raise _ProtocolError() from None
    if not isinstance(event, dict):
        raise _ProtocolError()

    kind = event.get("type", "")
    if kind == "error" or isinstance(event.get("error"), dict):
        detail = event.get("error") or {}
        message = detail.get("message") if isinstance(detail, dict) else str(detail)
        return None, None, True, f"model_error: {str(message)[:200]}"
    if kind == "response.output_text.delta":
        return event.get("delta") or "", None, False, None
    if kind == "response.output_text.done":
        return None, event.get("text"), False, None
    if kind in ("response.failed", "response.incomplete"):
        return None, None, True, kind
    if kind == "response.completed":
        return None, _responses_final_text(event.get("response")), True, None
    if kind == "content_block_delta":
        delta = event.get("delta") or {}
        if delta.get("type") == "text_delta":
            return delta.get("text") or "", None, False, None
        return None, None, False, None
    if kind == "message_stop":
        return None, None, True, None
    if kind == "ping":
        return None, None, False, None

    choices = event.get("choices")
    if isinstance(choices, list) and choices:
        delta = (choices[0].get("delta") or {}).get("content")
        if isinstance(delta, str) and delta:
            return delta, None, False, None
        message = (choices[0].get("message") or {}).get("content")
        if isinstance(message, str) and message:
            return None, message, False, None
    return None, None, False, None


def _responses_final_text(response) -> Optional[str]:
    if not isinstance(response, dict):
        return None
    text = response.get("output_text")
    if isinstance(text, str) and text.strip():
        return text
    parts = []
    for item in response.get("output") or []:
        for content in (item.get("content") or []):
            if isinstance(content, dict) and content.get("type") in ("output_text", "text"):
                parts.append(content.get("text") or "")
    joined = "".join(parts)
    return joined or None


def _read_error(error: urllib.error.HTTPError) -> str:
    try:
        raw = error.read(MAX_ERROR_BYTES + 1)
    except (OSError, ValueError):
        return error.reason or "no detail"
    text = raw.decode("utf-8", "replace").strip()
    try:
        data = json.loads(text)
        detail = data.get("error") if isinstance(data, dict) else None
        if isinstance(detail, dict):
            text = str(detail.get("message") or detail.get("code") or text)
        elif detail:
            text = str(detail)
    except ValueError:
        pass
    text = " ".join(text.split())
    if len(text) > MAX_ERROR_BYTES:
        text = text[:MAX_ERROR_BYTES] + "…"
    return text or "no detail"


def backend_from_spec(spec: dict, *, timeout: Optional[float] = None) -> HTTPBackend:
    """Build a backend from a config block; the credential stays in the environment."""
    if not isinstance(spec, dict):
        raise HTTPConfigurationError("http_spec_missing")
    base_url = spec.get("base_url") or os.environ.get(spec.get("base_url_env", ""), "")
    env_key = spec.get("env_key") or ""
    api_key = os.environ.get(env_key, "") if env_key else ""
    if not base_url:
        raise HTTPConfigurationError("base_url_missing: set http_spec.base_url or its env var")
    if not api_key:
        raise HTTPConfigurationError(f"api_key_missing: environment variable {env_key or '?'} is not set")
    return HTTPBackend(
        base_url=base_url,
        api_key=api_key,
        model=spec.get("model", ""),
        wire_api=spec.get("wire_api", "chat"),
        timeout=timeout if timeout is not None else spec.get("timeout", DEFAULT_TIMEOUT),
        first_token_timeout=spec.get("first_token_timeout"),
        attempts=spec.get("attempts", 2),
        fallback_proxy=spec.get("fallback_proxy"),
        fallback_models=spec.get("fallback_models"),
        max_tokens=spec.get("max_tokens"),
        max_tokens_field=spec.get("max_tokens_field"),
        temperature=spec.get("temperature"),
        image_mode=spec.get("image_mode", "attach"),
    )
