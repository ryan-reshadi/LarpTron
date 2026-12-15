"""Verified local English Kokoro assets. Run this module to install them."""

import argparse
import hashlib
import os
import shutil
import tempfile
import urllib.request
from functools import lru_cache
from pathlib import Path

RELEASE = (
    "https://github.com/thewh1teagle/kokoro-onnx/releases/download/model-files-v1.0"
)
MODEL = "kokoro-v1.0.int8.onnx"
BANK = "voices-v1.0.bin"
HASHES = {
    MODEL: "6e742170d309016e5891a994e1ce1559c702a2ccd0075e67ef7157974f6406cb",
    BANK: "bca610b8308e8d99f32e6fe4197e7ec01679264efed0cac9140fe9c29f1fbf7d",
}
HINT = (
    "Run uv sync --inexact --extra voice-kokoro-onnx, then run "
    "uv run --no-sync python -m ultron.speech.kokoro_assets."
)


def model_dir() -> Path:
    home = Path(os.environ.get("OPENJARVIS_HOME") or Path.home() / ".openjarvis")
    return home / "models" / "kokoro-onnx-v1"


@lru_cache(maxsize=8)
def _digest(path: Path, size: int, modified: int) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def verified(path: Path, expected: str) -> bool:
    try:
        stat = path.stat()
        return _digest(path, stat.st_size, stat.st_mtime_ns) == expected
    except OSError:
        return False


def ready() -> bool:
    return all(verified(model_dir() / name, value) for name, value in HASHES.items())


def install(source: Path | None = None) -> None:
    root = model_dir()
    root.mkdir(parents=True, exist_ok=True)
    for name, expected in HASHES.items():
        target = root / name
        if verified(target, expected):
            continue
        with tempfile.TemporaryDirectory(dir=root) as temporary:
            stage = Path(temporary) / name
            if source:
                shutil.copyfile(source / name, stage)
            else:
                with urllib.request.urlopen(
                    f"{RELEASE}/{name}", timeout=90
                ) as response:
                    with stage.open("wb") as output:
                        shutil.copyfileobj(response, output)
            if not verified(stage, expected):
                raise ValueError(f"Checksum mismatch for {name}")
            stage.replace(target)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--from-dir", type=Path, help="Install from existing local files"
    )
    install(parser.parse_args().from_dir)
    print(model_dir())
