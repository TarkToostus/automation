"""Commit-gate runner for unittest files in tests/ (inert under discovery)."""
from __future__ import annotations

import argparse
import contextlib
import importlib
import importlib.util
import inspect
import os
import sys
import tempfile
import traceback
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

EXCLUDED = {
    "test_sales_followup": "needs pytest (fixtures and parametrize); "
    "tests sales_followup.py, not tark_cli.py",
}
_CLEARED_PREFIXES = ("TARK_", "C2_")
_CLEARED_VARS = frozenset({
    "CLAUDE_CONFIG_DIR", "OPENAI_API_KEY", "ANTHROPIC_API_KEY", "GEMINI_API_KEY",
    "GEMINI_BIN", "SAFETY_CHECK_USE_API_KEYS", "SAFETY_CHECK_FAIL_OPEN",
    "SAFETY_CHECK_SKIP", "SAFETY_CHECK_MODEL", "SAFETY_CHECK_CODEX_MODEL",
    "SAFETY_CHECK_AGY_MODEL", "SAFETY_CHECK_CLAUDE_EFFORT", "SAFETY_CHECK_DEBUG",
})


def _set_tark_paths(mod, cfg_dir: Path) -> None:
    mod.CONFIG_DIR = cfg_dir
    mod.CONFIG_FILE = cfg_dir / "config.json"
    mod.AEG_SESSIONS_FILE = cfg_dir / "aeg-sessions.json"


@contextlib.contextmanager
def _isolated_test_env():
    saved_env = os.environ.copy()
    tark_mod = sys.modules.get("tark_cli")
    saved_tark = (
        (tark_mod.CONFIG_DIR, tark_mod.CONFIG_FILE, tark_mod.AEG_SESSIONS_FILE)
        if tark_mod is not None
        else None
    )
    with tempfile.TemporaryDirectory(prefix="tark-test-home-") as tmp:
        home = Path(tmp)
        try:
            for key in list(os.environ):
                if key.startswith(_CLEARED_PREFIXES) or key in _CLEARED_VARS:
                    os.environ.pop(key, None)
            os.environ["HOME"] = str(home)
            os.environ["CODEX_HOME"] = str(home / ".codex")
            os.environ["XDG_CONFIG_HOME"] = str(home / ".config")
            os.environ["XDG_CACHE_HOME"] = str(home / ".cache")
            os.environ["XDG_DATA_HOME"] = str(home / ".local" / "share")
            if tark_mod is not None:
                _set_tark_paths(tark_mod, home / ".config" / "tark")
            yield home
        finally:
            os.environ.clear()
            os.environ.update(saved_env)
            loaded = sys.modules.get("tark_cli")
            if loaded is not None:
                if saved_tark is not None:
                    loaded.CONFIG_DIR, loaded.CONFIG_FILE, loaded.AEG_SESSIONS_FILE = saved_tark
                else:
                    _set_tark_paths(loaded, Path.home() / ".config" / "tark")


def _fail(path: Path, reason: str) -> unittest.TestCase:
    label = f"tests/{path.name}" if path.suffix == ".py" else str(path)
    method = path.stem if path.suffix == ".py" and path.stem.isidentifier() else "gate_failure"

    def test_load(self):
        self.fail(f"{label}: {reason}")

    return type("LoadFailure", (unittest.TestCase,), {method: test_load})(method)


def _find_missed_pytest_tests(mod) -> list[str]:
    missed = []
    for name, obj in vars(mod).items():
        if getattr(obj, "__module__", None) != mod.__name__:
            continue
        if inspect.isfunction(obj) and name.startswith("test"):
            missed.append(f"def {name}")
        elif isinstance(obj, type) and name.startswith("Test") and not issubclass(obj, unittest.TestCase):
            missed.append(f"class {name}")
    return sorted(missed)


def _load_module(path: Path, tests_dir: Path):
    if tests_dir.resolve() == (ROOT / "tests").resolve():
        return importlib.import_module(f"tests.{path.stem}")
    spec = importlib.util.spec_from_file_location(path.stem, path)
    if spec is None or spec.loader is None:
        raise ImportError(f"cannot create module spec for {path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


class _GateSuite(unittest.TestSuite):
    def __init__(self, label: Path, tests=(), *, check_nonzero: bool = True, print_skips: bool = True):
        super().__init__(tests)
        self.label = label
        self.check_nonzero = check_nonzero
        self.print_skips = print_skips

    def run(self, result, debug=False):
        before_ran = result.testsRun
        before_skips = len(result.skipped)
        before_errors = len(result.errors)
        before_failures = len(result.failures)
        super().run(result, debug=debug)
        new_skips = result.skipped[before_skips:]
        if self.print_skips:
            for test, reason in new_skips:
                print(f"SKIPPED: {test.id()}: {reason}", file=sys.stderr)
        method_skips = sum(1 for test, _ in new_skips if isinstance(test, unittest.TestCase))
        executed = (result.testsRun - before_ran) - method_skips
        if (
            self.check_nonzero
            and executed <= 0
            and len(result.errors) == before_errors
            and len(result.failures) == before_failures
        ):
            _fail(self.label, f"ran 0 non-skipped tests ({len(new_skips)} skipped)").run(result)
        return result


def build_suite(tests_dir: Path | None = None, *, loader: unittest.TestLoader | None = None) -> unittest.TestSuite:
    loader = loader or unittest.TestLoader()
    target_dir = Path(tests_dir) if tests_dir is not None else (ROOT / "tests")
    suite = _GateSuite(target_dir, check_nonzero=True, print_skips=False)
    if not target_dir.is_dir():
        suite.addTest(_fail(target_dir, f"test directory does not exist: {target_dir}"))
        return suite

    is_real_dir = target_dir.resolve() == (ROOT / "tests").resolve()
    self_path = Path(__file__).resolve()
    paths = []
    for path in sorted(target_dir.glob("test_*.py")):
        if path.resolve() == self_path:
            continue
        if is_real_dir and path.stem in EXCLUDED:
            print(f"Excluded tests/{path.name}: {EXCLUDED[path.stem]}", file=sys.stderr)
            continue
        paths.append(path)

    if not paths:
        suite.addTest(_fail(target_dir, f"discovered 0 test files in {target_dir}"))
        return suite

    filtered = bool(loader.testNamePatterns)
    for path in paths:
        try:
            mod = _load_module(path, target_dir)
            sub = loader.loadTestsFromModule(mod)
        except Exception:  # noqa: BLE001
            suite.addTest(_fail(path, f"failed to load:\n{traceback.format_exc()}"))
            continue
        missed = _find_missed_pytest_tests(mod)
        if missed:
            suite.addTest(_fail(path, f"missed pytest-style test(s): {', '.join(missed)}"))
            continue
        if not sub.countTestCases() and not filtered:
            suite.addTest(_fail(path, "loaded 0 unittest test cases"))
            continue
        suite.addTest(_GateSuite(path, sub, check_nonzero=not filtered, print_skips=True))
    return suite


def run_gate(tests_dir: Path | None = None, *, argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="tests/test_tark_cli.py")
    parser.add_argument("-v", "--verbose", action="store_const", const=2, dest="verbosity")
    parser.add_argument("-k", dest="patterns", action="append")
    parser.set_defaults(verbosity=1)
    ns = parser.parse_args(argv if argv is not None else [])

    loader = unittest.TestLoader()
    if ns.patterns:
        loader.testNamePatterns = [p if "*" in p else f"*{p}*" for p in ns.patterns]

    with _isolated_test_env():
        suite = build_suite(tests_dir, loader=loader)
        runner = unittest.TextTestRunner(stream=sys.stderr, verbosity=ns.verbosity)
        result = runner.run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    sys.exit(run_gate(argv=sys.argv[1:]))
