"""Read native provider settings only from the mounted worker profile."""

import os
import sys
from pathlib import Path


def main() -> None:
    origin, *command = sys.argv[1:]
    token = Path.home() / ".gemini" / "api-key"
    if token.exists():
        if token.is_symlink() or not token.is_file() or token.stat().st_mode & 0o077:
            raise ValueError("Gemini api-key must be a private regular file")
        os.environ["GEMINI_API_KEY"] = token.read_text().strip()
    if origin:
        os.environ["GOOGLE_GEMINI_BASE_URL"] = origin
    os.execv(command[0], command)


if __name__ == "__main__":
    main()
