# Live microphone evaluation (plan §6 Phase 1b): guided script for the Product Owner

**Status: prepared in Runs 4–5, never run.** JARVIS has never opened a microphone. D7 approves the evaluation in
principle, but the engineer may not install the microphone library, open a device or trigger the macOS prompt:
you run every step below yourself, at the Mac. Plan about 90 minutes (60 of them are the unattended false-wake part).

What it keeps: **numbers only.** Frames stay in memory and are discarded after each trial. No audio file, no clip
folder, no transcript (you see only "word errors: 1/6  STT 240 ms"). The optional results file is a small JSON of
counts and timings (owner-only permissions, never overwrites). The harness opens no network connection and does not
talk to the JARVIS backend or Ollama. Code: `voice/live_eval.py`; a dry run with a fake source is tested
(`voice/tests/test_live_eval.py`), the microphone part (`main()`) has never run.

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

## Step 5: permission off, then verify (3 min)
1. **System Settings → Privacy & Security → Microphone → switch Terminal off** (keep it off until daily use is
   approved). Alternative: `tccutil reset Microphone com.apple.Terminal` (macOS asks again next time).
2. Verify: the menu bar shows no orange dot; `JARVIS_VOICE_ALLOW_MICROPHONE=1 voice/live_setup.sh --check` still
   passes but a new `--live-eval` would get silence (or a new prompt after `tccutil reset`).
3. Optional, back to the default environment: `voice/live_setup.sh --remove` (uninstalls sounddevice, cffi,
   pycparser). The voice static test then again requires that no microphone library is installed.
4. Nothing else to clean up: no audio or transcripts were written. Only the JSON you asked for exists.

## Not covered here
The always-on daemon (`voice/run_voice.sh` with no option) still refuses to start live: the live loop with
`MicSource` and a speaker output are not wired yet and need their own approved step after these results.
