# Backend modules import each other as top-level names (they run from backend/),
# so tests put backend/ on the path the same way.
import os
import sys
import types
from pathlib import Path

os.environ.setdefault("BEAVER_NO_DESKTOP", "1")  # tests never touch the real clipboard, windows or keyboard
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

# This folder has no __init__.py, so a `tests` package some library installed in site-packages would win the name and
# break `from tests.fixture_transport import ...`. Bind the name to this folder first.
_tests = types.ModuleType("tests")
_tests.__path__ = [str(Path(__file__).resolve().parent)]
sys.modules["tests"] = _tests
