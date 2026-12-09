# JARVIS tools (agent orchestration)

Status: Run 4 (branch `voice`). Code: `backend/agent/`. Specification: plan §4.4–§4.6
(`deliverables/JARVIS_VOICE_PLAN.md`). **In Run 4 the agent is a tested library and is not reachable over HTTP yet**:
a route would need another approved include line in `backend/main.py` (exception E2 covered only `/voice/*`).
Nothing here changes `POST /chat` or `POST /chat/stream`.

## 1. How a request is handled
1. **Rules first** (`router.py`, deterministic, no LLM). Whole-utterance matches only, after removing a leading
   "hey JARVIS"/"JARVIS," and a trailing "please"/punctuation.
   - **Control words win over everything**: the same phrase sets as the voice daemon (`voice/commands.py`; a test
     keeps them identical): stop listening/mute → `stop_listening`; stop/cancel/never mind/be quiet → `stop_speaking`;
     goodbye/end conversation/save this conversation → `end_conversation`; "remember …" → `remember_refused`
     (memories are never created by voice).
   - Fixed tool intents (time, date, status, capabilities; M5 adds open/search/read).
   - Anything else is an ordinary chat turn.
2. **Small-LLM routing second — OFF by default** (`JARVIS_AGENT_LLM_ROUTING=true` to enable; `llm_router.py`).
   qwen3:4b answers JSON constrained to `{"intent": "chat"|"tool", "tool": <enabled tool>, "args": {...}}`
   (`format` schema, thinking off, temperature 0, loopback, no proxies). Invalid JSON, an unknown or disabled tool, or
   any error → ordinary chat. The model only proposes; the registry validates. It can never choose a control action.
3. **Plan and run** (`orchestrator.py`): at most **3 steps** per request (a longer plan is refused before anything
   runs), 1 tool per step, a failed step ends the plan, no escalation during recovery.

## 2. Tiers and confirmation
| Tier | Meaning | Confirmation |
|---|---|---|
| 0 | read-only, no side effects | none |
| 1 | low-risk, reversible (open an allowlisted app) | none (spoken acknowledgement) |
| 2 | approved-folder search and read | none; reading a document is announced |
| 3 | modifying, reversible-ish | spoken Yes **or** UI click (10 s, default No) |
| 4 | destructive or sensitive | spoken Yes **and** UI click, every time |
| X | forbidden (shell, arbitrary files, keystrokes, system settings, …) | cannot be registered |

A confirmation is one-shot and expires after 10 s (expiry = No). The spoken Yes is judged by the voice daemon's
allowlist (§4.3). **Taint:** after a step has read a document, every later Tier ≥2 step in the request needs
confirmation and Tier ≥3 is refused (`tainted_plan`). Run 4 registers no Tier 3/4 tools; the rules are tested with
test-only tools.

## 3. Registry rules (`registry.py`, `schema.py`)
- Only tools registered in code exist; the enabled set may be narrowed by the agent config file.
- Unknown tool → `unknown_tool`; disabled → `tool_not_enabled`; arguments must match the schema exactly
  (`additionalProperties: false`, enums, length limits, patterns; no type coercion) → else `invalid_arguments`.
- Timeout per tool (≤ 30 s), spoken output capped at 600 characters, exceptions reduced to `tool_error` (type logged,
  never the message). Spoken refusals are generic.

## 4. Audit log (`audit.py`)
One JSON line per call, refused or not, in `<database folder>/audit/audit.jsonl` (folder 0700, file 0600, opened
append-only, never following symlinks): `t` (UTC), `request_id`, `tool`, `tier`, `args_digest` (SHA-256 of the
canonical JSON arguments — never the arguments), `result_code`, `duration_ms`, `confirmed_by` (`none`, `voice`, `ui`,
`voice+ui`). Tier ≥3 lines may add a short, redacted action summary. No transcripts, document text, audio or secrets.

## 5. Configuration
- `JARVIS_AGENT_LLM_ROUTING` (default `false`).
- `JARVIS_AGENT_CONFIG_FILE` (optional, absolute path to a `.json` file; regular, owner-only 0600/0400, ≤ 64 KB, no
  symlink, unknown keys refused): `{"enabled_tools": [...], "approved_roots": [...], "apps": [...]}`.
  Without a file: all built-in Tier 0–2 tools, **no approved roots** (folder tools refuse until configured), the
  default app allowlist.

## 6. Tools
<!-- tools-table: kept in step with the registry by tests/test_agent_docs.py -->
| Tool | Tier | Parameters | Side effects | Permission |
|---|---|---|---|---|
| `get_time` | 0 | none | none (read-only) | none |
| `get_date` | 0 | none | none (read-only) | none |
| `jarvis_status` | 0 | none | none (read-only) | none |
| `list_capabilities` | 0 | none | none (read-only) | none |

## 7. Scripted intents
`tests/test_agent.py` holds the scripted Tier 0 set (57 phrasings of time, date, status and capabilities, plus 16
ordinary requests that must stay chat and 8 control phrases). Acceptance: 100% routed correctly (MEASURED: 57/57).

## 8. Adding a tool
Write an async `func(args, ctx) -> ToolResult`, register a `ToolSpec` (name, description, parameters schema, tier,
side effects, permission, timeout) in code, add it to the table above, and add routing rules and tests (valid and
invalid arguments, refusal, audit). Tier 3+ tools also need a Product Owner decision and, for Apple Events, a TCC step.
