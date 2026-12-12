# JARVIS: a 3-minute demo

*Run 8 (2026-12-12), updated in Run 9. It uses only features that are covered by tests or were run with the real
models. The voice part runs on audio **files**, because that is repeatable. The owner has also used JARVIS live once
(push-to-talk, headphones); that session gave no measurements.*

## Before you start (about 5 minutes, off camera)

Needs: Ollama running with `qwen3:4b-instruct-2507-q4_K_M` and `llama3.2:3b`, and the voice environment and models
([`VOICE.md`](VOICE.md)). Run everything from the project folder.

```bash
cd frontend && npm ci --ignore-scripts && npm run build && cd ..   # once
mkdir -m 700 ~/jarvis-demo-data                                    # an empty database for the demo, not your own
```

Terminal 1, the server (leave it running):

```bash
JARVIS_DB_PATH=~/jarvis-demo-data/jarvis.db \
JARVIS_PRIMARY_MODEL=qwen3:4b-instruct-2507-q4_K_M \
JARVIS_STREAM_PASSTHROUGH_MODELS=qwen3:4b-instruct-2507-q4_K_M ./run.sh
```

Open <http://127.0.0.1:8001/app/>. Send one "hello" so that the model is loaded, then **Finish chat** and **No**.
In terminal 2, type the voice command of the 2:00 scene, but do not run it yet.

## Storyboard

| Time | On screen | Do | Say |
|---|---|---|---|
| 0:00–0:20 | Web page, status panel | Nothing | "This is JARVIS, a personal assistant that runs completely on my Mac. The model, the data and the voice are all local. It listens on 127.0.0.1 only." |
| 0:20–0:55 | Chat | Type: *Explain in five sentences why the sky is blue.* Let it stream, then press **Stop** in the middle | "The reply streams as the model writes it. Stop cancels the work on the server too. A stopped reply is not added to the chat and is never saved." |
| 0:55–1:20 | Chat | Type: *Give me two tips for a job interview.* When it is done, press **Finish chat** | "Nothing is stored unless I say yes. No is the default, and Enter or Escape means No." |
| 1:20–1:40 | Save dialog, then the list on the left | Choose **Yes — save it on this computer**, then **Confirm**. Open the saved chat | "Secrets are redacted before a message is even kept in memory. I can delete this, and it is overwritten in the database file." |
| 1:40–2:00 | **Memories** | Add: *I prefer metric units.* | "JARVIS never decides by itself to remember something. Only I can add a memory here." |
| 2:00–2:40 | Terminal 2 | Run the voice demo (below) | "This is the voice pipeline on audio files: wake word, speech detection, speech to text, the model, text to speech. At the end it asks to save, hears silence, and takes that as No." |
| 2:40–3:00 | Terminal 2 | Run the tool check (below) | "Voice requests can use a few small tools. The list is fixed in code, there is no shell, and every call is audited without its content." |

### The 2:00 scene: the voice pipeline on files

```bash
voice/run_voice.sh --demo --model qwen3:4b-instruct-2507-q4_K_M --passthrough
```

It prints the words it heard, the sentences it would speak, the states it went through and the time from the end of speech
to the first audio. Nothing is played aloud and nothing is saved. It first waits until Ollama is idle, so leave a
pause after the chat: Ollama keeps a model loaded for some minutes. To start at once, run `ollama stop
qwen3:4b-instruct-2507-q4_K_M` first.

### The 2:40 scene: the tools

```bash
.venv/bin/python -m backend.agent.selfcheck --config ~/Desktop/JARVIS-Development/jarvis-config/agent.json
```

It searches and reads a file in the approved folder, shows that `..`, absolute paths, hidden files and other folders are
refused, and ends with `ALL PASSED`.

## If something goes wrong
- No model or no Ollama: open <http://127.0.0.1:8001/app/?mock=1>. Demo mode has canned replies and stores nothing. Say
  that it is demo mode.
- The voice demo prints `SKIPPED`: Ollama is busy or the model is missing. Show the states table in
  [`ARCHITECTURE.md`](ARCHITECTURE.md) §2 instead.

## Afterwards
Press Ctrl+C in terminal 1. Delete the demo database with `rm -r ~/jarvis-demo-data` when you no longer want it.

## Do not say
- That it works in a noisy room or from across the room, or any accuracy for a human voice. Only synthetic speech was
  measured.
- That every live feature is proven. The owner ran two live sessions, with push-to-talk: spoken replies, opening Safari, barge-in with
  Return, the Stop keys and saving by voice worked. Speakers mode, the wake word and interrupting by voice have not been checked live
  ([`../voice/LIVE_EVAL.md`](../voice/LIVE_EVAL.md)).
- A speed without its condition. On this Mac, with this model loaded, the first complete sentence of a voice-mode reply
  arrived 0.77 s after the question was sent (median of 18 turns; speech recognition and synthesis not included).
