# JARVIS

**A voice and chat assistant for macOS that runs entirely on your own Mac.** The language model
([Ollama](https://ollama.com)), speech recognition, the voice and all data are local. There are no cloud APIs, accounts or
telemetry.

You press a key (or say "Hey JARVIS"), ask something, and JARVIS answers aloud while it is still writing the reply. You can also
chat in a web page. By voice it can also do sums, convert units, open a few allowed apps, and search or read text files in one folder you
approve. It forgets every conversation unless you say "yes" to saving it.

Built as a personal project with FastAPI, React and Python audio models, for one person on one Mac (MacBook Air M5, 16 GB).

I built this with the help of an AI coding assistant (Claude Code), which wrote much of the code and tests. I set the goals,
approved the design and safety decisions, and tested it on my Mac.

## What works, and how it was tested

| Feature | State | Evidence |
|---|---|---|
| Web chat with streamed replies and Stop | works | automated tests; live tests with the real models |
| Saving only after a "yes"; secrets removed before saving; backups and restore | works | automated tests |
| Memories you write yourself (add, edit, delete) | works | automated tests |
| Spoken conversation by push-to-talk with headphones | works | **owner-run live session** (2026-12-12): spoken replies worked, owner judged it good; no per-item results or timing recorded |
| Voice pipeline: wake word, speech to text, reply, speech | works on audio files | real models on **synthetic** speech; the live loop with simulated devices |
| "Hey JARVIS" wake word, loudspeaker mode, interrupting by voice, the Stop controls, spoken save question, opening apps by voice | built, **not yet tried live** | automated tests only |
| Tools: time, sums, units, status, four allowed apps, one approved folder | works | automated tests, including refusals |

Test counts, measured 2026-12-12:

| Suite | Passed |
|---|---|
| Backend (no network, no model) | 2027 |
| Voice (includes the real speech models on audio files, which are not in the repository) | 537 |
| Web interface | 87 |

Speech accuracy was measured on **synthetic** voices only: 0.8% of words wrong in quiet and 3–6% with steady noise (10 dB). The wake
word was found in 95% of clean clips and 61–85% of noisy ones (5 dB), and about one in five sound-alike phrases also triggered
it. Real rooms and real voices have not been measured. Details: [`docs/PORTFOLIO_README.md`](docs/PORTFOLIO_README.md).

## Quick start

You need macOS on Apple Silicon, Python 3.11, Node.js (to build the page once) and Ollama. In the project folder:

```bash
# once: about 2.5 GB for the model, plus packages
ollama pull qwen3:4b-instruct-2507-q4_K_M
python3.11 -m venv .venv && .venv/bin/pip install -r requirements.lock
(cd frontend && npm ci --ignore-scripts && npm run build)

# every time
export JARVIS_PRIMARY_MODEL=qwen3:4b-instruct-2507-q4_K_M JARVIS_FALLBACK_MODEL=
export JARVIS_STREAM_PASSTHROUGH_MODELS=$JARVIS_PRIMARY_MODEL
./run.sh
```

Open **http://127.0.0.1:8001/app/**. To look around without a model, add `?mock=1`: canned replies, nothing stored.

**Voice** needs its own Python environment and about 3.1 GB of speech models
([set-up steps](docs/VOICE.md#12-set-up-from-nothing)). After that, one command starts everything:

```bash
JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/run_stack.sh --echo headphones    # --dry-run only checks
```

It asks you to type `YES`, then starts muted. Press `r` to turn listening on, Return to talk, `s` to stop listening and `q` to quit
(each followed by Return).

## How it fits together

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
        OLL["ollama_service<br/>streaming, fallback,<br/>reasoning hold-back,<br/>pass-through list"]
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

A normal question goes from speech to text, to the model, and back to speech one sentence at a time. A request that matches a
fixed rule ("what is 12 times 15") goes to a tool instead and never reaches the model. More diagrams:
[`docs/ARCHITECTURE.md`](docs/ARCHITECTURE.md).

## Safety model

- **Loopback only.** JARVIS listens on `127.0.0.1` and talks only to an Ollama on the same Mac. Other web pages cannot use it.
- **Nothing is saved without a "yes".** Silence, a timeout or a crash means No. Audio is never stored.
- **The microphone is visible and stoppable.** It is off until you allow it, the page shows when it is open, and Stop works by key, in
  the page or by saying "stop listening". Only a key or the page turns it back on.
- **Allowlisted tools only.** Ten fixed tools; no shell and no AppleScript. Every call is logged without its content.
- **Risk tiers.** Reading the time needs no permission. After a request has read a document, any further folder step in it
  needs a "yes". Nothing riskier than reading an approved folder exists.

Each rule with its code and tests: [`docs/SECURITY_EVIDENCE.md`](docs/SECURITY_EVIDENCE.md). That is a self-check, not an outside
audit.

## Limits and known issues

- One live voice session so far, without measurements (see the table above).
- The default model in `./run.sh`, `qwen3:4b`, thinks before it answers: the first word took 11 seconds (median). The model in the
  quick start does not; its first full sentence took 0.8 seconds (median, measured in the backend, without speech).
- A small local model makes mistakes. Don't rely on its facts.
- Secret detection is pattern-based and can miss a secret. The database relies on FileVault for encryption, and other programs
  running under your macOS account can read it.
- Unsaved chats are lost on a crash or restart, by design. Memory is limited to 50 memories of up to 500 characters each, about
  768 estimated tokens in total.
- The web page is tested in a simulated browser, not systematically in real ones or with a screen reader.
- Not built: timers, a screen that shows tool activity, and starting at login.

## Licence and non-commercial components

JARVIS's own code is under the licence in the file `LICENSE`. If your copy has no such file, no licence has been granted yet. The
models and packages it uses are not included here and have their own licences; a published copy lists them in
`THIRD_PARTY_NOTICES.md`. Two matter most:

- **The "Hey JARVIS" wake-word model is non-commercial** (openWakeWord, CC BY-NC-SA 4.0). Push-to-talk does not load it.
- **The Kokoro voice uses GPL-3.0 software** (`phonemizer`, eSpeak NG), which you install yourself.

Sources and hashes of every model: [`voice/models.md`](voice/models.md).

## Documentation

| For | Read |
|---|---|
| Daily use | [User guide](docs/USER_GUIDE.md) · [3-minute demo](docs/DEMO_SCRIPT.md) |
| Settings, backups, privacy, security controls | [Reference](docs/REFERENCE.md) · [Restore and recovery](docs/S5_RESTORE_AND_RECOVERY.md) |
| Voice and tools | [Voice](docs/VOICE.md) · [Tools](docs/TOOLS.md) · [Live session guide](voice/LIVE_EVAL.md) |
| How and why it was built | [Portfolio overview](docs/PORTFOLIO_README.md) · [Architecture](docs/ARCHITECTURE.md) · [Decisions](docs/DECISIONS.md) · [Original design](docs/P1_APPROVED_DESIGN.md) |
| Development | [HTTP API](docs/P1_API.md) · [Web interface](docs/FRONTEND.md) |

Configuration: every `JARVIS_*` setting is in the [reference](docs/REFERENCE.md#configuration). Run the tests with:

```bash
.venv/bin/python -m pytest -m "not integration"    # backend
(cd frontend && npm test)                          # web interface
```
