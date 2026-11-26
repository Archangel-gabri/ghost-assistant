"""HTTP transport against a real local SSE endpoint: deltas, errors, budgets."""

import json
import sys
import threading
import time
import urllib.error
from pathlib import Path

SRC = Path(__file__).resolve().parent.parent / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

import pytest  # noqa: E402
from llm_http import HTTPBackend, HTTPConfigurationError, backend_from_spec  # noqa: E402


class Server:
    """A thread-local OpenAI-ish endpoint whose behaviour is chosen by model name."""

    def __init__(self, handler, models_status=200):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *_args):
                pass

            def do_GET(self):
                if self.path.endswith("/models"):
                    payload = json.dumps({"data": [{"id": "gpt-6-luna"}]}).encode()
                    self.send_response(models_status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(payload)))
                    self.end_headers()
                    self.wfile.write(payload)
                    return
                self.send_error(404)

            def do_POST(self):
                length = int(self.headers.get("Content-Length", "0"))
                outer.body = json.loads(self.rfile.read(length).decode("utf-8"))
                outer.headers = self.headers  # case-insensitive, like the wire
                outer.path = self.path
                handler(self, outer.body)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.base_url = f"http://127.0.0.1:{self.server.server_address[1]}/v1"
        self.body = None
        self.headers = {}
        self.path = ""
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def stop(self):
        self.server.shutdown()
        self.server.server_close()


def _open_sse(handler, status=200):
    handler.send_response(status)
    handler.send_header("Content-Type", "text/event-stream")
    handler.end_headers()
    handler.wfile.flush()


def _sse(handler, lines, status=200):
    _open_sse(handler, status)
    for line in lines:
        handler.wfile.write(line.encode())
        handler.wfile.flush()


def _chat_deltas(words, final=None):
    lines = []
    for word in words:
        lines.append("data: " + json.dumps(
            {"choices": [{"delta": {"content": word}}]}) + "\n\n")
    if final is not None:
        lines.append("data: " + json.dumps(
            {"choices": [{"message": {"content": final}}]}) + "\n\n")
    lines.append("data: [DONE]\n\n")
    return lines


@pytest.fixture
def make_server():
    created = []

    def build(handler, models_status=200):
        server = Server(handler, models_status=models_status)
        created.append(server)
        return server

    yield build
    for server in created:
        server.stop()


def _backend(base_url, model="gpt-6-luna", **kwargs):
    return HTTPBackend(base_url=base_url, api_key="test-key", model=model, **kwargs)


def test_stream_deltas_arrive_in_order_and_the_final_text_is_the_answer(make_server):
    server = make_server(lambda h, body: _sse(h, _chat_deltas(["Кэш ", "по репликам", "."])))
    chunks = []
    result = _backend(server.base_url).stream(
        system="Ты ассистент", user_text="Как инвалидировать кэш?",
        on_chunk=chunks.append)
    assert chunks == ["Кэш ", "по репликам", "."]
    assert str(result) == "Кэш по репликам."
    assert result.status == "success"


def test_static_system_message_and_history_precede_the_new_question(make_server):
    server = make_server(lambda h, body: _sse(h, _chat_deltas(["ок"])))
    _backend(server.base_url).stream(
        system="РЕЗЮМЕ КАНДИДАТА", history=[{"role": "user", "content": "прежний вопрос"},
                                            {"role": "assistant", "content": "прежний ответ"}],
        user_text="новый вопрос")
    messages = server.body["messages"]
    assert messages[0] == {"role": "system", "content": "РЕЗЮМЕ КАНДИДАТА"}
    assert [m["role"] for m in messages[1:]] == ["user", "assistant", "user"]
    assert messages[-1]["content"] == "новый вопрос"
    assert server.body["stream"] is True
    assert server.headers["Authorization"] == "Bearer test-key"
    assert server.path.endswith("/chat/completions")


def test_responses_wire_api_uses_input_parts_and_authoritative_text(make_server):
    server = make_server(lambda h, body: _sse(h, [
        "event: response.output_text.delta\ndata: " + json.dumps(
            {"type": "response.output_text.delta", "delta": "Сначала "}) + "\n\n",
        "data: " + json.dumps({"type": "response.output_text.done",
                               "text": "Сначала суть"}) + "\n\n",
        "data: " + json.dumps({"type": "response.completed",
                               "response": {"output_text": "Сначала суть, потом детали"}}) + "\n\n",
    ]))
    chunks = []
    result = _backend(server.base_url, wire_api="responses").stream(
        system="инструкции", user_text="вопрос", on_chunk=chunks.append)
    assert chunks == ["Сначала "]
    assert str(result) == "Сначала суть, потом детали"
    assert server.body["instructions"] == "инструкции"
    assert server.path.endswith("/responses")


def test_anthropic_wire_api_sends_cache_control_and_reads_text_deltas(make_server):
    server = make_server(lambda h, body: _sse(h, [
        "data: " + json.dumps({"type": "content_block_delta",
                               "delta": {"type": "text_delta", "text": "Привет"}}) + "\n\n",
        "data: " + json.dumps({"type": "message_stop"}) + "\n\n",
    ]))
    result = _backend(server.base_url, wire_api="anthropic", max_tokens=128).stream(
        system="система", user_text="вопрос")
    assert str(result) == "Привет"
    assert server.headers["x-api-key"] == "test-key"
    assert server.body["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert server.body["max_tokens"] == 128


def test_png_is_attached_as_a_data_url_for_the_vision_route(make_server):
    server = make_server(lambda h, body: _sse(h, _chat_deltas(["разобрал"])))
    png = b"\x89PNG\r\n\x1a\n" + b"0" * 32
    _backend(server.base_url).stream(system="", user_text="задача", image=png)
    parts = server.body["messages"][-1]["content"]
    assert parts[0]["type"] == "text"
    assert parts[1]["image_url"]["url"].startswith("data:image/png;base64,")


def test_route_without_image_transport_refuses_the_screenshot(make_server):
    server = make_server(lambda h, body: _sse(h, _chat_deltas(["не нужно"])))
    result = _backend(server.base_url, image_mode="none").stream(
        user_text="вопрос", image=b"\x89PNG\r\n\x1a\n")
    assert result.status == "error"
    assert "screenshot_unsupported" in str(result)


def test_model_error_event_is_reported_not_shown_as_an_answer(make_server):
    server = make_server(lambda h, body: _sse(h, [
        "data: " + json.dumps({"error": {"message": "model_not_permitted"}}) + "\n\n"]))
    result = _backend(server.base_url).stream(user_text="вопрос")
    assert result.status == "error"
    assert "model_not_permitted" in str(result)


def test_http_error_body_is_carried_into_the_diagnostic(make_server):
    def responder(handler, _body):
        payload = json.dumps({"error": {"message": "insufficient quota"}}).encode()
        handler.send_response(400)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    result = _backend(make_server(responder).base_url).stream(user_text="вопрос")
    assert result.status == "error"
    assert "insufficient quota" in str(result)
    assert "400" in str(result)


def test_non_streaming_json_response_is_still_understood(make_server):
    def responder(handler, _body):
        payload = json.dumps({"choices": [{"message": {"content": "одним куском"}}]}).encode()
        handler.send_response(200)
        handler.send_header("Content-Type", "application/json")
        handler.send_header("Content-Length", str(len(payload)))
        handler.end_headers()
        handler.wfile.write(payload)

    result = _backend(make_server(responder).base_url).stream(user_text="вопрос")
    assert str(result) == "одним куском"
    assert result.status == "success"


def test_empty_completion_is_a_failure_not_an_empty_answer(make_server):
    server = make_server(lambda h, body: _sse(h, ["data: [DONE]\n\n"]))
    result = _backend(server.base_url).stream(user_text="вопрос")
    assert result.status == "error"
    assert "empty completion" in str(result)


def test_deadline_stops_a_stream_that_never_gets_to_the_point(make_server):
    def responder(handler, _body):
        _open_sse(handler)
        handler.wfile.write(b"data: " + json.dumps(
            {"choices": [{"delta": {"content": "начало "}}]}).encode() + b"\n\n")
        handler.wfile.flush()
        time.sleep(1.2)          # the model went silent mid-sentence

    server = make_server(responder)
    started = time.monotonic()
    chunks = []
    result = _backend(server.base_url, timeout=0.4).stream(
        user_text="вопрос", on_chunk=chunks.append)
    assert chunks == ["начало "], "what arrived before the stall must still be shown"
    assert result.status == "timeout"
    assert time.monotonic() - started < 1.5


def test_first_token_deadline_is_separate_from_the_total_budget(make_server):
    def responder(handler, _body):
        _open_sse(handler)
        time.sleep(0.6)
        handler.wfile.write(("data: " + json.dumps(
            {"choices": [{"delta": {"content": "поздно"}}]}) + "\n\n").encode())

    server = make_server(responder)
    result = _backend(server.base_url, timeout=5, first_token_timeout=0.2).stream(
        user_text="вопрос")
    assert result.status == "timeout"
    assert "first token" in str(result)


def test_cancellation_between_events_ends_the_request(make_server):
    stopper = threading.Event()

    def responder(handler, _body):
        _open_sse(handler)
        handler.wfile.write(b"data: " + json.dumps(
            {"choices": [{"delta": {"content": "первый фрагмент"}}]}).encode() + b"\n\n")
        handler.wfile.flush()
        stopper.wait(2)
        handler.wfile.write(b": still here\n\ndata: [DONE]\n\n")
        handler.wfile.flush()

    server = make_server(responder)
    chunks = []

    def relay(text):
        chunks.append(text)
        stopper.set()

    result = _backend(server.base_url, timeout=5).stream(
        user_text="вопрос", on_chunk=relay, cancel=stopper)
    assert chunks == ["первый фрагмент"]
    assert result.status == "cancelled"


def test_models_preflight_proves_the_key_without_generating(make_server):
    server = make_server(lambda h, body: _sse(h, _chat_deltas(["не вызывали"])))
    models = _backend(server.base_url).list_models()
    assert models == ["gpt-6-luna"]
    assert server.body is None, "preflight must not reach the completion endpoint"


def test_rejected_key_is_a_configuration_error_with_a_clear_name(make_server):
    def unused(handler, _body):
        _sse(handler, _chat_deltas(["не здесь"]))

    with pytest.raises(HTTPConfigurationError) as caught:
        _backend(make_server(unused, models_status=401).base_url).list_models()
    assert "auth_rejected" in str(caught.value)


def test_missing_credential_names_the_variable_without_printing_a_value():
    with pytest.raises(HTTPConfigurationError) as caught:
        backend_from_spec({"base_url": "https://example.invalid/v1", "env_key": "ABSENT_KEY",
                           "model": "m"})
    assert "ABSENT_KEY" in str(caught.value)


def test_unknown_wire_api_is_rejected_before_any_request():
    with pytest.raises(HTTPConfigurationError):
        HTTPBackend(base_url="https://example.invalid/v1", api_key="k", model="m",
                    wire_api="carrier-pigeon")


# ── a router that sometimes drops the handshake (measured on the owner's endpoint) ──

class StubOpener:
    """Each outcome is either an exception to raise or a response to return."""

    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.models = []

    def open(self, request, timeout=None):
        self.calls += 1
        try:
            self.models.append(json.loads(request.data.decode())["model"])
        except (AttributeError, ValueError, KeyError):
            pass
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome


class StubResponse:
    def __init__(self, lines, content_type="text/event-stream"):
        self._lines = [line.encode() if isinstance(line, str) else line for line in lines]
        self.headers = {"Content-Type": content_type}

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False

    def __iter__(self):
        return iter(self._lines)

    def readline(self, _limit=-1):
        return self._lines.pop(0) if self._lines else b""


def _reset():
    return urllib.error.URLError(ConnectionResetError("handshake dropped"))


def test_a_dropped_handshake_is_asked_again_and_the_answer_still_arrives():
    backend = _backend("http://127.0.0.1:9")
    opener = StubOpener([_reset(), StubResponse(_chat_deltas(["Реплики", " не шардинг."]))])
    backend._opener = opener
    result = backend.stream(user_text="Масштабирование?")
    assert opener.calls == 2
    assert str(result) == "Реплики не шардинг."
    assert result.status == "success"


def test_a_route_that_never_answers_reports_one_error_after_the_attempts():
    backend = _backend("http://127.0.0.1:9")
    opener = StubOpener([_reset(), _reset()])
    backend._opener = opener
    result = backend.stream(user_text="Есть кто?")
    assert opener.calls == 2, "two tries, then honesty"
    assert result.status == "error"
    assert "unreachable" in str(result)


def test_a_half_streamed_answer_is_never_asked_twice():
    backend = _backend("http://127.0.0.1:9")
    lines = [_chat_deltas(["начало"])[0], _reset()]
    opener = StubOpener([_DroppingResponse(lines)])
    backend._opener = opener
    result = backend.stream(user_text="Сбой в середине?")
    assert opener.calls == 1, "a retry would show the same half twice"
    assert result.status == "error"


class _DroppingResponse(StubResponse):
    def __iter__(self):
        for value in self._lines:
            if isinstance(value, BaseException):
                raise value
            yield value

    def readline(self, _limit=-1):
        if not self._lines:
            return b""
        value = self._lines.pop(0)
        if isinstance(value, BaseException):
            raise value
        return value


# ── the Happ proxy as a second route to the same router ──

def test_the_proxy_route_answers_when_the_direct_route_is_dead():
    backend = _backend("http://127.0.0.1:9", fallback_proxy="http://127.0.0.1:10809",
                       proxy_opener=StubOpener(
                           [StubResponse(_chat_deltas(["через прокси"]))]))
    backend._opener = StubOpener([_reset(), _reset()])
    result = backend.stream(user_text="Прямой путь умер?")
    assert str(result) == "через прокси"
    assert result.status == "success"
    assert backend._opener.calls == 2, "both direct attempts happened first"


def test_the_proxy_is_not_touched_when_the_direct_route_works():
    proxy = StubOpener([StubResponse(_chat_deltas(["не понадобился"]))])
    backend = _backend("http://127.0.0.1:9", fallback_proxy="http://127.0.0.1:10809",
                       proxy_opener=proxy)
    backend._opener = StubOpener([StubResponse(_chat_deltas(["напрямую"]))])
    result = backend.stream(user_text="Прямой путь живой?")
    assert str(result) == "напрямую"
    assert proxy.calls == 0


def test_without_a_configured_proxy_the_error_stays_the_first_one():
    backend = _backend("http://127.0.0.1:9")
    backend._opener = StubOpener([_reset(), _reset()])
    result = backend.stream(user_text="Прокси не настроен")
    assert "unreachable" in str(result)
    assert backend._opener.calls == 2


def test_the_proxy_address_comes_from_the_config_block(monkeypatch):
    monkeypatch.setenv("GHOST_ROUTER_KEY_PROBE", "k")
    spec = {"base_url": "https://router.example/v1", "env_key": "GHOST_ROUTER_KEY_PROBE",
            "model": "m"}
    backend = backend_from_spec({**spec, "fallback_proxy": "http://127.0.0.1:10809"})
    assert backend.fallback_proxy == "http://127.0.0.1:10809"
    assert backend._fallback_opener() is not None
    assert backend_from_spec(spec)._fallback_opener() is None


# ── a stalled model is replaced by the next one on the same deadline ──

def test_a_stalled_model_is_replaced_by_the_fallback_model():
    import socket as _socket

    backend = _backend("http://127.0.0.1:9", model="gpt-6.2-sol",
                       fallback_models=["gpt-6.1-sol"])
    opener = StubOpener([_socket.timeout("silence"), _socket.timeout("silence"),
                         StubResponse(_chat_deltas(["ответил запасной"])),
                         StubResponse(_chat_deltas(["больше не нужно"]))])
    backend._opener = opener
    result = backend.stream(user_text="Основной молчит?")
    assert str(result) == "ответил запасной"
    assert result.status == "success"
    assert opener.models[:2] == ["gpt-6.2-sol", "gpt-6.2-sol"]
    assert opener.models[2] == "gpt-6.1-sol"


def test_the_fallback_list_is_optional_and_read_from_the_config(monkeypatch):
    monkeypatch.setenv("GHOST_ROUTER_KEY_PROBE", "k")
    spec = {"base_url": "https://router.example/v1", "env_key": "GHOST_ROUTER_KEY_PROBE",
            "model": "gpt-6.2-sol", "fallback_models": ["gpt-6.1-sol", " gpt-5.6-luna ", ""]}
    backend = backend_from_spec(spec)
    assert backend.fallback_models == ["gpt-6.1-sol", "gpt-5.6-luna"]
    assert backend_from_spec({k: v for k, v in spec.items() if k != "fallback_models"}
                             ).fallback_models == []


def test_a_dead_primary_and_a_dead_fallback_report_the_last_failure():
    import socket as _socket

    backend = _backend("http://127.0.0.1:9", fallback_models=["gpt-6.1-sol"],
                       timeout=3.0, first_token_timeout=1.0)
    backend._opener = StubOpener([_socket.timeout(), _socket.timeout(),
                                  _socket.timeout(), _socket.timeout()])
    result = backend.stream(user_text="Все молчат?")
    assert result.status == "timeout"
    assert backend._opener.calls == 4


# ── hardening (26.11.2026) ──

def test_a_redirect_never_carries_the_key_to_another_host(make_server):
    target = make_server(lambda h, body: _sse(h, _chat_deltas(["не должен был ответить"])))
    target.headers = {}

    def redirect(handler, _body):
        handler.send_response(307)
        handler.send_header("Location", f"{target.base_url}/chat/completions")
        handler.send_header("Content-Length", "0")
        handler.end_headers()

    source = make_server(redirect)
    result = _backend(source.base_url).stream(system="s", history=[], user_text="вопрос")
    assert result.status == "error"
    assert "307" in str(result)
    assert target.body is None, "the redirected request must not be sent"


def test_logged_urls_lose_the_password_and_the_query():
    from llm_http import _redact

    assert _redact("http://user:secret@127.0.0.1:10809/v1?token=abc") == "http://127.0.0.1:10809/v1"
    assert "secret" not in _redact("socks5://me:secret@proxy.local:1080")


def test_an_oversized_stream_is_a_clean_error_not_a_crash(make_server, monkeypatch):
    import llm_http

    monkeypatch.setattr(llm_http, "MAX_RESPONSE_BYTES", 400)
    server = make_server(lambda h, body: _sse(h, _chat_deltas(["слово "] * 40)))
    result = _backend(server.base_url).stream(system="s", history=[], user_text="вопрос")
    assert result.status == "error"
    assert "response_too_large" in str(result)


def test_an_endless_line_is_a_protocol_error(make_server, monkeypatch):
    import llm_http

    monkeypatch.setattr(llm_http, "MAX_RESPONSE_BYTES", 400)
    server = make_server(lambda h, body: _sse(h, ["data: " + "x" * 2000]))
    result = _backend(server.base_url).stream(system="s", history=[], user_text="вопрос")
    assert result.status == "error"
    assert "protocol_error" in str(result)
