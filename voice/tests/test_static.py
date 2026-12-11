"""Static safety checks over the daemon's source (plan §4.7, §6 Phase 1 security checks).

* no microphone/input library is imported at import time (AST + a fresh interpreter), and none is installed;
* no audio writer in the daemon (``wave`` write mode, ``soundfile``, ``.tofile``, binary file writes …);
* no listening socket / server and no non-loopback network client;
* logging never formats transcript, reply, audio or session-id values;
* no shell execution (``shell=True``, ``os.system``, ``os.popen``) and no AppleScript.
"""
from __future__ import annotations

import ast
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import BLOCKED_INPUT_LIBS, VOICE

# Development tools that are NOT part of the daemon (never imported by it): may write demo output.
DEV_ONLY = {"demo_file_conversation.py"}
INPUT_LIBS = set(BLOCKED_INPUT_LIBS) | {"pyobjc", "objc", "AppKit", "Quartz"}


def daemon_files():
    files = [p for p in VOICE.rglob("*.py") if "tests" not in p.parts and p.name not in DEV_ONLY]
    assert len(files) >= 8
    return sorted(files)


def all_voice_modules():
    mods = []
    for p in daemon_files():
        rel = p.relative_to(VOICE.parent).with_suffix("")
        mods.append(".".join(rel.parts).removesuffix(".__init__"))
    return mods


def _tree(p: Path) -> ast.AST:
    return ast.parse(p.read_text(), filename=str(p))


# ------------------------------------------------------------------ microphone / input libraries
def test_no_input_library_imported_at_module_level():
    bad = []
    for p in daemon_files():
        for node in _tree(p).body:                         # module level only
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            bad += [f"{p.name}: {n}" for n in names if n.split(".")[0] in INPUT_LIBS]
    assert bad == []


def test_no_input_library_imported_anywhere_except_micsource_lazily():
    """Only MicSource.open() may load an input library, and only through importlib with its constant."""
    for p in daemon_files():
        for node in ast.walk(_tree(p)):
            if isinstance(node, (ast.Import, ast.ImportFrom)):
                names = [a.name for a in node.names] if isinstance(node, ast.Import) else [node.module or ""]
                assert not any(n.split(".")[0] in INPUT_LIBS for n in names), p.name
    src = (VOICE / "audio_io.py").read_text()
    assert src.count("importlib.import_module(self.LIBRARY)") == 1
    assert sum(f.read_text().count("import_module(") for f in daemon_files()) == 1


def test_importing_every_voice_module_loads_no_input_library():
    code = ("import sys, importlib\n"
            f"mods = {all_voice_modules()!r}\n"
            "for m in mods: importlib.import_module(m)\n"
            f"bad = [m for m in sys.modules if m.split('.')[0] in {sorted(INPUT_LIBS)!r}]\n"
            "import json; print(json.dumps({'n': len(mods), 'bad': bad}))\n")
    out = subprocess.run([sys.executable, "-s", "-c", code], cwd=VOICE.parent, capture_output=True, text=True,
                         timeout=300)
    assert out.returncode == 0, out.stderr[-2000:]
    res = json.loads(out.stdout.strip().splitlines()[-1])
    assert res["bad"] == [] and res["n"] >= 8


def test_no_microphone_library_installed_in_voice_env():
    """The DEFAULT voice-env has no input library at all. Run 5: the Product Owner's live session may add exactly
    the pinned ``sounddevice`` (voice/live_setup.sh, which writes ``<venv>/.jarvis-live-setup``); then that one
    library, at the pinned version, is allowed and everything else stays forbidden. Tests still block importing
    it (conftest), so no test can open a device even in the live environment."""
    site = Path(importlib.util.find_spec("numpy").origin).parents[1]
    never = [p.name for lib in ("_sounddevice", "pyaudio", "PyAudio", "soundcard", "pvrecorder",
                                "speech_recognition", "SpeechRecognition", "torch", "soundfile")
             for p in site.glob(f"{lib}*")]
    assert never == []
    sd = [p.name for p in site.glob("sounddevice*")]
    marker = Path(sys.prefix) / ".jarvis-live-setup"
    if not marker.exists():
        assert sd == [], "sounddevice is installed without the live-session marker"
    else:
        pinned = re.search(r"^sounddevice==([\w.]+)", (VOICE / "requirements-voice-live.txt").read_text(), re.M)
        assert any(n == f"sounddevice-{pinned.group(1)}.dist-info" for n in sd), sd


def test_live_setup_installs_only_the_pinned_file():
    sh = (VOICE / "live_setup.sh").read_text()
    req = (VOICE / "requirements-voice-live.txt").read_text()
    assert '--no-cache-dir --only-binary=:all: --require-hashes -r "$REQ"' in sh
    assert sh.count("pip install") == 1 and 'JARVIS_VOICE_ALLOW_MICROPHONE:-}" != "1"' in sh and '= "YES"' in sh
    code = "\n".join(l for l in sh.splitlines() if not l.lstrip().startswith("#"))
    for bad in ("sudo", "brew ", "curl", "wget", "launchctl", "tccutil", "InputStream", "rec(", "play("):
        assert bad not in code, bad
    pins = re.findall(r"^([a-z0-9_.-]+)==([\w.]+) \\\n    --hash=sha256:[0-9a-f]{64}$", req, re.M)
    assert {n for n, _ in pins} == {"sounddevice", "cffi", "pycparser", "numpy"}
    numpy_pin = re.search(r"^numpy==([\w.]+)", (VOICE / "requirements-voice.txt").read_text(), re.M).group(1)
    assert dict(pins)["numpy"] == numpy_pin


# ------------------------------------------------------------------ audio writers
AUDIO_WRITE_PATTERNS = [
    (re.compile(r"wave\.open\([^)]*['\"][wa]b?['\"]"), "wave.open in write mode"),
    (re.compile(r"\.writeframes(raw)?\("), "wave writeframes"),
    (re.compile(r"\bsoundfile\b|\bsf\.write\("), "soundfile"),
    (re.compile(r"wavfile\.write\("), "scipy wavfile.write"),
    (re.compile(r"\.tofile\("), "ndarray.tofile"),
    (re.compile(r"open\([^)]*['\"](?:wb|ab|xb|w\+b|r\+b)['\"]"), "binary file write"),
    (re.compile(r"\bnp\.save[z]?\(|numpy\.save"), "numpy save"),
    (re.compile(r"\bpickle\.dump"), "pickle dump"),
    (re.compile(r"\bafconvert\b|\bsox\b|\bffmpeg\b|\brec\b\s"), "external audio tool"),
]


def test_no_audio_writer_in_the_daemon():
    hits = []
    for p in daemon_files():
        for i, line in enumerate(p.read_text().splitlines(), 1):
            for rx, what in AUDIO_WRITE_PATTERNS:
                if rx.search(line):
                    hits.append(f"{p.name}:{i}: {what}")
    assert hits == []


def test_say_fallback_is_the_only_temp_audio_and_is_deleted():
    """`say` can only return audio through a file: the one place that creates one must delete it in finally."""
    src = (VOICE / "tts.py").read_text()
    assert src.count("tempfile.mkdtemp(") == 1 and "shutil.rmtree(d, ignore_errors=True)" in src
    others = [p.name for p in daemon_files() if p.name != "tts.py" and "tempfile" in p.read_text()]
    assert others == []


def test_dev_tools_are_not_imported_by_the_daemon():
    for p in daemon_files():
        assert "demo_file_conversation" not in p.read_text(), p.name


# ------------------------------------------------------------------ network
SERVER_PATTERNS = [r"socket\.socket\(", r"\.bind\(", r"\.listen\(", r"start_server\(", r"HTTPServer",
                   r"socketserver", r"serve_forever", r"\buvicorn\b", r"websocket", r"create_server\(",
                   r"\bzeroconf\b", r"\bBonjour\b"]


def test_no_listening_socket_or_server_in_the_daemon():
    hits = []
    for p in daemon_files():
        txt = p.read_text()
        hits += [f"{p.name}: {pat}" for pat in SERVER_PATTERNS if re.search(pat, txt)]
    assert hits == []


def test_http_clients_only_via_the_loopback_backend_client():
    """Only the backend client may create an HTTP client, with trust_env=False and the validated loopback URL."""
    users = []
    for p in daemon_files():
        txt = p.read_text()
        if re.search(r"\bhttpx\.(Async)?Client\(|urllib\.request|http\.client|\brequests\.", txt):
            users.append(p.name)
    assert set(users) <= {"backend_client.py"}
    bc = VOICE / "backend_client.py"
    if bc.exists():
        txt = bc.read_text()
        assert "trust_env=False" in txt and "follow_redirects=False" in txt


# ------------------------------------------------------------------ logging privacy (plan §4.7)
FORBIDDEN_LOG_NAMES = {"text", "transcript", "sentence", "sentences", "reply", "message", "content", "delta",
                       "utterance", "session_id", "sid", "phrase", "pcm", "audio", "samples", "answer",
                       "question", "body", "prompt", "token", "document", "args", "arguments", "query"}


def _names(node):
    for n in ast.walk(node):
        if isinstance(n, ast.Name):
            yield n.id
        elif isinstance(n, ast.Attribute):
            yield n.attr


def test_logging_never_formats_text_audio_or_ids():
    bad = []
    for p in daemon_files():
        for node in ast.walk(_tree(p)):
            if (isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
                    and node.func.attr in {"debug", "info", "warning", "error", "critical", "exception"}
                    and isinstance(node.func.value, ast.Name) and node.func.value.id in {"log", "logger"}):
                for arg in node.args[1:] + [k.value for k in node.keywords]:
                    used = set(_names(arg)) & FORBIDDEN_LOG_NAMES
                    if used:
                        bad.append(f"{p.name}:{node.lineno}: {sorted(used)}")
                if node.args and isinstance(node.args[0], ast.JoinedStr):
                    bad.append(f"{p.name}:{node.lineno}: f-string log message")
    assert bad == []


def test_no_print_of_runtime_text_in_daemon_modules():
    """print() is allowed only in command-line entry points that report counts and codes."""
    allowed = {"check_models.py", "daemon.py", "live_eval.py"}
    hits = [p.name for p in daemon_files() if p.name not in allowed and re.search(r"^\s*print\(", p.read_text(), re.M)]
    assert hits == []


# ------------------------------------------------------------------ no shell, no AppleScript, no TCC APIs
@pytest.mark.parametrize("pattern", [r"shell\s*=\s*True", r"os\.system\(", r"os\.popen\(", r"osascript",
                                     r"do shell script", r"NSAppleScript", r"\bexec\(", r"\beval\(",
                                     r"commands\.getoutput", r"pty\.spawn"])
def test_no_shell_execution(pattern):
    hits = [p.name for p in daemon_files() if re.search(pattern, p.read_text())]
    assert hits == []


def test_subprocess_only_for_say_with_fixed_argv():
    users = [p.name for p in daemon_files() if "subprocess" in p.read_text()]
    assert users == ["tts.py"]
    src = (VOICE / "tts.py").read_text()
    assert "shell=False" in src and "input=sentence.encode" in src     # text on stdin, never argv


def test_daemon_never_imports_the_backend():
    """The daemon is a separate process and talks to the backend only over loopback HTTP (plan §4.1, D5)."""
    import ast
    for p in daemon_files():
        for node in ast.walk(ast.parse(p.read_text())):
            names = []
            if isinstance(node, ast.Import):
                names = [a.name for a in node.names]
            elif isinstance(node, ast.ImportFrom) and node.module:
                names = [node.module]
            assert not any(n == "backend" or n.startswith("backend.") for n in names), p.name


def test_backend_client_sends_the_token_only_to_voice_routes():
    src = (VOICE / "backend_client.py").read_text()
    # Run 5 adds the third token route, /voice/agent. Every token-sending call must target a /voice/ route.
    assert src.count("voice=True") == 3
    assert '"/voice/status", status, voice=True' in src and '"/voice/commands", {"wait_s": wait_s}, voice=True' in src
    assert '"/voice/agent", {"text": text}, voice=True' in src
    for line in src.splitlines():
        if "voice=True" in line:
            assert '"/voice/' in line, line


def test_no_module_configures_the_root_logger():
    """Run 8: a root handler at INFO prints httpx's request lines, whose URLs hold session ids."""
    for p in daemon_files():
        src = p.read_text()
        assert "basicConfig(" not in src and not re.search(r"getLogger\(\s*\)", src), p.name
