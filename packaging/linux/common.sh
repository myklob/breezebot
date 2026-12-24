# shellcheck shell=bash
# Shared setup for build-appimage.sh and build-deb.sh. Sourced, not run.
#
# Environment:
#   BREEZEBOT_BUNDLE     an already built PyInstaller folder (dist/BreezeBot) to
#                        package as it is. Without it the folder is rebuilt
#                        first, so a package never ships a stale build by accident.
#   BREEZEBOT_DIST_DIR   where the packages are written (default: <repo>/dist)
#   BREEZEBOT_BUILD_DIR  scratch space (default: <repo>/build/linux)
#   PYTHON               interpreter that has PyInstaller and the app's
#                        dependencies installed (default: python3)

LINUX_DIR=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$LINUX_DIR/../.." && pwd)
DIST_DIR=${BREEZEBOT_DIST_DIR:-$REPO_ROOT/dist}
BUILD_DIR=${BREEZEBOT_BUILD_DIR:-$REPO_ROOT/build/linux}
PYTHON=${PYTHON:-python3}

die() {
    echo "error: $*" >&2
    exit 1
}

VERSION=$(sed -n "s/^__version__ *= *[\"']\([^\"']*\)[\"'].*/\1/p" "$REPO_ROOT/src/nightcool/__init__.py")
[ -n "$VERSION" ] || die "could not read __version__ from src/nightcool/__init__.py"

# Sets BUNDLE_DIR to the PyInstaller folder to package.
ensure_bundle() {
    if [ -n "${BREEZEBOT_BUNDLE:-}" ]; then
        [ -d "$BREEZEBOT_BUNDLE" ] || die "BREEZEBOT_BUNDLE=$BREEZEBOT_BUNDLE is not a directory"
        BUNDLE_DIR=$(cd "$BREEZEBOT_BUNDLE" && pwd)
    else
        "$PYTHON" -m PyInstaller --noconfirm \
            --distpath "$DIST_DIR" --workpath "$BUILD_DIR/pyinstaller" \
            "$REPO_ROOT/packaging/nightcool.spec"
        BUNDLE_DIR=$DIST_DIR/BreezeBot
    fi
    if [ ! -x "$BUNDLE_DIR/nightcool" ] || [ ! -x "$BUNDLE_DIR/breezebot-desktop" ]; then
        die "$BUNDLE_DIR is not a BreezeBot PyInstaller folder"
    fi
    # A bundle built from another checkout must not go out under this version.
    local reported
    reported=$("$BUNDLE_DIR/nightcool" --version)
    case $reported in
        *" $VERSION") ;;
        *) die "the bundle reports '$reported' but this checkout is version $VERSION" ;;
    esac
}

# Sets ICON_PATH and ICON_SIZE (pixels) from the web app's own icon.
find_app_icon() {
    local found
    found=$("$PYTHON" "$REPO_ROOT/packaging/appicon.py") || die "no app icon found"
    # Both are read by the scripts that source this file.
    # shellcheck disable=SC2034
    ICON_SIZE=${found%% *}
    # shellcheck disable=SC2034
    ICON_PATH=${found#* }
}
