"""Run 7 (T2): ``voice/run_stack.sh`` — static rules, ``--dry-run`` and the whole start/stop flow with FAKES only.

No real backend, daemon, microphone, speaker or Ollama is used: a fake Ollama (a thread in this process), a fake
venv python, a fake backend (a tiny HTTP server that answers /health) and a fake daemon, all on free ports above
18000. The tests prove the script starts only what it should, stops only the backend it started (by PID, with
SIGINT), refuses on occupied ports without touching the program there, and cleans up on Ctrl-C.
"""
from __future__ import annotations

import http.server
import json
import os
import re
import signal
import socket
import subprocess
import sys
import textwrap
import threading
import time
from pathlib import Path

import pytest

VOICE = Path(__file__).resolve().parents[1]
SCRIPT = VOICE / "run_stack.sh"
SRC = SCRIPT.read_text()
MODEL = "qwen3:4b-instruct-2507-q4_K_M"


# ------------------------------------------------------------------ static
def code_only(src: str) -> str:
    """The script without comments and without quoted strings (messages may NAME a command; code may not run it)."""
    out = []
    for ln in src.splitlines():
        ln = re.sub(r'"(?:[^"\\]|\\.)*"', '""', ln)
        ln = re.sub(r"'[^']*'", "''", ln)
        out.append(ln.split("#", 1)[0] if not ln.lstrip().startswith("#!") else "")
    return "\n".join(out)


def test_static_rules():
    assert SRC.startswith("#!/usr/bin/env bash") and "set -euo pipefail" in SRC
    assert os.access(SCRIPT, os.X_OK)
    for banned in ("pkill", "killall", "kill -9", "kill -KILL", "shell=True", "os.system", "osascript",
                   "launchctl", "sudo", "brew", "pip", "ollama", "tccutil", "eval", "open -a"):
        assert not re.search(r"(?<![\w-])" + re.escape(banned) + r"(?![\w-])", code_only(SRC)), banned
    for banned in ("pkill", "killall", "kill -9", "shell=True"):
        assert banned not in SRC, banned
    for lib in ("sounddevice", "pyaudio", "PyAudio", "soundfile"):
        assert lib not in SRC, lib
    kills = [ln.strip() for ln in SRC.splitlines()
             if re.search(r"\bkill\b", ln) and not ln.strip().startswith(("#", "echo"))]
    assert kills and all(re.search(r'kill -(INT|TERM) "\$BPID"', k) for k in kills), kills
    # a kill is always preceded by the identity check (same PID start time as when it was started)
    assert SRC.index('[ "$(proc_sig "$BPID")" = "$BSIG" ]') < SRC.index('kill -INT "$BPID"')
    assert 'set -m' in SRC and 'set +m' in SRC                 # own process group for the backend
    assert "127.0.0.1" in SRC and "0.0.0.0" not in SRC


def test_help_and_bad_options():
    r = subprocess.run([str(SCRIPT), "--help"], capture_output=True, text=True, timeout=10)
    assert r.returncode == 0 and "--dry-run" in r.stdout
    r = subprocess.run([str(SCRIPT), "--bogus"], capture_output=True, text=True, timeout=10)
    assert r.returncode == 2
    r = subprocess.run([str(SCRIPT), "--dry-run", "--model", "bad name;rm"], capture_output=True, text=True,
                       timeout=10)
    assert r.returncode == 2 and "invalid model" in r.stderr


# ------------------------------------------------------------------ fakes
def free_port() -> int:
    while True:
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
        s.close()
        if port > 18000:
            return port


class _Ollama(http.server.BaseHTTPRequestHandler):
    models = [MODEL]

    def do_GET(self):  # noqa: N802
        if self.path == "/api/version":
            body = {"version": "0.0-fake"}
        elif self.path == "/api/tags":
            body = {"models": [{"name": m} for m in self.models]}
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *a):
        pass


@pytest.fixture()
def fake_ollama():
    srv = http.server.ThreadingHTTPServer(("127.0.0.1", free_port()), _Ollama)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


FAKE_BACKEND = textwrap.dedent('''\
    import http.server, json, os, signal, sys
    state = sys.argv[1]
    def on_int(signum, frame):
        open(os.path.join(state, "backend.INT"), "w").write(str(os.getpid()))
        raise SystemExit(0)
    signal.signal(signal.SIGINT, on_int)
    env = {k: os.environ.get(k, "") for k in ("JARVIS_HOST", "JARVIS_PORT", "JARVIS_VOICE_ENABLED",
           "JARVIS_AGENT_CONFIG_FILE", "JARVIS_PRIMARY_MODEL", "JARVIS_FALLBACK_MODEL",
           "JARVIS_STREAM_PASSTHROUGH_MODELS")}
    open(os.path.join(state, "backend.env"), "w").write(json.dumps(env))
    open(os.path.join(state, "backend.pid"), "w").write(str(os.getpid()))
    class H(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/health" else 404); self.end_headers(); self.wfile.write(b"{}")
        def log_message(self, *a): pass
    http.server.HTTPServer(("127.0.0.1", int(os.environ["JARVIS_PORT"])), H).serve_forever()
''')

FAKE_DAEMON = textwrap.dedent('''\
    import os, sys, time, urllib.request
    state, mode = sys.argv[1], sys.argv[2]
    url = os.environ["JARVIS_VOICE_BACKEND_URL"]
    ok = urllib.request.urlopen(url + "/health", timeout=5).status == 200
    open(os.path.join(state, "daemon.ran"), "w").write(
        f"{os.environ.get('JARVIS_VOICE_ALLOW_MICROPHONE')} {url} {ok} {' '.join(sys.argv[3:])}")
    if mode == "wait":
        open(os.path.join(state, "daemon.waiting"), "w").write(str(os.getpid()))
        try:
            time.sleep(60)
        except KeyboardInterrupt:
            open(os.path.join(state, "daemon.INT"), "w").write("1")
            sys.exit(130)
    sys.exit(0 if mode == "ok" else 3)
''')


@pytest.fixture()
def rig(tmp_path, fake_ollama):
    if subprocess.run(["lsof", "-nP", "-t", "-iTCP:8000", "-sTCP:LISTEN"], capture_output=True).stdout.strip():
        pytest.skip("port 8000 is in use on this machine; run_stack.sh refuses then (tested separately)")
    state = tmp_path / "state"
    state.mkdir()
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("#!/bin/sh\n"
                  "case \"$*\" in *voice.check_models*) exit \"${FAKE_MODELS_RC:-0}\";; "
                  "*backend.agent.selfcheck*) exit \"${FAKE_AGENT_RC:-0}\";; esac\n"
                  f"exec {sys.executable} \"$@\"\n")
    py.chmod(0o755)
    (venv / ".jarvis-live-setup").write_text("installed (fake)\n")
    agent = tmp_path / "agent.json"
    agent.write_text("{}")
    (tmp_path / "backend.py").write_text(FAKE_BACKEND)
    (tmp_path / "daemon.py").write_text(FAKE_DAEMON)
    port = free_port()
    env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_")}
    env.update({
        "JARVIS_VOICE_ENV": str(venv), "JARVIS_STACK_PY": str(py), "JARVIS_STACK_PORT": str(port),
        "JARVIS_OLLAMA_URL": fake_ollama, "JARVIS_AGENT_CONFIG_FILE": str(agent),
        "JARVIS_STACK_BACKEND_CMD": f"{sys.executable} {tmp_path / 'backend.py'} {state}",
        "JARVIS_STACK_DAEMON_CMD": f"{sys.executable} {tmp_path / 'daemon.py'} {state} ok",
        "JARVIS_VOICE_ALLOW_MICROPHONE": "1", "TMPDIR": str(tmp_path),
    })
    return {"env": env, "state": state, "port": port, "venv": venv, "tmp": tmp_path}


def run(rig, *args, timeout=60, **extra_env):
    env = dict(rig["env"], **extra_env)
    return subprocess.run([str(SCRIPT), *args], capture_output=True, text=True, timeout=timeout, env=env)


def alive(pid: int) -> bool:
    return subprocess.run(["ps", "-p", str(pid)], capture_output=True).returncode == 0


# ------------------------------------------------------------------ dry run
def test_dry_run_all_checks_pass_and_nothing_starts(rig):
    r = run(rig, "--dry-run")
    assert r.returncode == 0, r.stdout + r.stderr
    assert "DRY RUN: all checks passed; nothing was started." in r.stdout
    assert f"JARVIS_PRIMARY_MODEL={MODEL}" in r.stdout and "JARVIS_VOICE_ENABLED=true" in r.stdout
    assert list(rig["state"].iterdir()) == []                  # no backend, no daemon
    assert not [p for p in rig["tmp"].iterdir() if p.name.startswith("jarvis-stack.")]


def test_dry_run_reports_each_failed_check(rig):
    (rig["venv"] / ".jarvis-live-setup").unlink()
    env = {k: v for k, v in rig["env"].items() if k != "JARVIS_VOICE_ALLOW_MICROPHONE"}
    r = subprocess.run([str(SCRIPT), "--dry-run", "--model", "llama3.2:3b"], capture_output=True, text=True,
                       timeout=60, env=dict(env, FAKE_MODELS_RC="1", FAKE_AGENT_RC="1"))
    assert r.returncode == 0
    out = r.stdout
    for needle in ("model llama3.2:3b is not installed", "voice models missing", "agent config missing or invalid",
                   "live-audio library not installed", "JARVIS_VOICE_ALLOW_MICROPHONE=1 is not set"):
        assert "FAIL  " + needle in out or needle in out, needle
    assert "DRY RUN: 5 check(s) failed; nothing was started." in out
    assert list(rig["state"].iterdir()) == []


def test_ollama_down_is_a_failed_check(rig):
    r = run(rig, "--dry-run", JARVIS_OLLAMA_URL=f"http://127.0.0.1:{free_port()}")
    assert "FAIL  Ollama is not reachable" in r.stdout and "ollama serve" in r.stdout


# ------------------------------------------------------------------ refusals
def test_refuses_when_a_check_fails_and_starts_nothing(rig):
    (rig["venv"] / ".jarvis-live-setup").unlink()
    r = run(rig)
    assert r.returncode == 2 and "Refused: 1 check(s) failed" in r.stderr
    assert list(rig["state"].iterdir()) == []


def test_refuses_an_occupied_port_and_never_touches_its_owner(rig):
    holder = socket.socket()
    holder.bind(("127.0.0.1", rig["port"]))
    holder.listen(1)
    other = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        r = run(rig)
        assert r.returncode == 2 and f"port {rig['port']} is in use" in r.stdout
        assert list(rig["state"].iterdir()) == []
        holder.settimeout(0.1)                                 # still ours, still listening
        assert holder.fileno() >= 0 and alive(other.pid)
    finally:
        holder.close()
        other.terminate()
        other.wait(5)


def test_test_port_must_be_high():
    r = subprocess.run([str(SCRIPT), "--dry-run"], capture_output=True, text=True, timeout=10,
                       env=dict(os.environ, JARVIS_STACK_PORT="8000"))
    assert r.returncode == 2 and "above 18000" in r.stderr


# ------------------------------------------------------------------ the whole flow
def test_full_flow_starts_backend_runs_daemon_then_stops_the_backend_by_pid(rig):
    r = run(rig, "--echo", "headphones", "--activation", "push_to_talk")
    assert r.returncode == 0, r.stdout + r.stderr
    st = rig["state"]
    env = json.loads((st / "backend.env").read_text())          # written by our fake only
    assert env == {"JARVIS_HOST": "127.0.0.1", "JARVIS_PORT": str(rig["port"]), "JARVIS_VOICE_ENABLED": "true",
                   "JARVIS_AGENT_CONFIG_FILE": rig["env"]["JARVIS_AGENT_CONFIG_FILE"],
                   "JARVIS_PRIMARY_MODEL": MODEL, "JARVIS_FALLBACK_MODEL": "",
                   "JARVIS_STREAM_PASSTHROUGH_MODELS": MODEL}        # Run 8 (E7): built-in non-reasoning model
    ran = (st / "daemon.ran").read_text().split()
    assert ran[:3] == ["1", f"http://127.0.0.1:{rig['port']}", "True"]
    assert ran[3:] == ["--echo", "headphones", "--activation", "push_to_talk"]
    pid = int((st / "backend.pid").read_text())
    assert (st / "backend.INT").read_text() == str(pid)        # stopped with SIGINT, by its PID
    assert not alive(pid)
    assert "Backend stopped." in r.stdout and f"http://127.0.0.1:{rig['port']}/app/" in r.stdout
    assert "s = STOP listening" in r.stdout and "Privacy & Security > Microphone" in r.stdout
    assert not [p for p in rig["tmp"].iterdir() if p.name.startswith("jarvis-stack.")]   # log dir removed


def test_model_override_and_fallback(rig):
    _Ollama.models = [MODEL, "llama3.2:3b"]
    try:
        r = run(rig, "--model", "llama3.2:3b", JARVIS_FALLBACK_MODEL="qwen3:4b")
    finally:
        _Ollama.models = [MODEL]
    assert r.returncode == 0, r.stdout + r.stderr
    env = json.loads((rig["state"] / "backend.env").read_text())
    assert env["JARVIS_PRIMARY_MODEL"] == "llama3.2:3b" and env["JARVIS_FALLBACK_MODEL"] == "qwen3:4b"


def test_daemon_failure_still_stops_the_backend(rig):
    env = dict(rig["env"])
    env["JARVIS_STACK_DAEMON_CMD"] = env["JARVIS_STACK_DAEMON_CMD"].replace(" ok", " fail")
    r = subprocess.run([str(SCRIPT)], capture_output=True, text=True, timeout=60, env=env)
    assert r.returncode == 3
    pid = int((rig["state"] / "backend.pid").read_text())
    assert (rig["state"] / "backend.INT").exists() and not alive(pid)


def test_ctrl_c_reaches_the_daemon_and_the_script_then_stops_the_backend(rig):
    env = dict(rig["env"])
    env["JARVIS_STACK_DAEMON_CMD"] = env["JARVIS_STACK_DAEMON_CMD"].replace(" ok", " wait")
    p = subprocess.Popen([str(SCRIPT)], stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, env=env,
                         start_new_session=True)               # like a terminal: its own foreground group
    st = rig["state"]
    try:
        deadline = time.time() + 30
        while not (st / "daemon.waiting").exists() and time.time() < deadline:
            time.sleep(0.1)
        assert (st / "daemon.waiting").exists()
        bpid = int((st / "backend.pid").read_text())
        assert os.getpgid(bpid) != os.getpgid(p.pid)           # Ctrl-C does not hit the backend directly
        os.killpg(os.getpgid(p.pid), signal.SIGINT)            # Ctrl-C in the terminal
        out, err = p.communicate(timeout=30)
    finally:
        if p.poll() is None:
            p.kill()
    assert p.returncode == 130, out + err
    assert (st / "daemon.INT").exists()
    assert (st / "backend.INT").read_text() == str(bpid) and not alive(bpid)


def test_backend_that_never_gets_healthy_is_stopped(rig):
    env = dict(rig["env"])
    env["JARVIS_STACK_BACKEND_CMD"] = f"{sys.executable} {rig['tmp'] / 'slow.py'}"
    env["JARVIS_STACK_HEALTH_WAIT_S"] = "2"
    (rig["tmp"] / "slow.py").write_text(
        "import os, signal, sys, time\n"
        f"open({str(rig['state'] / 'slow.pid')!r}, 'w').write(str(os.getpid()))\n"
        "signal.signal(signal.SIGINT, lambda *a: sys.exit(0))\n"
        "time.sleep(300)\n")
    r = subprocess.run([str(SCRIPT)], capture_output=True, text=True, timeout=120, env=env)
    assert r.returncode == 1 and "did not become healthy within 2 s" in r.stderr
    pid = int((rig["state"] / "slow.pid").read_text())
    assert not alive(pid)
    assert not (rig["state"] / "daemon.ran").exists()


# ------------------------------------------------------------------ Run 8 (E7): sentence streaming
def test_passthrough_is_on_only_for_the_built_in_non_reasoning_models():
    assert re.search(r'NON_REASONING_MODELS=\("qwen3:4b-instruct-2507-q4_K_M" "llama3.2:3b"\)', SRC)
    assert 'NON_REASONING_MODELS=("qwen3:4b"' not in SRC and '"qwen3:4b")' not in SRC


@pytest.mark.parametrize("model,expected", [(MODEL, MODEL), ("llama3.2:3b", "llama3.2:3b"), ("qwen3:4b", "<none>"),
                                            ("qwen3:4b-instruct", "<none>"), ("llama3.2:3b-x", "<none>")])
def test_dry_run_shows_the_passthrough_choice(rig, model, expected):
    r = run(rig, "--dry-run", "--model", model)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"JARVIS_STREAM_PASSTHROUGH_MODELS={expected} (sentence streaming " in r.stdout
    assert ("on: " if expected != "<none>" else "off: ") in r.stdout


@pytest.mark.parametrize("value,shown", [("", "<none>"), ("qwen3:4b", "qwen3:4b"), (" a , b ", " a , b ")])
def test_a_user_set_value_always_wins(rig, value, shown):
    r = run(rig, "--dry-run", JARVIS_STREAM_PASSTHROUGH_MODELS=value)
    assert r.returncode == 0, r.stdout + r.stderr
    assert f"JARVIS_STREAM_PASSTHROUGH_MODELS={shown} (sentence streaming set by you)" in r.stdout


@pytest.mark.parametrize("value", ["bad name", "a;rm -rf /", "a,$(x)", "a,,b"])
def test_a_bad_user_value_is_refused(rig, value):
    r = run(rig, "--dry-run", JARVIS_STREAM_PASSTHROUGH_MODELS=value)
    assert r.returncode == 2 and "invalid JARVIS_STREAM_PASSTHROUGH_MODELS" in r.stderr


def test_full_flow_passes_the_user_value_and_never_lists_qwen3_4b_by_itself(rig):
    _Ollama.models = [MODEL, "qwen3:4b"]
    try:
        r1 = run(rig, "--model", "qwen3:4b")
        env1 = json.loads((rig["state"] / "backend.env").read_text())
        r2 = run(rig, JARVIS_STREAM_PASSTHROUGH_MODELS="")
        env2 = json.loads((rig["state"] / "backend.env").read_text())
    finally:
        _Ollama.models = [MODEL]
    assert r1.returncode == 0 and r2.returncode == 0, r1.stdout + r1.stderr + r2.stdout + r2.stderr
    assert env1["JARVIS_PRIMARY_MODEL"] == "qwen3:4b" and env1["JARVIS_STREAM_PASSTHROUGH_MODELS"] == ""
    assert env2["JARVIS_PRIMARY_MODEL"] == MODEL and env2["JARVIS_STREAM_PASSTHROUGH_MODELS"] == ""
