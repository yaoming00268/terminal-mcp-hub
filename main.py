from __future__ import annotations

import os
import sys


def _ensure_stdio() -> None:
    """Under pythonw.exe, sys.stdout/sys.stderr are None, which crashes uvicorn logging."""
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")


def main() -> int:
    _ensure_stdio()
    from gui import run_gui

    return run_gui()


if __name__ == "__main__":
    raise SystemExit(main())
