# JARVIS architecture

*Run 7 (2026-12-10), branch `run7`; updated in Run 8 (2026-12-11, branch `run8`). This describes the code as it is, and says where something is untested.
Details: [`P1_API.md`](P1_API.md) (HTTP API), [`VOICE.md`](VOICE.md) (voice), [`TOOLS.md`](TOOLS.md) (agent tools),
[`DECISIONS.md`](DECISIONS.md) (why).*

JARVIS is a local-first personal assistant for one person on one Mac. Everything runs on that Mac: a FastAPI backend
on `127.0.0.1:8001`, Ollama on loopback for the language model, a React web interface served by the backend, and an
optional voice daemon in its own process and Python environment. There are no cloud APIs and no telemetry.

## 1. Components

```mermaid
flowchart LR
    subgraph Browser["Browser (same Mac)"]
        UI["Web interface<br/>React + Vite, served at /app"]
    end

    subgraph Backend["Backend process: FastAPI on 127.0.0.1:8001"]
        MW["Middleware<br/>host allowlist, origin guard,<br/>body limits, request IDs"]
        CHAT["chat_service<br/>/chat, /chat/stream, /sessions"]
        SESS["sessions<br/>in-memory, idle expiry"]
        SCAN["secret_scanner<br/>redaction"]
        OLL["ollama_service<br/>streaming, fallback,<br/>reasoning hold-back (E6),<br/>pass-through list (E7)"]
        API["api/<br/>/conversations, /memories"]
        VAPI["api/voice<br/>/voice/* (off by default)"]
        AGENT["agent/<br/>router, registry, tiers,<br/>audit log"]
        STORE["storage/<br/>SQLite, migrations,<br/>backup, restore"]
    end

    subgraph Voice["Voice daemon process (voice-env, optional)"]
        LIVE["live.LiveSession<br/>keys, signals, pumps"]
        DAEMON["daemon.VoiceDaemon<br/>state machine"]
        ENG["engines<br/>wake, VAD, STT, TTS"]
        AUDIO["audio_io<br/>MicSource, SpeakerSink"]
        BC["backend_client<br/>httpx, loopback only"]
    end

    OLLAMA[("Ollama on 127.0.0.1:11434<br/>qwen3:4b, llama3.2:3b;<br/>voice: qwen3:4b-instruct-2507")]
    DB[("data/jarvis.db<br/>SQLite, owner-only")]
    MODELS[("voice-models/<br/>outside the repo")]
    FILES[("~/JARVIS-Files<br/>approved folder")]

    UI -- "HTTP, same origin" --> MW
    MW --> CHAT & API & VAPI
    CHAT --> SESS & SCAN & OLL
    CHAT --> STORE
    API --> STORE
    VAPI --> AGENT
    AGENT --> FILES
    OLL --> OLLAMA
    STORE --> DB
    LIVE --> DAEMON
    DAEMON --> ENG & AUDIO & BC
    ENG --> MODELS
    BC -- "HTTP + per-boot voice token" --> MW
```

| Part | Where | Notes |
|---|---|---|
| Backend | `backend/` | `main.py` app factory; `chat_service.py` chats and sessions; `ollama_service.py` the only Ollama client |
| Storage | `backend/storage/` | one SQLite file, WAL, `secure_delete`, verified backups, crash-safe restore |
| Agent | `backend/agent/` | rules-first intent routing; tools up to Tier 2 only; append-only audit log with argument digests |
| Web interface | `frontend/` | React; strict CSP; replies shown as plain text; streams with Stop and a fallback; Memories screen (Run 7) |
| Voice daemon | `voice/` | separate process and venv; models outside the repo; talks to the backend over loopback only; `voice/run_stack.sh` starts backend + live daemon in one command and stops only the backend it started (Run 7) |
| Developer tools | `tools/` | `bench_voice_models.py`: times reply models through the real backend (Run 7); not part of the running app |

## 2. One voice turn

The live loop (Run 6) is tested end to end with **fake** microphone and speaker devices through the real backend
(`voice/tests/test_live_loop.py`). It has never run with real devices.

```mermaid
sequenceDiagram
    autonumber
    actor U as You
    participant L as LiveSession
    participant M as MicSource
    participant D as VoiceDaemon
    participant E as Engines (VAD, STT, TTS)
    participant B as Backend :8001
    participant O as Ollama
    participant S as SpeakerSink

    U->>L: Return (push-to-talk) or "Hey JARVIS" (if enabled)
    L->>D: push_to_talk() / wake
    D->>S: chime (existing hook, unchanged)
    loop 80 ms frames
        M->>L: frame (RAM only)
        L->>D: on_frame
        D->>E: voice activity
    end
    E-->>D: end of speech (silence)
    D->>E: transcribe (Parakeet, local)
    D->>B: POST /voice/agent (token)
    alt a tool handles it (time, open app, approved folder)
        B-->>D: spoken result
    else a normal question
        Note over D,B: the session was created with {"mode": "voice"} (Run 7):<br/>one style line asks for 1–3 short, plain sentences
        D->>B: POST /chat/stream (session)
        B->>O: /api/chat, stream
        O-->>B: tokens (a reasoning model: reasoning, "</think>", then the answer)
        Note over B: E6 (any model NOT listed): everything is held back until "</think>"<br/>or a normal end, so reasoning is never sent early.<br/>E7 (a model listed in JARVIS_STREAM_PASSTHROUGH_MODELS,<br/>e.g. the instruct voice model): passed through as it arrives,<br/>so the first sentence is spoken while the rest is written
        B-->>D: SSE start, delta…, done
    end
    D->>E: speak each sentence (Kokoro)
    E->>S: audio (bounded RAM queue)
    S-->>U: sound
    D->>S: wait until played out
    D->>D: follow-up window (8 s)
    opt barge-in or Stop (key x/s, page button, "stop listening")
        U->>L: stop
        L->>S: flush (queued audio dropped at once)
        L->>B: POST /sessions/{id}/cancel
    end
```

The voice daemon's states: `muted → standby → wake_detected → listening → endpointing → transcribing → thinking →
speaking → follow_up`, plus `awaiting_confirmation` (the save question) and `error`. It starts **muted**. Only a key
(`r`) or the web page resumes it, never a voice command.

## 3. The opt-in save flow

Nothing is stored unless you say yes. A session lives in memory; the backend writes to SQLite only after an explicit
decision, and only redacted text.

```mermaid
flowchart TD
    A["Session created<br/>(in memory only)"] --> B["Turns: message, then reply<br/>(transcript kept in RAM)"]
    B --> C{"End of conversation<br/>(button, 'goodbye', idle)"}
    C --> D["Save question<br/>web: Yes / No<br/>voice: short allowlist of 'yes'"]
    D -->|"Yes"| E["secret_scanner redacts<br/>[REDACTED:rule]"]
    E --> F[("SQLite: conversation,<br/>title, messages")]
    D -->|"No, silence, timeout,<br/>shutdown, crash"| G["Session erased<br/>nothing written"]
    C -->|"idle expiry without an answer"| G
    F --> H["Delete later: secure_delete,<br/>then WAL checkpoint"]
```

- Default is **No**. Voice: silence or anything outside the "yes" allowlist is a No. Shutting the live daemon down
  ends the session and decides No (Run 6).
- Memories are separate: only through `/memories` (and the web interface's Memories screen, Run 7), never inferred.
- Copies remain in backups and in Time Machine after deletion; see `PUBLIC_RELEASE_CHECKLIST.md` and the README's
  Privacy section.

## 4. Security boundaries

```mermaid
flowchart LR
    subgraph Outside["Outside this Mac"]
        NET(("Internet"))
    end
    subgraph Mac["This Mac"]
        subgraph Untrusted["Untrusted inputs"]
            WEB["Other web pages<br/>in the browser"]
            DOC["Documents in<br/>approved folders"]
            MODEL["Model output"]
            SOUND["Room sound"]
        end
        subgraph Trust["Trusted core (loopback only)"]
            BE["Backend :8001"]
            VD["Voice daemon"]
            OL["Ollama :11434"]
        end
        DATA[("data/<br/>owner-only")]
        OS["macOS apps<br/>(4 allowlisted)"]
    end

    NET -. "no listener; no outbound calls" .- BE
    WEB -- "Host allowlist; Origin/Sec-Fetch-Site<br/>checks on writes; no CORS" --> BE
    VD -- "per-boot token, 0600 file" --> BE
    BE -- "loopback only, no proxies" --> OL
    BE --> DATA
    DOC -- "read-only; taint: later Tier ≥2 needs Yes,<br/>Tier ≥3 refused" --> BE
    MODEL -- "plain text in the UI;<br/>never runs code" --> BE
    SOUND -- "wake/PTT opens one window;<br/>never resumes or confirms Tier 3" --> VD
    BE -- "open -b, Tier 1, allowlist" --> OS
```

| Boundary | Control | Where tested |
|---|---|---|
| Network | binds to loopback only; Ollama must be loopback; port 8000 refused; HTTP proxies ignored | `tests/test_security.py`, `tests/test_config.py`, `tests/test_run_script.py` |
| Browser | Host allowlist (DNS rebinding); cross-site writes refused; strict CSP; no CORS headers | `tests/test_security.py`, `frontend/src/__tests__` |
| Voice daemon → backend | per-boot random token in an owner-only file; `/voice/agent` does nothing without it | `tests/test_voice_api.py` |
| Agent tools | Tiers 0–2 only; no shell, no AppleScript; approved roots only; taint rule; audit with digests, no text | `tests/test_agent*.py` |
| Storage | owner-only modes, no symlinks, parameterised SQL, integrity checks, verified backups | `tests/test_storage*.py` and others |
| Logs | IDs, codes, timings and counts only; never messages, replies, transcripts or audio | backend and `voice/tests/test_static.py` |
| Microphone and speaker | permission flag + pinned library + typed `YES`; library imported lazily in one place; tests block it | `voice/tests/test_static.py`, `test_mic_source.py`, `test_speaker_sink.py`, `test_live_loop.py` |
| Model reasoning | held back on the stream until `</think>` (E6) for every model not in `JARVIS_STREAM_PASSTHROUGH_MODELS` (empty by default; E7); `strip_reasoning` on the non-stream path and for the final `done` reply | `tests/test_reasoning_stream.py`, `tests/test_stream_passthrough.py`, `voice/tests/test_daemon_reasoning.py`, `voice/tests/test_daemon_passthrough.py` |

What is **not** a boundary yet: other processes running as the same macOS user can read the owner-only files
(the database, the voice token). JARVIS assumes the user account itself is not compromised.
