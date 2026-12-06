"""Single source of truth for P1 size and count limits.

Every limit used by the API, the database schema, the context planner, the
secret scanner and the README comes from here. Changing a value that is
embedded in the database schema (titles, memories, message content, memory
count) requires a new migration; ``tests/test_limits.py`` fails if the schema
and these constants disagree.
"""
from __future__ import annotations

# Conversations and messages
TITLE_MAX_CHARS = 200
AUTO_TITLE_CHARS = 60
CONTENT_MAX_CHARS = 100_000          # stored message limit; also the scanner's input limit

# Explicit memories (never created from chat)
MAX_MEMORIES = 50
MAX_MEMORY_TOKENS = 768              # estimated tokens across all memories
MEMORY_MAX_CHARS = 500

# Secret scanner
MAX_SCAN_CHARS = CONTENT_MAX_CHARS

# Backups (serialize/deserialize keeps whole copies in memory; see README)
DEFAULT_MAX_BACKUP_BYTES = 256 * 2**20
MIN_MAX_BACKUP_BYTES = 16 * 2**20
MAX_MAX_BACKUP_BYTES = 2 * 2**30

# Opt-in chat sessions (docs/P1_SESSION_API.md, decisions D2/D3). Sessions live only in memory.
DEFAULT_MAX_SESSIONS = 20            # JARVIS_MAX_SESSIONS (1-200)
MIN_MAX_SESSIONS = 1
MAX_MAX_SESSIONS = 200
MAX_TURNS_PER_SESSION = 200          # new turns per session; bounds memory
SESSION_ID_RE = r"^[0-9a-f]{32}$"
