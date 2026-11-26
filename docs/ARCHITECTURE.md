# Architecture

Ghost is a Qt (PySide6) desktop app that sits beside a job interview. It listens to
the interview audio, decides when a question is finished, asks a model over HTTP,
and streams the answer into a small overlay that can be hidden from screen sharing.
`PipelineWorker(QThread)` owns the audio/STT/model resources; the main thread owns
the overlay and only receives explicitly queued Qt signals guarded by a worker
identity and generation number.

## Data flow

```
system monitor / microphone (AudioCapture + VAD)
      │  speech ends → one request-owned WAV
      ▼
STTProcess                    persistent spawn child, bounded JSON IPC
      │  transcript → QuestionGate
      │                fast 150 ms after "?", medium 500 ms, slow 900 ms
      │                fillers and rephrasings never start a second request
      ▼
worker queue (one answer at a time)
      │  manual mode waits for Ctrl+Enter / ask_now()
      │  a new question interrupts a stale answer
      ▼
InterviewContext + Conversation       CV, vacancy, notes (BM25), last 14 exchanges
      ▼
LLMSession._ask_http → HTTPBackend.stream
      │  direct ×2 → local proxy ×2 → next model …  (one shared deadline)
      ▼  Qt signals: transcript_received → answer_chunk* → answer_ready | error_occurred
OverlayWindow                          provisional draft → final success or error
      │
      └→ InterviewRecord (records/<date>_<time>.md) → `--debrief`
```

## Modules

| Module | Responsibility |
|--------|----------------|
| `main.py` | argument parsing, config load, GUI/CLI/debrief/selftest entry |
| `worker.py` | `PipelineWorker` — modes, request queue, interruption, records, metrics |
| `audio_capture.py` | loopback or mic capture, VAD, silence timeout, gate feeding |
| `question_gate.py` | decides *when a question is a question*: timing, fillers, dedupe |
| `stt_fast.py`, `stt_process.py` | faster-whisper/Groq behind one lazy child process |
| `conversation.py` | bounded dialogue; `messages()` for the API, `transcript()` for prose |
| `interview_context.py` | CV/vacancy/notes/knowledge, BM25 retrieval, prompt templates |
| `orchestrator.py` | `LLMSession` — HTTP transport plus the older CLI adapters |
| `llm_http.py` | SSE streaming for chat/responses/anthropic, routes, fallbacks |
| `llm_result.py` | `LLMResult(str)` with an explicit outcome status |
| `cli_contract.py` | explicit Codex provider metadata, bounded private snapshots |
| `screen_monitor.py` | capture, downscale to 1568 px, exclude-rect blanking |
| `kwin_capture.py` | Wayland: KWin's compositor pixels over D-Bus (`jeepney`) |
| `session_record.py` | the interview as a Markdown+JSONL document, debrief prompt |
| `hotkeys.py` | X11 `XGrabKey` manager with a Qt-shortcut fallback |
| `control.py`, `ghostctl.py` | Unix-socket command channel for Wayland and scripts |
| `overlay_window.py` | overlay, glass themes (`overlay.theme`: liquid/light/dark) and the KWin blur request, controls, caption, pace, stealth, exclude rect |
| `selftest.py` | local readiness report without spending a model request |
| `config_helper.py` | builds context, backend and session from a config dict |

## When a question is a question

`QuestionGate` sits between the transcript callback and the request queue. It is
open while speech is running, and starts a countdown after the last word:
150 ms if the sentence ended with `?`, 500 ms by default, 900 ms for long text. Any
new speech cancels the countdown and, if the previous transcript was the same
question or a filler ("мм", "ну", "это самое"), replaces it instead of asking twice.
`flush()` at a capture gap decides the final text. This is what makes auto mode
usable: Ghost answers the interviewer's finished question, not every pause.

## One answer at a time

The worker keeps a single-threaded request pipeline. In `auto` mode a finished
question starts a request immediately; in `manual` mode the transcript only
accumulates and `ask_now(text)` (button, `Ctrl+Enter`, `ghostctl ask`) triggers it.
While a request is in flight, a new question sets the cancel flag and queues the new
text, so a stale answer cannot overwrite a fresh one on screen. Metrics (`total_ms`,
`first_token_ms`) are emitted per request and shown as the pace label.

Dialogue memory is owned by the pipeline, not by one transport: a successful
exchange is appended to `Conversation` before the answer is displayed, failures are
not. `Conversation` keeps the last `history_turns` pairs inside `history_chars`.

## HTTP transport

`HTTPBackend.stream()` speaks three wire APIs (`chat`, `responses`, `anthropic`)
and reads `text/event-stream` incrementally, calling `on_chunk` per delta.
`data: [DONE]` ends the stream and is not an empty answer; an authoritative full
message replaces the accumulated deltas. Screenshots go as a data-url part when the
route supports images and are rejected explicitly when it does not.

Deadlines and routes, all inside one `response_timeout` budget:

| Setting | Meaning |
|---|---|
| `first_token_timeout` | silence before the first character; also caps the socket read so a dead stream is abandoned early |
| `attempts` | repeats while nothing has been streamed (a dropped TLS handshake is common on the owner's router) |
| `fallback_proxy` | second route to the same endpoint (the local Happ proxy) |
| `fallback_models` | next models to try when a route is alive but the model is slow |

A retry never happens after characters reached the screen: it would show half an
answer twice. `preflight` (`GET /models`) runs once at start and reports an
`auth_rejected` style error before the interview rather than during it.

The older CLI adapters (Claude `--print` stream-json, Codex, generic commands) keep
their own bounded loops: nonblocking selectors, monotonic deadline, 1 MiB per line,
2 MiB accumulated text, 8 KiB stderr tail, nonzero exit or incomplete protocol can
never become success.

## Candidate materials

`InterviewContext.from_config()` reads the CV, the vacancy, the candidate's notes
and a knowledge directory. Knowledge is chunked and searched with BM25 (k1 1.5, b
0.75) plus a light Russian/English stemmer; the top `knowledge_chunks` fragments
relevant to *this* question go into the user message. The system prompt states the
rules: answer as the candidate, use only the materials, admit what is not there,
answer in `context.language`. Prompt templates are config-driven and substituted
brace-safely (a transcript containing `{}` cannot break them).

## Cancellation and terminal outcomes

`LLMResult(str)` carries a per-request status: `success`, `error`, `timeout`,
`cancelled` or `mock`. The worker emits `answer_ready` only for nonempty success.
The status is never inferred from answer text — a literal `[timeout]` can be success.

`LLMSession.close()` prevents new requests and cleans up owned resources: the POSIX
process group of CLI providers, the HTTP session, the STT child, capture callbacks
and finally screen resources. Failed cleanup retains ownership so a later close can
retry. Stop invalidates the UI generation and only sets the stop event; it does not
wait in the GUI. Restart and quit require confirmed cleanup, not merely
`QThread.finished`. Late signals cannot update a different worker generation.

## Screen, stealth and the command socket

Screenshots are on demand only: «Снимок», `Ctrl+Shift+S` or `ghostctl snap` set the
flag and ask at once (the typed question, or a stock «what is on the screen» one), so
that request grabs one frame. The grabber downscales to 1568 px on the long edge,
writes fast PNG, and blanks the overlay's own rectangle so Ghost never reads its own
previous answer. `overlay.stealth: bypass` sets `X11BypassWindowManagerHint`, which
removes the window from the window list and the compositor's switcher.

Under Wayland an X11 grab of foreign windows is black (measured 2026-11-23: a frame
of the live overlay came back all black), so `screenshot.wayland: auto` asks KWin's
`org.kde.KWin.ScreenShot2.CaptureArea` over D-Bus — the caller hands over a pipe and
KWin writes PNG into it. KDE answers that with a screen-record permission; when it is
not granted (or hands back a blank frame, measured 2026-11-26) Ghost runs Spectacle,
which KWin trusts with the screen. A black `mss` frame on Wayland raises instead of
being sent: the model would describe nothing with confidence.

`overlay.hide_from_capture` (default on) keeps the overlay out of screen sharing on
KDE: a one-shot KWin script sets `excludeFromCapture` on the window with Ghost's pid
(`kwin_exclude.py`), again after every show because an override-redirect window is a
new KWin object each time it maps. Measured on Plasma 6.8.3: with the flag a Spectacle
frame had no overlay at its run button; with the flag cleared the button was there. `--snapshot out.png` renders the overlay (demo text, no model, no
audio) for documentation and bug reports.

The tool and model dropdowns belong to the CLI adapters. With `provider: http` they
are hidden (`overlay.pickers` forces either way): a dropdown that rewrites
`backend.http_spec` silently wiped the transport of the owner's profile on 2026-11-23
and the interview died the moment it started.

Global keys are grabbed with `XGrabKey` on the root window (X11). Under Wayland the
compositor keeps native-application keys, so `ControlSocket` also listens on
`$XDG_RUNTIME_DIR/ghost-<uid>.sock` and any desktop shortcut can run `ghostctl ask |
snap | hide | mode | status`. Commands execute on the GUI thread (the accepting
thread only queues them); `status` answers immediately because it is read-only. A
second Ghost instance refuses to steal the socket, a stale socket file from a crash
is replaced, and closing the interview removes the socket.

## Records and debrief

`InterviewRecord` writes questions, answers, timings and errors to
`records/<date>_<time>[_title].md` with a JSONL sidecar, mode 600, git-ignored.
`--debrief [record]` asks the model for an analysis of that record: what went well,
which answers were weak, what to fix before the next interview.

## STT

`create_stt("auto")` picks Groq when `GROQ_API_KEY` exists, otherwise local
faster-whisper. `stt_process` lazily spawns one persistent child so model loading is
amortised; frames are bounded JSON (16 KiB request / 64 KiB response) with
deadlines, cancellation and reap. AudioCapture runs one transcription at a time and
owns its WAV until the child is reaped. STT failures go to an error callback and are
never turned into a question. `whisper_model: small` is the Russian target; the
cached `base` measured 0/5 semantic stems on synthetic speech.

## Verification status

The offline suite (383 tests, 1 skip) uses real local subprocesses, a real local SSE
HTTP server, synthetic CLI/STT backends, controlled capture and an actual offscreen
Qt event queue. It covers gate timing, queue and interruption, cancellation, route
and model fallback, resource ownership, retrieval, records, overlay controls and the
command socket.

Live evidence on the owner's laptop, 2026-11-23: `--selftest` reports the HTTP
endpoint (21 models, 1.1–3.6 s), the PipeWire monitor, the loaded CV (8038 chars), a
screenshot with the overlay blanked out, the hotkey grab (with an honest Wayland
caveat) and the ghostctl socket. `ghost-owner --check` and `--gui-smoke` pass with
the new overlay. Two end-to-end requests through the real app answered with CV-grounded text:
`--once` in 5.5 s to the first token / 9.5 s total, and the overlay path (autostart +
`ghostctl ask`) in 3.4 s / 4.6 s. Model latencies across
all 21 router models are measured and recorded in the README.

Not yet proven: `faster-whisper small` quality — the snapshot directory exists but holds no
`model.bin`; the Hugging Face blob host
`us.aws.cdn.hf.co` stalled from this network on 2026-11-23 over the direct route,
the Happ proxy and a mirror; metadata resolves fine), a real two-device interview
(screen-share invisibility of the stealth overlay), microphone capture as opposed to
the loopback monitor, and full provider isolation of the legacy CLI adapters.

## Tools registry

`utils.load_tools()` reads `src/tools.yaml` for the CLI adapters: `id`, `label`,
`provider` (`claude` | `codex` | `generic`) and `models`; `generic` supplies a
command template with `{model}` substituted and the prompt on stdin. HTTP is
configured through `backend.http_spec` instead of this registry.
