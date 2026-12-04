"""Report-only ACL check (design §5.5): parsing, safe subprocess use, never changes ACLs."""
import subprocess
import sys
from pathlib import Path

import pytest

from backend.storage import acl
from backend.storage.acl import AclResult, check_acls, exit_code, parse_ls_output
from p1_support import real_dir

NO_ACL = "drwx------  3 me  staff  96 24 Nov 10:00 data\n"
XATTR_ONLY = "-rw-------@ 1 me  staff  0 24 Nov 10:00 jarvis.db\n"
WITH_ACL = ("drwx------+ 3 me  staff  96 24 Nov 10:00 data\n"
            " 0: group:everyone deny delete\n")
WITH_INHERIT = ("drwx------+ 3 me  staff  96 24 Nov 10:00 data\n"
                " 0: user:other allow list,add_file,file_inherit,directory_inherit\n"
                " 1: group:everyone deny delete\n")


@pytest.mark.parametrize("out,expected", [
    (NO_ACL, AclResult("x", "none")),
    (XATTR_ONLY, AclResult("x", "none")),
    (WITH_ACL, AclResult("x", "present", entries=1, inherit=False)),
    (WITH_INHERIT, AclResult("x", "present", entries=2, inherit=True)),
])
def test_parse(out, expected):
    assert parse_ls_output("x", 0, out) == expected


@pytest.mark.parametrize("out", ["", "garbage line\n", "total 0\n"])
def test_unrecognised_is_unknown(out):
    assert parse_ls_output("x", 0, out).status == "unknown"


@pytest.mark.parametrize("out,entries", [
    ("drwx------@ 3 me staff 96 d\n 0: user:x allow read\n", 1),   # xattrs + ACL: ls shows "@"
    ("drwx------ 3 me staff 96 d\n 0: user:x allow read\n", 1),
    ("drwx------+ 3 me staff 96 d\n", 0),
])
def test_entries_or_plus_mean_present(out, entries):
    r = parse_ls_output("x", 0, out)
    assert r.status == "present" and r.entries == entries


def test_nonzero_exit_is_unknown():
    r = parse_ls_output("x", 1, "")
    assert r.status == "unknown" and "status 1" in r.reason


def test_subprocess_invocation_is_safe():
    calls = []

    def runner(args, **kw):
        calls.append((args, kw))
        return subprocess.CompletedProcess(args, 0, NO_ACL, "")

    res = check_acls("/some/dir", ["-weird name.db", "jarvis.db"], runner=runner)
    assert [r.status for r in res] == ["none", "none"]
    for args, kw in calls:
        assert args[:3] == ["/bin/ls", "-lde", "--"]      # absolute ls, options end before names
        assert kw["env"] == {} and kw["cwd"] == "/some/dir" and kw["timeout"] == 5
        assert "shell" not in kw
    assert calls[0][0][3] == "-weird name.db"


def test_timeout_and_oserror_are_unknown():
    def timeout(args, **kw):
        raise subprocess.TimeoutExpired(args, 5)

    def missing(args, **kw):
        raise FileNotFoundError("ls")
    assert check_acls("/d", ["a"], runner=timeout)[0].reason == "timeout"
    assert check_acls("/d", ["a"], runner=missing)[0].status == "unknown"


def test_exit_codes():
    assert exit_code([AclResult("a", "none")]) == 0
    assert exit_code([AclResult("a", "none"), AclResult("b", "unknown")]) == 5
    assert exit_code([AclResult("a", "unknown"), AclResult("b", "present", 1)]) == 4


def test_module_never_modifies_acls():
    src = Path(acl.__file__).read_text()
    assert "chmod" not in src and "+a" not in src.replace("[+@ .]", "")


@pytest.mark.skipif(sys.platform != "darwin", reason="macOS ACLs")
def test_real_acl_detected_on_test_folder(tmp_path):
    base = real_dir(tmp_path)
    plain = base / "plain"
    tagged = base / "tagged"
    plain.mkdir(mode=0o700)
    tagged.mkdir(mode=0o700)
    # Test-only folder; JARVIS itself never changes ACLs.
    subprocess.run(["/bin/chmod", "+a", "everyone allow list,file_inherit,directory_inherit",
                    str(tagged)], check=True)
    res = {r.name: r for r in check_acls(str(base), ["plain", "tagged"])}
    assert res["plain"].status == "none"
    assert res["tagged"].status == "present" and res["tagged"].inherit
    assert exit_code(list(res.values())) == 4
