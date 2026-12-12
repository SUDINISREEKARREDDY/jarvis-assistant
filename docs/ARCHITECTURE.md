# JARVIS architecture

*Run 7 (2026-12-10), branch `run7`; updated in Run 8 (2026-12-12, branch `run8`): every diagram was re-read against the code.
This describes the code as it is, and says where something is untested.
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
| Agent | `backend/agent/` | rules-first intent routing; ten tools, Tier 0–2 only; append-only audit log with argument digests; no audit, no action (Run 8) |
| Web interface | `frontend/` | React; strict CSP; replies shown as plain text; streams with Stop and a fallback; Memories screen (Run 7) |
| Voice daemon | `voice/` | separate process and venv; models outside the repo; talks to the backend over loopback only; `voice/run_stack.sh` starts backend + live daemon in one command and stops only the backend it started (Run 7) |
| Developer tools | `tools/` | `bench_voice_models.py`: times reply models through the real backend (Run 7); `security_evidence.py`: runs the tests mapped in [`SECURITY_EVIDENCE.md`](SECURITY_EVIDENCE.md) (Run 8); not part of the running app |
| Long test runs | `soak/`, `voice/tests/` | soak and fuzz runs marked `slow`, only with `-m slow` (Run 8) |

## 2. One voice turn

The audio path, from sound to sound. Audio stays in RAM and is overwritten after use; nothing records it.

```mermaid
flowchart LR
    MIC["Microphone<br/>(off unless allowed)"] --> FR["80 ms frames<br/>16 kHz, mono"]
    FR --> WAKE["Wake word<br/>openWakeWord, 0.5<br/>(0.8 while speaking<br/>on speakers)"]
    KEY["Push-to-talk key<br/>(the default)"] --> WIN
    WAKE -- "opens one window,<br/>nothing else" --> WIN["Listening window<br/>6 s to start speaking"]
    FR --> WIN
    WIN --> VAD["Silero VAD + endpointer<br/>ends after 700 ms of silence<br/>or 30 s"]
    VAD --> STT["Parakeet (MLX)<br/>fallback whisper.cpp"]
    STT --> FILT["Filter: blank output and<br/>likely filler words dropped"]
    FILT --> CMD{"Fixed command?<br/>(in the daemon)"}
    CMD -- "stop listening, stop,<br/>goodbye" --> SM["State machine"]
    CMD -- "anything else" --> AG["POST /voice/agent"]
    AG -- "a tool answered" --> TTS
    AG -- "chat" --> ST["POST /chat/stream"]
    ST --> SPLIT["Sentence splitter"]
    SPLIT --> TTS["Kokoro, one sentence<br/>at a time (fallback: say)"]
    TTS --> SPK["Speaker queue<br/>flushed by Stop"]
```

The live loop (Run 6) is tested end to end with **fake** microphone and speaker devices through the real backend
(`voice/tests/test_live_loop.py`). With real devices the owner ran it twice (2026-12-12): spoken replies,
opening Safari, barge-in with Return, the Stop keys and saving by voice worked; nothing was measured ([`VOICE.md`](VOICE.md) §8).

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
    A["Session created<br/>(in memory only)"] --> T["Turn finished:<br/>message and reply"]
    T --> R["secret_scanner redacts both<br/>[REDACTED:rule]"]
    R --> B["Transcript<br/>(redacted, in RAM)"]
    B --> C{"End of conversation<br/>(button, 'goodbye', idle)"}
    C --> D["Save question<br/>web: Yes / No<br/>voice: short allowlist of 'yes'"]
    D -->|"Yes"| F[("SQLite: conversation,<br/>title, messages")]
    D -->|"No, silence, timeout,<br/>shutdown, crash"| G["Session erased<br/>nothing written"]
    C -->|"idle expiry without an answer"| G
    F --> H["Delete later: secure_delete,<br/>then WAL checkpoint"]
```

- Redaction runs before a turn enters the transcript, so the plain text of a detected secret is never kept, saved or not.
  A cancelled or failed turn is not added at all.
- Default is **No**. Voice: silence or anything outside the "yes" allowlist is a No. Shutting the live daemon down
  ends the session and decides No (Run 6).
- Memories are separate: only through `/memories` (and the web interface's Memories screen, Run 7), never inferred.
- After a deletion, copies remain in JARVIS backups and in older Time Machine snapshots (§6); see `PUBLIC_RELEASE_CHECKLIST.md` and the Privacy
  section of [`REFERENCE.md`](REFERENCE.md#privacy).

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
        OS["macOS apps<br/>(allowlisted)"]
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

## 5. How a spoken request becomes an action

Only the voice daemon can reach the agent (`POST /voice/agent`, with its token). The web page and `/chat` cannot.

```mermaid
flowchart TD
    T["Transcript from the daemon<br/>(max 1,000 characters)"] --> TOK{"Voice on and<br/>token correct?"}
    TOK -- "no" --> REF["401 / 403, nothing runs"]
    TOK -- "yes" --> RULES["RuleRouter: whole-sentence rules,<br/>first control words, then tools"]
    RULES -- "no rule matches" --> LLM{"Model routing on?<br/>(off by default)"}
    LLM -- "no, or any error" --> CHAT["kind: chat<br/>the daemon streams a normal reply"]
    LLM -- "yes" --> PLAN
    RULES -- "control word" --> CTRL["kind: control<br/>the daemon stops, mutes or ends"]
    RULES -- "tool + arguments" --> PLAN["Orchestrator<br/>max 3 steps, one tool each"]
    PLAN --> CHECK{"Registry: known, enabled,<br/>arguments match the schema?"}
    CHECK -- "no" --> AUD
    CHECK -- "yes" --> TIER{"Tier and taint"}
    TIER -- "Tier 3 or 4, or Tier 2 after<br/>reading a document" --> CONF["Needs a Yes: the daemon<br/>refuses (no Tier 3/4 tool exists)"]
    TIER -- "Tier 0, 1, 2" --> WR{"Audit log<br/>writable?"}
    WR -- "no" --> STOP["503, nothing runs"]
    WR -- "yes" --> RUN["Run with a timeout,<br/>speech capped at 600 characters"]
    RUN --> AUD["Audit line: tool, tier, argument digest,<br/>result code, duration"]
    AUD --> SAY["kind: tool<br/>one spoken sentence"]
```

| Tier | Tools today | Confirmation |
|---|---|---|
| 0, read-only | `get_time`, `get_date`, `get_datetime`, `calculate`, `convert_units`, `jarvis_status`, `list_capabilities` | none |
| 1, reversible | `open_application` (allowlist) | none |
| 2, approved folder | `search_approved_folder`, `read_approved_document` (`.txt`, `.md`, at most 200 KB) | none, but a Yes after a document was read |
| 3 and 4 | none exist; the rules are tested with fake tools | Yes by voice or page (3); both (4) |

Details and examples: [`TOOLS.md`](TOOLS.md). The page cannot show this activity yet:
[`ACTIVITY_VIEW_PROPOSAL.md`](ACTIVITY_VIEW_PROPOSAL.md).

## 6. Storage

```mermaid
flowchart TD
    subgraph RAM["Memory only"]
        S["Sessions, transcripts,<br/>voice audio, voice status"]
    end
    subgraph DATA["data/ (0700, files 0600, no symlinks followed)"]
        DB[("jarvis.db<br/>WAL, STRICT tables,<br/>secure_delete, synchronous=FULL")]
        BK["backups/<br/>verified copies, newest 5 kept"]
        AUDIT["audit/audit.jsonl<br/>append-only, digests"]
        TOKEN["voice token<br/>new at every start, removed at stop"]
    end
    S -- "only after Yes" --> W["One worker thread<br/>owns the only connection"]
    MEM["Memories screen<br/>or POST /memories"] -- "secrets refused" --> W
    W --> DB
    DB -- "--backup-db, and before<br/>every schema change" --> BK
    BK -- "--restore-backup (JARVIS stopped,<br/>crash-safe, with a marker file)" --> DB
```

| Table | Holds | Written by |
|---|---|---|
| `conversations` | id, title, times | a saved session; rename |
| `messages` | redacted text, role, model, token counts, a "redacted" flag | a saved session only; deleted with its conversation |
| `memories` | one line of text each, unique | the owner's own action only |
| `schema_migrations` | version, name, checksum | migrations; a wrong checksum stops the start |

- **Delete** removes the rows, overwrites them (`secure_delete`) and then empties the WAL. Older backups still hold
  them until they are pruned or removed by hand.
- `data/` is excluded from Time Machine on the owner's Mac since 2026-12-11 (`DECISIONS.md`, Run 8 item 8). Snapshots made
  before that are not changed.
