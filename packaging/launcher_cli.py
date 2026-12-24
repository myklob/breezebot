"""Entry script for the command line program inside the packaged app
(`nightcool`, `nightcool.exe`).

Same commands as the pip-installed `nightcool`. The .deb's systemd service
and `BreezeBot.AppImage <command>` both run this.
"""
from nightcool.cli import app

if __name__ == "__main__":
    app()
