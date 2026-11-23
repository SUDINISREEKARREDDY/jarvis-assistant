"""run.sh and ``python -m backend`` refuse unsafe configuration before starting anything.

Every case here fails during config validation, so no server is ever started
and no port is touched (a 15 s timeout guards against regressions).
"""
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
RUN_SH = ROOT / "run.sh"


def _env(**extra):
    env = {k: v for k, v in os.environ.items() if not k.startswith("JARVIS_")}
    env.update(extra)
    return env


def test_run_sh_syntax():
    subprocess.run(["bash", "-n", str(RUN_SH)], check=True)


def test_run_sh_is_executable():
    assert os.access(RUN_SH, os.X_OK)


def test_check_config_prints_defaults():
    out = subprocess.run([sys.executable, "-m", "backend", "--check-config"], cwd=ROOT,
                         env=_env(), capture_output=True, text=True, timeout=15)
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "127.0.0.1 8001"


@pytest.mark.parametrize("extra,needle", [
    ({"JARVIS_PORT": "8000"}, "Job Automation"),
    ({"JARVIS_HOST": "0.0.0.0"}, "loopback"),
    ({"JARVIS_OLLAMA_URL": "http://10.0.0.5:11434"}, "loopback"),
])
def test_run_sh_refuses_unsafe_config(extra, needle):
    out = subprocess.run([str(RUN_SH)], cwd=ROOT, env=_env(**extra),
                         capture_output=True, text=True, timeout=15)
    assert out.returncode != 0
    assert needle in out.stderr
