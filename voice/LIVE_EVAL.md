# Live voice session (plan §6 Phase 1b + the live loop): guided script for the Product Owner

**Status: run by the Product Owner on 2026-12-12, about 16:10–17:00 IST (OWNER-REPORTED).** Owner-run live session,
push-to-talk, headphones, spoken replies worked, owner judged it good; no per-item results or timing recorded.
- **Setup:** `voice/run_stack.sh --echo headphones` in Terminal.app on the MacBook Air, default input and output devices,
  `qwen3:4b-instruct-2507-q4_K_M`.
- **Reported:** the microphone and the speaker worked, JARVIS answered spoken questions by voice, and the owner said it
  is "doing great".
- **Not reported:** which items of the Step 5 table were tried, the delay to the first spoken word, and any result of
  Part A.

**Second session, evening of 2026-12-12 (OWNER-REPORTED).** The owner went through seven steps and reported "all 7 worked":
1. the time and sums asked by voice; 2. stop speaking with the `x` key; 3. barge-in by pressing Return while JARVIS speaks;
4. stop listening by key and by voice; 5. "open Safari"; 6. "goodbye JARVIS", answered with "yes, save it", and the saved
confirmation; 7. quit with `q`. No timings were recorded, and the set-up was not reported.
- **One defect was found.** "Open Spotify" was answered with "I can't open apps", and "you just opened Safari" with "I have no
  permission to open apps". Run 10 fixed the cause (`docs/TOOLS.md` §6.1); **the fix has not been tried live yet**: say "open
  Spotify" and "open Photoshop" (Step 5, rows h and i).
- **Still untested live:** the wake word, false wakes, speakers mode, interrupting by voice instead of with Return, the Stop
  button in the web page, and every measurement of Part A. They are tested with fake devices and synthetic audio only.

The engineer may not install the audio library, open a device or trigger the macOS prompt: you run every step below
yourself, at the Mac. The session has two parts:

- **Part A, measurements** (Steps 0–4, about 90 minutes, 60 of them unattended): wake word, false wakes and
  speech-to-text accuracy, with numbers only.
- **Part B, the whole live loop** (Step 5, about 20 minutes, added in Run 6): talk to JARVIS through the microphone
  and hear the answers. That covers push-to-talk, the optional wake word, streamed spoken replies, barge-in, every
  form of Stop, the save question, headphones versus speakers, and a clean shutdown.
- **Step 6** turns the permission off again.

Use a repository copy with the Run 10 code: the owner's agent config now lists apps that older copies do not know. Part B is **one command**,
`voice/run_stack.sh`.

What it keeps: **numbers only.** Frames stay in memory and are discarded after each trial. No audio file, no clip
folder, no transcript (you see only "word errors: 1/6  STT 240 ms"). The optional results file is a small JSON of
counts and timings (owner-only permissions, never overwrites). The harness opens no network connection and does not
talk to the JARVIS backend or Ollama. Code: `voice/live_eval.py`; a dry run with a fake source is tested
(`voice/tests/test_live_eval.py`), no result of its
microphone part (`main()`) has been reported.

## Step 0: prepare (5 min)
1. Close apps that use the microphone (calls, dictation, voice memos).
2. Choose the setup and note it, because it changes the false-wake number:
   - **Headphones** (recommended, D6): the room part hears only the room.
   - **Speakers**: allowed; TV/music from the Mac's own speakers is a harder test. Use `--setup speakers`.
3. Open **Terminal.app** (macOS grants the permission to the app you run it from).

## Step 1: install the microphone library (2 min, once)
```bash
cd ~/Desktop/JARVIS-Development/jarvis-mvp
JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/live_setup.sh
```
- It asks you to type `YES`, then installs exactly `voice/requirements-voice-live.txt` into voice-env:
  `sounddevice` 0.5.6 (with PortAudio inside its wheel), `cffi`, `pycparser`, binary wheels, SHA-256 pinned, no cache.
  `numpy` is the version already installed.
- It then lists the default input device (listing does **not** open it, so there's no prompt yet) and runs the voice tests.
  Tests never open a device: microphone libraries stay blocked inside tests.
- No sudo, no Homebrew, nothing outside voice-env.

## Step 2: turn the permission on (1 min)
Nothing to click yet. The first time the harness opens the microphone (Step 3), macOS asks
**"Terminal" would like to access the microphone** → click **Allow**. If you click Don't Allow, the harness only
hears silence: fix it in **System Settings → Privacy & Security → Microphone → Terminal**.
While the microphone is open, the **orange dot** shows in the menu bar.

## Step 3: run (≈ 80 min)
```bash
JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/run_voice.sh --live-eval --setup headphones \
    --out ~/Desktop/JARVIS-Development/deliverables/LIVE_EVAL_RESULTS.json
```
It asks for `YES` again, loads the models, then opens the microphone. Ctrl-C at any point closes the microphone
and still prints the partial results.

1. **Wake word (≈ 10 min, 50 trials).** Nine conditions: distance arm's length (~0.5 m) / across the desk (~1.5 m)
   / across the room (~3 m) × noise quiet / music or TV low / music or TV at conversation volume. Each trial: press
   Enter, say "Hey JARVIS" once at a normal voice (4-second window).
2. **False wakes (60 min).** Press Enter, then leave ordinary sound in the room (TV, a call, conversation, music).
   Do **not** say the wake phrase. Shorter: `--room-minutes 20` (1–240).
3. **Commands (≈ 5 min, 30 sentences).** Press Enter, read the sentence shown. The voice-activity detector ends it
   after 0.7 s of silence (10 s max).
   - **Push-to-talk fallback:** if utterances get cut off or never end (noisy room), rerun only this part with a
     fixed window: `... --live-eval --skip-wake --skip-room --push-to-talk 5 --out <new file>`. Each command is then
     the 5 seconds after Enter, without the VAD; the result records `"push_to_talk": true`.

Other options: `--skip-wake`, `--skip-room`, `--skip-commands`.

## Step 4: results
- The table prints on screen; the JSON has the same numbers plus `setup`, `push_to_talk`,
  `"audio_stored": false, "transcripts_stored": false`.
- Targets from the plan: **false wakes ≤ 1 per hour** in your room (you may choose another); wake hit rate per
  condition and STT word error rate decide whether a custom wake model (Phase 6) is needed.
- Give the JSON (or the table) to the engineer: it goes into `deliverables/VOICE_BENCHMARKS.md` as MEASURED (live),
  next to the synthetic Phase 0 numbers.

## Step 5 (Part B, Run 6): the whole live loop (≈ 20 min)
Code: `voice/live.py` (`LiveSession`) and `voice/daemon.py` (`main`), `SpeakerSink` in `voice/audio_io.py`. The whole
loop is tested with fake devices (`voice/tests/test_live_loop.py`, `test_speaker_sink.py`); with real devices
the owner ran it twice, on 2026-12-12 (see Status). Nothing is recorded: audio stays in memory; the backend keeps a conversation only after an explicit yes.

1. **Make sure Ollama is running** (`ollama serve` in another tab if it is not) and nothing old is running on port
   8001 (an older JARVIS: Ctrl-C in its terminal).
2. **Check first, without starting anything** (Terminal, in the repository folder):
   ```bash
   voice/run_stack.sh --dry-run
   ```
   It lists each check: Ollama reachable, the reply model installed (default `qwen3:4b-instruct-2507-q4_K_M`, the
   fast non-reasoning model chosen in Run 7; another one with `--model NAME`), the voice models, the agent config,
   the live library from Step 1, ports 8001 and 8000 free, and the permission flag (it reports that one as missing
   until step 3). Fix anything marked `FAIL`.
3. **Start everything with one command** (the Terminal that has the Microphone permission):
   ```bash
   JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/run_stack.sh --echo headphones
   ```
   It starts the backend on `127.0.0.1:8001` with voice and the agent switched on and the chosen model, waits until
   it answers, prints the web address and the keys, then starts the live daemon in the same window. The daemon asks
   for `YES` and starts **muted** (microphone closed). Keys, each followed by Return: Return alone = talk,
   `s` = Stop listening, `x` = stop speaking, `r` = resume, `e` = end the conversation, `q` = quit. When the
   daemon ends (`q` or Ctrl-C), the script stops the backend it started (only that one, by its process number).
   Optional: open `http://127.0.0.1:8001/app/` (after `cd frontend && npm run build`): the Voice panel shows the
   daemon's state and has **Stop listening** and **Resume listening**.
   - Two separate tabs still work if you prefer them (as in Run 6): tab 1
     `JARVIS_VOICE_ENABLED=true JARVIS_AGENT_CONFIG_FILE=$HOME/Desktop/JARVIS-Development/jarvis-config/agent.json JARVIS_PRIMARY_MODEL=qwen3:4b-instruct-2507-q4_K_M ./run.sh`,
     tab 2 `JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/run_voice.sh --live --echo headphones`.
4. **Check each item, and note what you hear and see (no recording):**
   | # | Do | Expect |
   |---|---|---|
   | a | `r` (or **Resume listening** in the page) | orange microphone dot on; the page shows `standby` |
   | b | Return, then ask "What is the capital of Australia?" | the chime, then **only the answer**, short and plain (Run 7: voice sessions ask for one to three speakable sentences). Note the delay from the end of your question to the first spoken word (Run 7 estimate for the default model: see `docs/VOICE.md` §10) |
   | c | ask a follow-up within 8 s, without a key | an answer; then the follow-up window closes |
   | d | ask for a long answer, press `x` while it plays | silence at once; JARVIS listens again only after Return |
   | e | Return while it is speaking | it stops and listens (barge-in by push-to-talk) |
   | f | `s`, then `r`, then the page's **Stop listening**, then `r`, then Return and say "stop listening" | each time: the orange dot goes off, the page shows `muted`; only `r` or the page resumes, never your voice |
   | g | Return, "goodbye JARVIS", answer "yes, save it" | "Saved."; the conversation is in the page's saved list. Silence or "no" saves nothing |
   | h | Return, "open Safari", then "open Spotify" if your agent config lists it | the app opens, and JARVIS says "Opening …". Then say "you just opened Safari": JARVIS must not deny it |
   | i | Return, "open Photoshop" | "I can only open …" with the list from your agent config; nothing opens |
   | j | `q` (or Ctrl-C) | "Stopped."; the orange dot is off; an unsaved conversation is discarded |
5. **Optional: the wake word.** Restart (`q`, then the same `voice/run_stack.sh` command) with `--activation both` (Return still works) or `--activation wake_word`,
   then say "Hey JARVIS, what time is it?". A wake only opens a listening window.
6. **Optional: speakers instead of headphones.** Restart (`q`, then `voice/run_stack.sh`) with `--echo speakers`. JARVIS then does not listen while
   it speaks, needs a louder "Hey JARVIS" to interrupt, and ignores the room for a moment after it stops. Check
   that it never answers itself.
7. Tell the engineer what worked and what did not: whether the chime and voice are too loud or quiet, the delay
   to the first word, barge-in, the Stop forms, and any false wakes.

## Step 6: permission off, then verify (3 min)
1. **System Settings → Privacy & Security → Microphone → switch Terminal off** (keep it off until daily use is
   approved). Alternative: `tccutil reset Microphone com.apple.Terminal` (macOS asks again next time).
2. Verify: the menu bar shows no orange dot; `JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/live_setup.sh --check` still
   passes but a new `--live-eval` would get silence (or a new prompt after `tccutil reset`).
3. Optional, back to the default environment: `voice/live_setup.sh --remove` (uninstalls sounddevice, cffi,
   pycparser). The voice static test then again requires that no microphone library is installed.
4. Nothing else to clean up: no audio or transcripts were written. Only the JSON you asked for exists.

## Not covered here
Starting the daemon automatically at login (no LaunchAgent exists), daily always-on use, and Tier 3 actions by voice.
`voice/run_voice.sh` with no option only prints its help.
