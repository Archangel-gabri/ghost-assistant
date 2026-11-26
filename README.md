# Ghost — the interview copilot

Hears the interviewer, types an answer into a small overlay in seconds, remembers
the dialogue and knows your CV. Linux, Python 3, PySide6/Qt 6.

**[Русская версия →](README.ru.md)**

![The Ghost overlay during an interview](assets/readme/overlay-interview.png)

## What it does

- **Listens to the system mix** (a PipeWire monitor) or the microphone — the
  interviewer is in Zoom or Meet, Ghost hears what you hear.
- **Waits for the question to finish**: 150 ms after a `?`, 500 ms for an ordinary
  sentence, 900 ms for a long one. "Uhm" and short filler never trigger an answer,
  and a rephrased question replaces the previous one instead of asking twice.
- **Streams the answer over HTTP** from your own router (OpenAI-compatible,
  Anthropic, Responses): the first characters arrive in 3–6 s and the text keeps
  growing while the model talks. A silent model or a dropped TLS handshake is
  repaired without you noticing — see *Routes*.
- **Remembers the interview**: the last 14 exchanges ride along in the next request,
  so "and in more detail?" works.
- **Knows the candidate**: CV, vacancy and your notes, retrieved per question with
  BM25 and light stemming instead of dumping the whole CV into the prompt.
- **Looks at the screen only when asked** (📸 or `Ctrl+Shift+S`) and cuts its own
  overlay out of the capture so it never reads its own previous answer.
- **Hides itself**: `overlay.stealth: bypass` removes the window from the window
  list and the compositor's switcher; `ghostctl hide` toggles it.
- **Writes the interview down** to `records/` and analyses it afterwards with
  `--debrief`.
- **Checks itself in two seconds**: `./run.sh --selftest` reports transport, model
  list, system audio, CV, screenshot, hotkeys and records — without a model call.

## Run it

```bash
./run.sh                    # overlay (config.local.yaml, else src/config-fast.yaml)
./run.sh --selftest         # what is ready and what is not, no model request
./run.sh --once "a question"
./run.sh --cli
./run.sh --debrief          # analyse the newest interview record
```

The KDE entry point uses `ghost-owner`, which injects the API key from
`secrets/env/` and starts the same `config.local.yaml`.

## Keys

| Action | Key | Same thing without a key |
|---|---|---|
| Answer the last heard question now | `Ctrl+Enter` | `ghostctl ask` |
| Answer what you typed in the field | Enter in the field | `ghostctl ask "text"` |
| Attach a screenshot to the next answer | `Ctrl+Shift+S` | `ghostctl snap` |
| Hide / show the overlay | `Ctrl+Shift+H` | `ghostctl hide` |
| Manual ⇄ Auto | `Ctrl+Shift+A` | `ghostctl mode manual` |

On X11 Ghost grabs the keys itself. On Wayland the compositor keeps global keys
away from X11 windows, so bind the keys to `ghostctl` (KDE: *Global Shortcuts →
Command →* `python3 src/ghostctl.py snap`). Combos live in the `hotkeys` block.
A second launch does not stack another overlay on top: it shows the Ghost that
already runs (through the same socket) and exits.

## Routes and spare models

The owner's router sometimes stalls a TLS handshake or holds the first token for
tens of seconds. Ghost expects that: two direct attempts → the local Happ proxy →
the next model in `fallback_models`, all inside one shared deadline. A retry only
happens while no character has reached the screen yet.

Measured 2026-11-23 across 21 router models (time to first token): `gpt-6.2-sol`
4.0 s (default), `gpt-6-luna` 3.4 s, `gpt-6-astra` 3.8 s, `gpt-6.1-sol` 3.1 s but
spiking to 20 s, `gpt-5.6-luna` 6.8 s; `gpt-6-sol`/`gpt-6.1-terra`/`gpt-5.6-terra`
18–19 s and `gpt-6.2-astra` 39 s are too slow for an interview; the image models,
`gpt-6-chat-thinking` and `qwen38-flash-next-uncensored` do not answer chat here.

## Speech

```bash
./run.sh --selftest                       # says whether the weights are on disk
hf download Systran/faster-whisper-small  # ~480 MB, the weights are model.bin
```

`--selftest` says whether the model is cached. On synthetic Russian speech the
small model is the current target; the `base` model measured 0/5 semantic stems.

## Screenshots under Wayland

On X11 the capture is `mss`. Under Wayland an X11 grab of foreign windows is black,
so Ghost asks KWin (`org.kde.KWin.ScreenShot2`, requires `jeepney`); KDE answers that
with a screen-record permission — grant it in *System Settings → Privacy*, or set
`screenshot.wayland: mss` on an X11 session. `--snapshot out.png` renders the overlay
for docs and bug reports.

## Tests

```bash
QT_QPA_PLATFORM=offscreen python3 -m pytest -q tests
ruff check src tests
```

370 tests, 1 skip: a real local SSE server, the request queue and cancellation,
the question gate, BM25 retrieval, records, the overlay (including that its controls
keep their place when the state changes), the command socket and screenshots with
the overlay cut out.

## Privacy

The CV, vacancy, notes and interview records are read from paths in your profile
and are git-ignored. The config stores only the *name* of the key variable; the
value comes from the environment.

Architecture: [`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md) ·
status and open items: [`docs/STATUS.md`](docs/STATUS.md)
