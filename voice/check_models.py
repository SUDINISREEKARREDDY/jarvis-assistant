"""Check the voice models folder against the manifest (sizes and SHA-256). Read-only.

usage: voice-env/bin/python -m voice.check_models [--models-dir DIR] [--quick]

Exit status 0 when every file is present and matches, 1 otherwise. ``--quick`` checks
sizes only (hashing the 2.5 GB Parakeet weights takes a few seconds). The same table,
with sources and licences, is in ``voice/models.md``; a test keeps the two in step.
Models are copied in by hand (from voice-scratch, see voice/models.md); this script never
downloads anything.
"""
from __future__ import annotations

import argparse
import hashlib
import sys
from pathlib import Path
from typing import Dict, List, Tuple

# relative path -> (size in bytes, SHA-256)
MANIFEST: Dict[str, Tuple[int, str]] = {
    "oww/melspectrogram.onnx": (1087958, "ba2b0e0f8b7b875369a2c89cb13360ff53bac436f2895cced9f479fa65eb176f"),
    "oww/embedding_model.onnx": (1326578, "70d164290c1d095d1d4ee149bc5e00543250a7316b59f31d056cff7bd3075c1f"),
    "oww/hey_jarvis_v0.1.onnx": (1271370, "94a13cfe60075b132f6a472e7e462e8123ee70861bc3fb58434a73712ee0d2cb"),
    "vad/silero_vad.onnx": (2204103, "f6f4407b41e05e277e7f5cfd9b9ae957b1dfe763c6076a934734c0b448e09b31"),
    "kokoro/kokoro-v1.0.int8.onnx": (114119327,
                                     "ae315a79b623f244700e4afb9246c46a26066782e049ba174bf3ba433970ee9c"),
    "kokoro/voices-v1.0.bin": (28214398, "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d"),
    "whispercpp/ggml-small.en.bin": (487614201,
                                     "c6138d6d58ecc8322097e0f987c32f1be8bb0a18532a3f88f734d1bbf9c41e5d"),
    "parakeet-tdt-0.6b-v2/model.safetensors": (2471559904,
                                               "b958c37a6baa6874a279108755c8f2818e27bf647d72d54800a234a421341dfe"),
    "parakeet-tdt-0.6b-v2/tokenizer.model": (251396,
                                             "5a3a82c48998709f9bc9f5db2924d99a899d20bf82550ca52272da7c7557b0a0"),
    "parakeet-tdt-0.6b-v2/config.json": (36176,
                                         "9bd323e60afe2615c983a5d9fc3a2c0470df2a03edf90c0f861bd59509d07264"),
}


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def check(models_dir: Path, quick: bool = False) -> List[str]:
    """Problems found (empty list = all good). Symlinks are refused."""
    problems = []
    for rel, (size, digest) in MANIFEST.items():
        p = models_dir / rel
        if p.is_symlink():
            problems.append(f"{rel}: is a symlink (refused)")
        elif not p.is_file():
            problems.append(f"{rel}: missing")
        elif p.stat().st_size != size:
            problems.append(f"{rel}: size {p.stat().st_size} != {size}")
        elif not quick and sha256(p) != digest:
            problems.append(f"{rel}: SHA-256 mismatch")
    return problems


def main(argv=None) -> int:
    from voice.config import load_config

    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--models-dir", default=None)
    ap.add_argument("--quick", action="store_true")
    a = ap.parse_args(argv)
    d = Path(a.models_dir) if a.models_dir else load_config().models
    problems = check(d, quick=a.quick)
    for p in problems:
        print("FAIL", p)
    print(f"{'OK' if not problems else 'FAILED'}: {len(MANIFEST) - len(problems)}/{len(MANIFEST)} files"
          f" {'(sizes only)' if a.quick else '(size + SHA-256)'} in {d}")
    return 0 if not problems else 1


if __name__ == "__main__":
    sys.exit(main())
