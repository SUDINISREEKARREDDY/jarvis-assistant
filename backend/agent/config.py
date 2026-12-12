"""The agent's local config file (plan §4.5): which tools are enabled, the approved roots, the app allowlist.

JSON, optional. It must be a regular file (no symlink), owned by the user, not writable or readable by
group/others (0600 or 0400), at most 64 KB. Unknown keys are refused. Without a file: the built-in tools of
Tier 0–2 are enabled, the approved roots are EMPTY (folder tools refuse until roots are configured), and the
app allowlist is the plan's default.

``custom_apps`` (optional) adds apps the code does not know, as ``{"name": "bundle id"}``. The shape is checked here; which
names and ids are allowed is checked in ``tools_mac.validate_custom_apps``.
"""
from __future__ import annotations

import json
import os
import stat
from dataclasses import dataclass
from typing import Optional, Tuple

DEFAULT_APPS = ("Safari", "Notes", "Calendar", "Visual Studio Code")
MAX_CONFIG_BYTES = 65536
_KEYS = {"enabled_tools", "approved_roots", "apps", "custom_apps"}


class AgentConfigError(ValueError):
    pass


@dataclass(frozen=True)
class AgentConfig:
    enabled_tools: Optional[Tuple[str, ...]] = None          # None = every registered tool of Tier 0-2
    approved_roots: Tuple[str, ...] = ()
    apps: Tuple[str, ...] = DEFAULT_APPS
    custom_apps: Tuple[Tuple[str, str], ...] = ()             # (name, bundle id), allowed as soon as they are listed


def load_agent_config(path: Optional[str]) -> AgentConfig:
    if path is None:
        return AgentConfig()
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    except OSError as e:
        raise AgentConfigError(f"agent config file cannot be opened ({type(e).__name__})") from None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode) or st.st_uid != os.getuid() or stat.S_IMODE(st.st_mode) & 0o077:
            raise AgentConfigError("agent config file must be a regular owner-only file (0600)")
        if st.st_size > MAX_CONFIG_BYTES:
            raise AgentConfigError("agent config file is too large")
        raw = os.read(fd, MAX_CONFIG_BYTES + 1)
    finally:
        os.close(fd)
    try:
        data = json.loads(raw)
    except ValueError:
        raise AgentConfigError("agent config file is not valid JSON") from None
    if not isinstance(data, dict) or set(data) - _KEYS:
        raise AgentConfigError("agent config file has unknown keys")

    def strings(key, default):
        v = data.get(key, default)
        if v is None and key == "enabled_tools":
            return None
        if not isinstance(v, (list, tuple)) or not all(isinstance(x, str) and 0 < len(x) <= 200 for x in v):
            raise AgentConfigError(f"{key} must be a list of strings")
        return tuple(v)

    custom = data.get("custom_apps", {})
    if not isinstance(custom, dict) or not all(isinstance(v, str) for v in custom.values()):
        raise AgentConfigError("custom_apps must map app names to bundle ids")

    return AgentConfig(enabled_tools=strings("enabled_tools", None), approved_roots=strings("approved_roots", ()),
                       apps=strings("apps", DEFAULT_APPS), custom_apps=tuple(custom.items()))
