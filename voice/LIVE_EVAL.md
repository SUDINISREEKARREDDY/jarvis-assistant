# Live microphone evaluation (plan §6 Phase 1b) — for the Product Owner

**Status: prepared in Run 4, never run.** No microphone has been opened by JARVIS so far. This step needs your
explicit approval (open decision **D7**; the plan recommends "approve, no audio kept") and a macOS permission that only
you can grant. Nothing here happens automatically.

## What it measures, and what it keeps
| Part | What you do | Measured online |
|---|---|---|
| 1. Wake word | say "Hey JARVIS" 50 times: 3 distances × 3 noise levels (5–6 tries each) | detections per condition and overall |
| 2. False wakes | let ordinary room sound play for 60 minutes (TV, talk, music) **without** saying the wake phrase | false wakes per hour (target ≤ 1/h) |
| 3. Speech-to-text | read 30 fixed commands shown on screen | word error rate, STT time per command |

- **No audio is stored.** Frames live in memory only and are discarded after each trial. No recording, no clip folder.
- **No transcript text is kept or shown.** For each command you see only "word errors: 1/6 STT 240 ms".
- The only output is a table of numbers on screen and, if you ask for it, a new JSON file of the same numbers
  (created with owner-only permissions; it refuses to overwrite an existing file).
- The harness does not talk to the JARVIS backend or Ollama, and opens no network connection.
- Code: `voice/live_eval.py` (tested in `voice/tests/test_live_eval.py` with recorded/synthetic sources; the microphone
  part, `main()`, has never been executed).

## Before you start (one time)
1. **Decide D7.** Approving means: the microphone may be opened for this evaluation; no audio is kept.
2. **Microphone library.** The voice environment deliberately contains no microphone library (a Run 4 test checks
   this). Live use needs `sounddevice` (PortAudio binding) installed into
   `~/Desktop/JARVIS-Development/voice-env/` as a binary wheel, pinned with its SHA-256 like every other voice package.
   This is a small, separate engineering change after your approval: it adds the pin to a new
   `voice/requirements-voice-live.txt` and updates the check `test_no_microphone_library_installed_in_voice_env` to
   allow exactly that package. Run 4 did not install or download it.
3. **Headphones** on (decision D6) if you also want to try a conversation afterwards; the evaluation itself plays
   no sound.
4. Close apps that use the microphone (calls, dictation).

## Run it
In **Terminal.app** (the permission is granted to the app you run it from):
```bash
cd ~/Desktop/JARVIS-Development/jarvis-mvp
JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/run_voice.sh --live-eval \
    --out ~/Desktop/JARVIS-Development/deliverables/LIVE_EVAL_RESULTS.json
```
- Without `JARVIS_VOICE_ALLOW_MICROPHONE=1` it refuses and exits. With it, it still asks you to type `YES` before
  the microphone opens.
- Options: `--skip-wake`, `--skip-room`, `--skip-commands`, `--room-minutes N` (1–240; default 60).

## The macOS Microphone permission
- The first time the microphone opens, macOS shows **"Terminal" would like to access the microphone**. Click
  **Allow**. (If you click Don't Allow, the harness gets silence; fix it in the settings below.)
- While the microphone is open, macOS shows the **orange microphone dot** in the menu bar (and Control Centre names
  Terminal). It disappears when the harness ends or you press **Ctrl-C** (the microphone is closed in a `finally`
  block, and partial results are still printed).
- Check or change it later: **System Settings → Privacy & Security → Microphone → Terminal**.

## How to revoke the permission afterwards
- **System Settings → Privacy & Security → Microphone → switch Terminal off.** (Recommended after the evaluation,
  until the daemon is approved for daily use.)
- Or, from Terminal: `tccutil reset Microphone com.apple.Terminal` (forgets the decision; macOS asks again next time).
- Optional: remove the microphone library again:
  `~/Desktop/JARVIS-Development/voice-env/bin/python -m pip uninstall sounddevice`.

## The protocol in detail
1. **Wake word (≈ 10 minutes).** Nine conditions: distances "arm's length (~0.5 m)", "across the desk (~1.5 m)",
   "across the room (~3 m)" × noise "quiet room", "music or TV at low volume", "music or TV at conversation volume".
   For each trial press Enter, then say "Hey JARVIS" once at a normal voice; each trial is a 4-second window.
2. **False wakes (60 minutes by default).** Press Enter, then leave ordinary sound in the room: TV, a video call,
   conversation, music. Do not say the wake phrase. Wake events are counted with a 2-second refractory period.
3. **Commands (≈ 5 minutes).** For each of the 30 sentences press Enter and read it aloud; the voice-activity detector
   ends the utterance after 0.7 s of silence (10 s maximum). Word errors are counted against the shown sentence.

## After the run
- Send the JSON (numbers only) or the printed table to the engineer; it goes into `deliverables/VOICE_BENCHMARKS.md`
  as **MEASURED (live)**, next to the synthetic Phase 0 numbers.
- Acceptance targets from the plan: false wakes ≤ 1 per hour in your room (you may set a different target); wake and
  STT numbers decide whether a custom wake model (Phase 6) is needed.
- Revoke the permission (above) unless you are moving straight on to approved daily use.
- Nothing to clean up: no audio or transcripts were written.
