"""ONNX Runtime's telemetry is off before the library loads.

The library also disables telemetry by itself when it detects CI, so a test on
the real one would pass there without our switch. These tests replace it with a
stand-in that reports what it would have read. What really goes over the network
is checked by scripts/telemetry_check.py, in containers.
"""
import ast
import os
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]

STAND_IN = """
import ctypes
getenv = ctypes.CDLL(None).getenv  # as native code reads it
getenv.restype = ctypes.c_char_p
print("at load:", getenv(b"ORT_DISABLE_TELEMETRY"))
raise ImportError("stand-in")
"""
LOAD = """
from pathlib import Path
from app.rag import models
models.MANIFEST["embedding"] = {"id": "x", "revision": "x", "directory": "x", "files": {}}
try:
    models._OnnxModel("embedding", Path("."))
except models.ModelUnavailable:
    pass
"""


@pytest.mark.parametrize("inherited", [None, "", "0", "false", "1"])
def test_telemetry_is_off_when_the_library_loads(tmp_path, inherited):
    (tmp_path / "onnxruntime.py").write_text(STAND_IN)
    env = {k: v for k, v in os.environ.items() if k != "ORT_DISABLE_TELEMETRY"}
    if inherited is not None:
        env["ORT_DISABLE_TELEMETRY"] = inherited
    env["PYTHONPATH"] = os.pathsep.join([str(tmp_path), str(ROOT / "backend")])
    out = subprocess.run([sys.executable, "-c", LOAD], env=env, capture_output=True, text=True)
    assert out.stdout.strip() == "at load: b'1'", out.stderr


def test_only_the_models_module_imports_the_library():
    """Any other import could load it before the switch is set."""
    found = set()
    for folder in ("backend/app", "scripts", "checkpointer"):
        for path in (ROOT / folder).rglob("*.py"):
            for node in ast.walk(ast.parse(path.read_text())):
                names = ([a.name for a in node.names] if isinstance(node, ast.Import)
                         else [node.module or ""] if isinstance(node, ast.ImportFrom) else [])
                if any(n.split(".")[0] == "onnxruntime" for n in names):
                    found.add(path.relative_to(ROOT).as_posix())
    assert found == {"backend/app/rag/models.py"}
