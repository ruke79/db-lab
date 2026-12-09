"""pytest が無い環境向けの極小ランナー。本来の環境では `pytest tests/python` を使えばよい。
使い方: python3 tests/python/conftest_lite.py"""
import importlib.util, sys, traceback, types
from contextlib import contextmanager
from pathlib import Path

# pytest.raises の代役 — テストファイルが pytest を import しても動くようにする
shim = types.ModuleType("pytest")
@contextmanager
def _raises(exc):
    try:
        yield
    except exc:
        return
    raise AssertionError(f"{exc.__name__} was not raised")
shim.raises = _raises
sys.modules.setdefault("pytest", shim)

here = Path(__file__).parent
passed = failed = 0
for f in sorted(here.glob("test_*.py")):
    spec = importlib.util.spec_from_file_location(f.stem, f)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    for name in dir(mod):
        if name.startswith("test_"):
            try:
                getattr(mod, name)()
                passed += 1
            except Exception:
                failed += 1
                print(f"FAIL {f.name}::{name}")
                traceback.print_exc(limit=2)
print(f"\n{passed} passed, {failed} failed")
sys.exit(1 if failed else 0)
