"""JARVIS voice daemon (plan: deliverables/JARVIS_VOICE_PLAN.md; docs/VOICE.md).

A separate local process with its own virtual environment. It is a plain HTTP
client of the JARVIS backend on loopback. Rules that hold for every module:

* No audio is ever written to disk or sent anywhere. Buffers are bounded and
  in memory only; they are cleared when an utterance ends, on Stop and on mute.
* Nothing here imports a microphone library at import time. ``MicSource``
  imports its library lazily and refuses to open unless explicitly enabled.
* The daemon opens no listening socket; its only network peer is the JARVIS
  backend on a loopback address.
* Logs carry states, timings, counts and codes only, never transcripts, reply
  text, audio, session ids or document text.

Importing this package has no side effects; heavy engines load lazily.
"""
