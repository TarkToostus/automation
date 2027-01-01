"""Tests for tests/test_tark_cli.py gate isolation, strictness, and discovery safety."""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

_RUN_GATE_SNIPPET = (
    "import sys; from pathlib import Path; "
    "from tests.test_tark_cli import run_gate; "
    "sys.exit(run_gate(Path(sys.argv[1]), argv=sys.argv[2:]))"
)


class TarkCliGateTests(unittest.TestCase):
    def _run_gate_dir(self, target_dir: Path, *, argv=None, extra_env=None):
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        return subprocess.run(
            [sys.executable, "-c", _RUN_GATE_SNIPPET, str(target_dir), *(argv or [])],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False,
        )

    def _run_gate(self, files: dict[str, str], *, argv=None, extra_env=None):
        with tempfile.TemporaryDirectory(prefix="tark-gate-fake-") as tmp:
            fake_dir = Path(tmp)
            for name, content in files.items():
                (fake_dir / name).write_text(content, encoding="utf-8")
            return self._run_gate_dir(fake_dir, argv=argv, extra_env=extra_env)

    def test_gate_isolates_home_codex_config_and_credential_env_before_import(self):
        with tempfile.TemporaryDirectory(prefix="tark-poison-home-") as poison_tmp:
            poison_home = Path(poison_tmp)
            cfg_dir = poison_home / ".config" / "tark"
            cfg_dir.mkdir(parents=True)
            (cfg_dir / "config.json").write_text(
                json.dumps({"url": "https://poison.invalid", "pat": "tark_pat_poison", "user_id": 777}),
                encoding="utf-8",
            )
            poison_codex = poison_home / ".codex"
            poison_codex.mkdir(parents=True)
            (poison_codex / "auth.json").write_text('{"tokens": "poison"}', encoding="utf-8")

            cleared = (
                "TARK_USER_ID", "C2_USER_ID", "TARK_PAT", "C2_PAT",
                "TARK_URL", "C2_URL", "TARK_PASSWORD", "TARK_AEG_PASSWORD",
                "TARK_PROFILE", "OPENAI_API_KEY", "ANTHROPIC_API_KEY",
                "GEMINI_API_KEY", "CLAUDE_CONFIG_DIR",
            )
            probe = f"""
import os, unittest
from pathlib import Path
import tark_cli

POISON_HOME = Path({str(poison_home)!r}).resolve()
POISON_CODEX = Path({str(poison_codex)!r}).resolve()

class IsolationProbeTests(unittest.TestCase):
    def test_isolated_before_tark_cli_import(self):
        self.assertNotEqual(Path.home().resolve(), POISON_HOME)
        self.assertNotEqual(Path(os.environ["HOME"]).resolve(), POISON_HOME)
        self.assertNotEqual(Path(os.environ["CODEX_HOME"]).resolve(), POISON_CODEX)
        self.assertFalse((Path(os.environ["CODEX_HOME"]) / "auth.json").exists())
        for attr in ("CONFIG_FILE", "CONFIG_DIR", "AEG_SESSIONS_FILE"):
            self.assertFalse(getattr(tark_cli, attr).resolve().is_relative_to(POISON_HOME), attr)
        self.assertFalse(tark_cli.CONFIG_FILE.exists())
        self.assertEqual(tark_cli._load_config(), {{}})
        self.assertIsNone(tark_cli._get_user_id())
        for var in {cleared!r}:
            self.assertNotIn(var, os.environ, var)
"""
            extra_env = {k: f"poison-{k}" for k in cleared}
            extra_env.update({
                "HOME": str(poison_home), "CODEX_HOME": str(poison_codex),
                "CLAUDE_CONFIG_DIR": str(poison_home / ".claude"),
                "TARK_USER_ID": "999", "C2_USER_ID": "888",
            })
            res = self._run_gate({"test_isolation_probe.py": probe}, extra_env=extra_env)
            self.assertEqual(res.returncode, 0, res.stderr)

    def test_gate_fails_on_missing_and_empty_directories(self):
        with tempfile.TemporaryDirectory(prefix="tark-gate-missing-") as tmp:
            missing = Path(tmp) / "does-not-exist"
        res_missing = self._run_gate_dir(missing)
        self.assertNotEqual(res_missing.returncode, 0)
        self.assertIn("does not exist", res_missing.stderr)

        res_empty = self._run_gate({})
        self.assertNotEqual(res_empty.returncode, 0)
        self.assertIn("0 test files", res_empty.stderr)

    def test_gate_fails_on_zero_test_cases(self):
        res = self._run_gate({"test_empty.py": "VALUE = 1\n"})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("test_empty.py", res.stderr)
        self.assertIn("0 unittest test cases", res.stderr)

    def test_gate_fails_when_file_runs_only_skips_and_prints_each_skip(self):
        code = (
            "import unittest\n"
            "class OnlySkippedTests(unittest.TestCase):\n"
            "    @unittest.skip('decorator skip reason')\n"
            "    def test_deco_skipped(self): self.fail('unreachable')\n"
            "    def test_runtime_skipped(self): self.skipTest('runtime skip reason')\n"
        )
        res = self._run_gate({"test_only_skips.py": code})
        self.assertNotEqual(res.returncode, 0)
        for token in (
            "test_deco_skipped", "decorator skip reason",
            "test_runtime_skipped", "runtime skip reason",
            "ran 0 non-skipped tests",
        ):
            self.assertIn(token, res.stderr)

    def test_gate_fails_when_setup_class_skips_whole_file(self):
        code = (
            "import unittest\n"
            "class SetupClassSkipTests(unittest.TestCase):\n"
            "    @classmethod\n"
            "    def setUpClass(cls): raise unittest.SkipTest('class fixture absent')\n"
            "    def test_never_runs(self): self.assertTrue(True)\n"
        )
        res = self._run_gate({"test_class_skip.py": code})
        self.assertNotEqual(res.returncode, 0)
        self.assertIn("class fixture absent", res.stderr)
        self.assertIn("ran 0 non-skipped tests", res.stderr)

    def test_gate_fails_on_missed_pytest_function_and_class(self):
        fn_code = (
            "import unittest\n"
            "class RealTests(unittest.TestCase):\n"
            "    def test_passes(self): self.assertTrue(True)\n"
            "def test_missed_top_level(): assert False\n"
        )
        cls_code = (
            "import unittest\n"
            "class RealTests(unittest.TestCase):\n"
            "    def test_passes(self): self.assertTrue(True)\n"
            "class TestPlainPytestClass:\n"
            "    def test_missed_method(self): assert False\n"
        )
        res_fn = self._run_gate({"test_pytest_fn.py": fn_code})
        self.assertNotEqual(res_fn.returncode, 0)
        self.assertIn("test_missed_top_level", res_fn.stderr)

        res_cls = self._run_gate({"test_pytest_cls.py": cls_code})
        self.assertNotEqual(res_cls.returncode, 0)
        self.assertIn("TestPlainPytestClass", res_cls.stderr)

    def test_gate_filter_requires_real_non_skipped_execution(self):
        alpha = (
            "import unittest\n"
            "class AlphaTests(unittest.TestCase):\n"
            "    def test_alpha_ok(self): self.assertTrue(True)\n"
            "    @unittest.skip('filtered skip reason')\n"
            "    def test_skipped_only(self): self.fail('unreachable')\n"
        )
        beta = (
            "import unittest\n"
            "class BetaTests(unittest.TestCase):\n"
            "    def test_beta_ok(self): self.assertTrue(True)\n"
        )
        files = {"test_alpha.py": alpha, "test_beta.py": beta}

        res_none = self._run_gate(files, argv=["-k", "__no_matching_test__"])
        self.assertNotEqual(res_none.returncode, 0)
        self.assertIn("ran 0 non-skipped tests", res_none.stderr)

        res_skip = self._run_gate(files, argv=["-k", "test_skipped_only"])
        self.assertNotEqual(res_skip.returncode, 0)
        self.assertIn("filtered skip reason", res_skip.stderr)
        self.assertIn("ran 0 non-skipped tests", res_skip.stderr)

        res_ok = self._run_gate(files, argv=["-k", "test_alpha_ok"])
        self.assertEqual(res_ok.returncode, 0, res_ok.stderr)

    def test_discovery_is_inert_and_preserves_env(self):
        snippet = """
import os, sys, unittest
from pathlib import Path

root = Path(sys.argv[1])
before = {k: os.environ.get(k) for k in ("HOME", "CODEX_HOME", "TARK_PAT", "C2_URL")}
suite = unittest.TestLoader().discover(
    start_dir=str(root / "tests"), pattern="test_tark_cli.py", top_level_dir=str(root),
)
assert suite.countTestCases() == 0, f"expected 0 discovered cases, got {suite.countTestCases()}"
after = {k: os.environ.get(k) for k in before}
assert after == before, f"env mutated during discovery: {before!r} -> {after!r}"
assert "tark_cli" not in sys.modules, "discovery imported tark_cli"
"""
        env = os.environ.copy()
        env.update({
            "HOME": "/tmp/sentinel-home", "CODEX_HOME": "/tmp/sentinel-codex",
            "TARK_PAT": "sentinel-pat", "C2_URL": "https://sentinel.invalid",
        })
        res = subprocess.run(
            [sys.executable, "-c", snippet, str(ROOT)],
            cwd=str(ROOT), env=env, capture_output=True, text=True, check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)


if __name__ == "__main__":
    unittest.main()
