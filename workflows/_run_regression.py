"""Child process entry point for a single original unittest file."""

import importlib.util
import sys
import traceback
import unittest
from pathlib import Path


def main(test_file: Path) -> int:
    sys.path[:0] = [str(Path.cwd()), str(test_file.resolve().parent)]
    name = ".".join(test_file.with_suffix("").parts)
    spec = importlib.util.spec_from_file_location(name, test_file)
    if spec is None or spec.loader is None:
        raise ValueError(f"Cannot load test file {test_file}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    try:
        spec.loader.exec_module(module)
    except (ImportError, SyntaxError):
        traceback.print_exc()
        return 2
    suite = unittest.defaultTestLoader.loadTestsFromModule(module)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    if result.errors or result.unexpectedSuccesses or not result.testsRun:
        return 2
    if result.failures:
        return 1
    if result.testsRun == len(result.skipped):
        return 2
    return 0


if __name__ == "__main__":
    try:
        code = main(Path(sys.argv[1]))
        _ = Path(sys.argv[2]).write_text(str(code), encoding="ascii")
    except (Exception, SystemExit) as exc:
        traceback.print_exc()
        raise SystemExit(2) from exc
    sys.exit(code)
