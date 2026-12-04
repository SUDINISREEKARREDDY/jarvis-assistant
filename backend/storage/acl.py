"""Report-only macOS ACL check for JARVIS data (design §5.5).

Python's standard library cannot read ACLs, so this runs ``/bin/ls -lde`` on
each target: absolute path, argument list (no shell), empty environment,
names passed after ``--`` relative to an already-checked directory, 5 second
timeout. JARVIS never changes ACLs. Only ``--check-db`` uses this module; the
server never starts subprocesses.
"""
from __future__ import annotations

import re
import subprocess
from dataclasses import dataclass
from typing import Callable, List, Sequence

LS = "/bin/ls"
_ENTRY_RE = re.compile(r"^ \d+: ")
_MODE_RE = re.compile(r"^[-dlbcps][-rwxsStT]{9}[+@ .]?$")


@dataclass(frozen=True)
class AclResult:
    name: str
    status: str            # "none" | "present" | "unknown"
    entries: int = 0
    inherit: bool = False
    reason: str = ""


def parse_ls_output(name: str, returncode: int, stdout: str) -> AclResult:
    if returncode != 0:
        return AclResult(name, "unknown", reason=f"ls exited with status {returncode}")
    lines = stdout.splitlines()
    if not lines:
        return AclResult(name, "unknown", reason="no output")
    fields = lines[0].split()
    if not fields or not _MODE_RE.match(fields[0]):
        return AclResult(name, "unknown", reason="unrecognised output")
    mode = fields[0]
    # The numbered entry lines are authoritative: when an object has both extended
    # attributes and an ACL, macOS ls shows "@" (not "+") in the mode column.
    entries = [ln for ln in lines[1:] if _ENTRY_RE.match(ln)]
    has_plus = len(mode) == 11 and mode[10] == "+"
    if not has_plus and not entries:
        return AclResult(name, "none")
    inherit = any("file_inherit" in ln or "directory_inherit" in ln for ln in entries)
    return AclResult(name, "present", entries=len(entries), inherit=inherit)


Runner = Callable[..., "subprocess.CompletedProcess[str]"]


def check_acls(directory: str, names: Sequence[str], runner: Runner = subprocess.run) -> List[AclResult]:
    results = []
    for name in names:
        try:
            done = runner([LS, "-lde", "--", name], cwd=directory, env={}, timeout=5,
                          capture_output=True, text=True, check=False)
        except subprocess.TimeoutExpired:
            results.append(AclResult(name, "unknown", reason="timeout"))
            continue
        except OSError as e:
            results.append(AclResult(name, "unknown", reason=type(e).__name__))
            continue
        results.append(parse_ls_output(name, done.returncode, done.stdout))
    return results


def exit_code(results: Sequence[AclResult]) -> int:
    """0 = no ACLs, 4 = an ACL is present, 5 = undetermined (and none present)."""
    if any(r.status == "present" for r in results):
        return 4
    if any(r.status == "unknown" for r in results):
        return 5
    return 0
