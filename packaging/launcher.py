"""Entry script for the packaged desktop app (BreezeBot.exe, BreezeBot.app,
breezebot-desktop).

Everything the app does on a double-click lives in `nightcool.desktop`:
where the config and state are kept, first-run setup, opening the browser.
This file only exists because PyInstaller needs a script to start from.
"""
import sys

from nightcool.desktop import main

if __name__ == "__main__":
    sys.exit(main())
