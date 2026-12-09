"""Agent orchestration (Run 4, M4/M5; plan §4.4–§4.6).

Rules-first intent routing, a tool registry (the only executor), an append-only audit log, and the tools.
Run 4 delivers this as a library: it is NOT reachable over HTTP yet (a route would need another approved
include line in backend/main.py). Nothing here changes /chat or /chat/stream.
"""
