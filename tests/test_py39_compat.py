"""Python 3.9 compatibility checks for tark_cli.py."""
import ast
import unittest
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent


class TarkCliPy39CompatTests(unittest.TestCase):
    def test_tark_cli_keeps_future_annotations_import(self):
        """tark_cli.py uses PEP 604 `X | Y` annotations and must start on macOS Python 3.9."""
        tree = ast.parse((_ROOT / 'tark_cli.py').read_text(encoding='utf-8'))
        stmts = tree.body
        # Skip leading module docstring.
        if (stmts and isinstance(stmts[0], ast.Expr)
                and isinstance(stmts[0].value, ast.Constant)
                and isinstance(stmts[0].value.value, str)):
            stmts = stmts[1:]
        self.assertTrue(stmts, 'tark_cli.py has no statements after module docstring')
        first = stmts[0]
        self.assertIsInstance(first, ast.ImportFrom)
        self.assertEqual(first.module, '__future__')
        self.assertIn('annotations', [alias.name for alias in first.names])


if __name__ == '__main__':
    unittest.main()
