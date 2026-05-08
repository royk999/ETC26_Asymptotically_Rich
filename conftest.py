"""Pytest 루트 conftest. `from src.X` import가 동작하도록 sys.path 주입."""
import pathlib
import sys

_ROOT = pathlib.Path(__file__).resolve().parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))
