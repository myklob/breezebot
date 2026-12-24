#!/usr/bin/env bash
# Build the macOS app with Briefcase:
#   dist/BreezeBot-<version>-macos-<arch>.dmg
#
#   pip install -r packaging/macos/requirements-build.txt
#   packaging/macos/build-app.sh
#
# Runs on macOS only, and needs network access: Briefcase downloads its app
# template and a Python runtime, and pip the dependencies. The unpacked app
# is left in packaging/macos/build/breezebot/macos/app/BreezeBot.app.
#
# The app is ad-hoc signed, not notarized: there is no Apple Developer
# identity in this project. docs/INSTALL.md tells users how to open it.
#
# Environment:
#   BREEZEBOT_DIST_DIR  where the .dmg is written (default: <repo>/dist)
#   PYTHON              interpreter with the build requirements (default: python3)
set -euo pipefail

HERE=$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)
REPO_ROOT=$(cd "$HERE/../.." && pwd)
DIST_DIR=${BREEZEBOT_DIST_DIR:-$REPO_ROOT/dist}
PYTHON=${PYTHON:-python3}

die() {
    echo "error: $*" >&2
    exit 1
}

[ "$(uname -s)" = Darwin ] || die "the macOS app can only be built on macOS"

VERSION=$(sed -n "s/^__version__ *= *[\"']\([^\"']*\)[\"'].*/\1/p" "$REPO_ROOT/src/nightcool/__init__.py")
[ -n "$VERSION" ] || die "could not read __version__ from src/nightcool/__init__.py"

# Briefcase reads the pyproject.toml of the directory it is run from.
cd "$HERE"

# Start clean: with --no-input Briefcase keeps an existing bundle rather than
# overwrite it, which would quietly package the previous build.
rm -rf build/breezebot dist

"$PYTHON" "$REPO_ROOT/packaging/appicon.py" --icns build/icon/breezebot.icns >/dev/null

# The version is single-sourced in the package, so it is handed over here
# instead of being repeated in pyproject.toml. Every step needs it.
set -- --no-input -C "version=\"$VERSION\""
"$PYTHON" -m briefcase create macOS app "$@"
"$PYTHON" -m briefcase build macOS app "$@"
"$PYTHON" -m briefcase package macOS app --adhoc-sign "$@"

mkdir -p "$DIST_DIR"
OUT=$DIST_DIR/BreezeBot-$VERSION-macos-$(uname -m).dmg
mv "dist/BreezeBot-$VERSION.dmg" "$OUT"
echo "Built $OUT"
