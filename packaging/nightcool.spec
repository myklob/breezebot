# PyInstaller build of the BreezeBot desktop app. One spec for Windows, macOS
# and Linux; run it on the platform you are building for:
#
#   pip install . -r packaging/requirements-build.txt
#   pyinstaller --noconfirm packaging/nightcool.spec
#
# The result is the folder dist/BreezeBot, holding two programs that share
# one copy of Python and the libraries:
#
#   BreezeBot(.exe)   the double-click app (named breezebot-desktop on Linux).
#                     No console window; starts the polling loop and the web
#                     app and opens the browser. See nightcool/desktop.py.
#   nightcool(.exe)   the command line, same as the pip-installed `nightcool`.
#
# On macOS the same files are also assembled into dist/BreezeBot.app.
#
# docs/INSTALL.md describes how the folder is turned into the release
# downloads (zip, AppImage, .deb).

import importlib.util
import re
import runpy
import sys
from pathlib import Path

from PyInstaller.utils.hooks import collect_data_files, collect_submodules, copy_metadata

PACKAGING = Path(SPECPATH).resolve()
REPO = PACKAGING.parent
SRC = REPO / "src"
STATIC = SRC / "nightcool" / "web" / "static"

# Freeze the source next to this file, not whatever copy of nightcool happens
# to be installed (collect_submodules below looks the package up on sys.path).
sys.path.insert(0, str(SRC))
# run_path rather than import, which would leave a __pycache__ in packaging/.
find_icon = runpy.run_path(str(PACKAGING / "appicon.py"))["find_icon"]

IS_WINDOWS = sys.platform == "win32"
IS_MACOS = sys.platform == "darwin"

VERSION = re.search(
    r'^__version__\s*=\s*["\']([^"\']+)["\']',
    (SRC / "nightcool" / "__init__.py").read_text(encoding="utf-8"),
    re.MULTILINE,
).group(1)

DESKTOP_SCRIPT = PACKAGING / "launcher.py"
CLI_SCRIPT = PACKAGING / "launcher_cli.py"
# Windows and macOS show this name in Explorer, Finder and the task list;
# on Linux it matches the `breezebot-desktop` script a pip install provides.
DESKTOP_NAME = "BreezeBot" if (IS_WINDOWS or IS_MACOS) else "breezebot-desktop"

# PyInstaller converts the PNG to .ico / .icns itself when Pillow is installed.
# Linux executables carry no icon; the .desktop file names one instead.
_icon = find_icon(STATIC)
if _icon is None:
    print(f"WARNING: no icon found under {STATIC}; using PyInstaller's default")
ICON = str(_icon[0]) if _icon and (IS_WINDOWS or IS_MACOS) else None

# ---- what PyInstaller's import analysis cannot see -------------------------

hiddenimports = [
    # uvicorn picks its event loop, HTTP and websocket implementations by
    # name at startup ("uvicorn.loops.auto", "uvicorn.protocols.http.auto", ...).
    *collect_submodules("uvicorn"),
    # Starlette reaches its async backend the same way.
    "anyio._backends._asyncio",
    # `add_job(..., "interval")` resolves the trigger through an entry point.
    *collect_submodules("apscheduler"),
    # pydantic v2 loads most of its public names lazily.
    *collect_submodules("pydantic"),
    # Web push is imported only when a subscription exists.
    "pywebpush",
    "py_vapid",
    "http_ece",
    # Cheap insurance: every module of the app itself, however it is loaded.
    *collect_submodules("nightcool"),
]

datas = [
    # The whole web app, recursively, wherever its files end up being moved.
    # web/app.py looks for it next to its own module.
    (str(STATIC), "nightcool/web/static"),
    # Entry points live in the package metadata, not in the code.
    *copy_metadata("apscheduler"),
    # The CA bundle httpx verifies HTTPS against.
    *collect_data_files("certifi"),
]

# Windows has no system time zone database, so the app must carry one (it is
# a dependency there). Elsewhere it is bundled when the build environment has
# it, which keeps the packages working on minimal systems without tzdata.
if importlib.util.find_spec("tzdata") is not None:
    hiddenimports += collect_submodules("tzdata")
    datas += collect_data_files("tzdata")
elif IS_WINDOWS:
    raise SystemExit("tzdata is not installed; run `pip install .` first")

# ---- build -----------------------------------------------------------------

a = Analysis(
    [str(DESKTOP_SCRIPT), str(CLI_SCRIPT)],
    pathex=[str(SRC)],
    binaries=[],
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    runtime_hooks=[str(PACKAGING / "rthook_frozen_env.py")],
    # Build tools that optional imports would otherwise drag into the app:
    # Pillow (here for the icon; pygments can render images with it) and
    # setuptools (a PyInstaller dependency; cffi can compile with it).
    excludes=["PIL", "setuptools", "pkg_resources", "_distutils_hack", "tkinter"],
)
pyz = PYZ(a.pure)


def scripts_for(entry: Path) -> list:
    """`a.scripts` with only one of the two entry scripts left in.

    A single analysis keeps both programs on exactly the same set of
    modules. Its script list holds PyInstaller's bootstrap and runtime hooks
    followed by every entry script; an executable must run just one of them.
    """
    other = (CLI_SCRIPT if entry == DESKTOP_SCRIPT else DESKTOP_SCRIPT).stem
    scripts = [s for s in a.scripts if s[0] != other]
    assert len(scripts) == len(a.scripts) - 1, [s[0] for s in a.scripts]
    return scripts


desktop_exe = EXE(
    pyz,
    scripts_for(DESKTOP_SCRIPT),
    [],
    exclude_binaries=True,
    name=DESKTOP_NAME,
    console=False,
    icon=ICON,
    upx=False,
)
cli_exe = EXE(
    pyz,
    scripts_for(CLI_SCRIPT),
    [],
    exclude_binaries=True,
    name="nightcool",
    console=True,
    icon=ICON,
    upx=False,
)
# The desktop program goes first: the macOS bundle takes the first executable
# as the one to launch.
coll = COLLECT(
    desktop_exe,
    cli_exe,
    a.binaries,
    a.datas,
    upx=False,
    name="BreezeBot",
)

if IS_MACOS:
    app = BUNDLE(
        coll,
        name="BreezeBot.app",
        icon=ICON,
        bundle_identifier="io.github.myklob.breezebot",
        version=VERSION,
        info_plist={
            "CFBundleDisplayName": "BreezeBot",
            # There is no window: the UI is a browser tab. Without this the
            # Dock icon would bounce and then show the app as not responding.
            "LSUIElement": True,
            # BUNDLE would mark the app background-only because the folder
            # also holds the console program.
            "LSBackgroundOnly": False,
            "NSHighResolutionCapable": True,
        },
    )
