"""Build the dashboard and run the complete regression suite from the repository root."""

import os
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from api import main as api


def main() -> bool:
    with tempfile.TemporaryDirectory(prefix="aios-acceptance-") as directory:
        root = Path(directory)
        dist = root / "dist"
        _ = subprocess.run(
            ["npm", "--prefix", "dashboard", "run", "build", "--", "--outDir", str(dist)],
            check=True,
        )
        with (
            patch.object(api, "DASHBOARD_DIR", dist),
            patch.dict(os.environ, {"AIOS_STATE_DIR": str(root / "state")}),
        ):
            suite = unittest.defaultTestLoader.discover("tests", pattern="*.py", top_level_dir=".")
            return unittest.TextTestRunner(verbosity=2).run(suite).wasSuccessful()


if __name__ == "__main__":
    raise SystemExit(0 if main() else 1)
