"""What BreezeBot.app runs.

Briefcase starts an app with `python -m <app name>` and needs that module
among the app's own sources. The real program is the `nightcool` package,
installed into the bundle as a dependency; this hands over to its desktop
entry point, the same one packaging/launcher.py uses for the other builds.
"""
import sys

from nightcool.desktop import main

if __name__ == "__main__":
    sys.exit(main())
