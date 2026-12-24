#!/usr/bin/env bash
# Build dist/BreezeBot-<version>-<arch>.AppImage from the PyInstaller folder.
#
#   pip install . -r packaging/requirements-build.txt
#   packaging/linux/build-appimage.sh
#
# Needs network access: appimagetool is downloaded once (pinned version,
# checked against the checksum below, kept in the build directory), and
# appimagetool in turn downloads the small runtime it puts at the front of
# every AppImage. Set APPIMAGETOOL to use a copy you already have.
#
# See common.sh for the other environment variables this honours.
set -euo pipefail
# shellcheck source=packaging/linux/common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

APPIMAGETOOL_VERSION=1.9.1
case $(uname -m) in
    x86_64)
        ARCH=x86_64
        APPIMAGETOOL_SHA256=ed4ce84f0d9caff66f50bcca6ff6f35aae54ce8135408b3fa33abfc3cb384eb0
        ;;
    aarch64)
        ARCH=aarch64
        APPIMAGETOOL_SHA256=f0837e7448a0c1e4e650a93bb3e85802546e60654ef287576f46c71c126a9158
        ;;
    *) die "no appimagetool build for $(uname -m)" ;;
esac

# Sets TOOL to the path of appimagetool, downloading it first if needed.
# Called directly, never as $(...): bash switches `set -e` off inside a
# command substitution, and a failed checksum must stop the build.
find_appimagetool() {
    if [ -n "${APPIMAGETOOL:-}" ]; then
        [ -x "$APPIMAGETOOL" ] || die "APPIMAGETOOL=$APPIMAGETOOL is not an executable file"
        TOOL=$APPIMAGETOOL
        return
    fi
    TOOL=$BUILD_DIR/tools/appimagetool-$APPIMAGETOOL_VERSION-$ARCH.AppImage
    if [ ! -x "$TOOL" ]; then
        mkdir -p "$(dirname "$TOOL")"
        curl -fsSL --retry 3 -o "$TOOL.part" \
            "https://github.com/AppImage/appimagetool/releases/download/$APPIMAGETOOL_VERSION/appimagetool-$ARCH.AppImage" ||
            die "could not download appimagetool $APPIMAGETOOL_VERSION"
        if ! echo "$APPIMAGETOOL_SHA256  $TOOL.part" | sha256sum --check --quiet -; then
            rm -f "$TOOL.part"
            die "the downloaded appimagetool does not match its pinned checksum"
        fi
        chmod +x "$TOOL.part"
        mv "$TOOL.part" "$TOOL"
    fi
}

ensure_bundle
find_app_icon
find_appimagetool

APPDIR=$BUILD_DIR/BreezeBot.AppDir
ICON_DIR=usr/share/icons/hicolor/${ICON_SIZE}x${ICON_SIZE}/apps
rm -rf "$APPDIR"
mkdir -p "$APPDIR/usr/bin" "$APPDIR/usr/lib" "$APPDIR/usr/share/applications" "$APPDIR/$ICON_DIR"

cp -a "$BUNDLE_DIR" "$APPDIR/usr/lib/breezebot"
ln -s ../lib/breezebot/breezebot-desktop "$APPDIR/usr/bin/breezebot-desktop"
ln -s ../lib/breezebot/nightcool "$APPDIR/usr/bin/nightcool"
install -m 0755 "$LINUX_DIR/AppRun" "$APPDIR/AppRun"
# appimagetool wants the desktop file and its icon at the top of the AppDir;
# the usr/share copies are what desktop integration tools install.
install -m 0644 "$LINUX_DIR/breezebot.desktop" "$APPDIR/breezebot.desktop"
install -m 0644 "$LINUX_DIR/breezebot.desktop" "$APPDIR/usr/share/applications/breezebot.desktop"
install -m 0644 "$ICON_PATH" "$APPDIR/breezebot.png"
install -m 0644 "$ICON_PATH" "$APPDIR/$ICON_DIR/breezebot.png"
ln -s breezebot.png "$APPDIR/.DirIcon"
chmod -R u+rwX,go+rX,go-w "$APPDIR"

mkdir -p "$DIST_DIR"
OUT=$DIST_DIR/BreezeBot-$VERSION-$ARCH.AppImage
rm -f "$OUT"
# appimagetool is itself an AppImage. Extract-and-run lets it work where
# FUSE is missing (CI runners, containers). No AppStream metadata is shipped,
# so there is nothing for it to validate.
ARCH=$ARCH APPIMAGE_EXTRACT_AND_RUN=1 "$TOOL" --no-appstream "$APPDIR" "$OUT"
chmod +x "$OUT"
echo "Built $OUT"
