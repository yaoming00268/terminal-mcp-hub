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
    try:
        from gui import run_gui

        return run_gui()
    except Exception:
        import ctypes
        import traceback
        from pathlib import Path

        tb = traceback.format_exc()
        err_file = Path(__file__).resolve().parent / "startup_error.log"
        try:
            err_file.write_text(tb, encoding="utf-8")
        except Exception:
            pass
        if os.name == "nt":
            try:
                ctypes.windll.user32.MessageBoxW(
                    0,
                    f"Terminal MCP Hub failed to start.\n\nSee: {err_file}\n\n{tb[-800:]}",
                    "Terminal MCP Hub Startup Error",
                    0x10,
                )
            except Exception:
                pass
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
