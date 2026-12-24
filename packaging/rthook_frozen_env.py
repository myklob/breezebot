"""PyInstaller runtime hook: runs before the app in every packaged program.

Fixes two things about the process a frozen build starts in. Neither
applies to a normal `pip install`, which is why they live here and not in
the package.
"""
import os
import sys

# A windowed Windows program has no stdout or stderr at all (both are None).
# uvicorn's log setup calls `.isatty()` on them and would crash at startup.
for _name in ("stdout", "stderr"):
    if getattr(sys, _name) is None:
        setattr(sys, _name, open(os.devnull, "w", encoding="utf-8"))

# On Linux the bootloader points LD_LIBRARY_PATH at the bundled libraries.
# This process has read that already, so changing it here does not affect
# us, but anything we start (xdg-open, then the browser) would inherit it
# and load our copies of libssl, libz and friends instead of the system's.
if sys.platform.startswith("linux"):
    _original = os.environ.get("LD_LIBRARY_PATH_ORIG")
    if _original is None:
        os.environ.pop("LD_LIBRARY_PATH", None)
    else:
        os.environ["LD_LIBRARY_PATH"] = _original
