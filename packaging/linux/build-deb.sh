#!/usr/bin/env bash
# Build dist/breezebot_<version>_<arch>.deb from the PyInstaller folder.
#
#   pip install . -r packaging/requirements-build.txt
#   packaging/linux/build-deb.sh
#
# What the package installs:
#   /opt/breezebot/                           the PyInstaller folder, unchanged
#   /usr/bin/nightcool, /usr/bin/breezebot    the command line
#   /usr/bin/breezebot-desktop                the double-click app
#   /usr/lib/systemd/system/breezebot.service from deploy/systemd/
#   /usr/share/applications, /usr/share/icons the menu entry
# and, from the maintainer scripts in debian/, the `breezebot` system user
# whose service keeps its data in /var/lib/breezebot.
#
# See common.sh for the environment variables this honours.
set -euo pipefail
# shellcheck source=packaging/linux/common.sh
. "$(dirname "${BASH_SOURCE[0]}")/common.sh"

command -v dpkg-deb >/dev/null || die "dpkg-deb not found; build the .deb on Debian or Ubuntu"

ARCH=$(dpkg --print-architecture)
# Debian sorts 0.3.0~rc1 before 0.3.0; Python's 0.3.0rc1 would sort after it.
DEB_VERSION=$(printf '%s\n' "$VERSION" | sed -E 's/\.?(a|b|rc|dev)([0-9]+)/~\1\2/g')

ensure_bundle
find_app_icon

ROOT=$BUILD_DIR/deb/breezebot_${DEB_VERSION}_$ARCH
ICON_DIR=usr/share/icons/hicolor/${ICON_SIZE}x${ICON_SIZE}/apps
rm -rf "$ROOT"
mkdir -p "$ROOT/DEBIAN" "$ROOT/opt" "$ROOT/usr/bin" "$ROOT/usr/lib/systemd/system" \
    "$ROOT/usr/share/applications" "$ROOT/$ICON_DIR" "$ROOT/usr/share/doc/breezebot"

cp -a "$BUNDLE_DIR" "$ROOT/opt/breezebot"
ln -s /opt/breezebot/nightcool "$ROOT/usr/bin/nightcool"
ln -s /opt/breezebot/nightcool "$ROOT/usr/bin/breezebot"
ln -s /opt/breezebot/breezebot-desktop "$ROOT/usr/bin/breezebot-desktop"
install -m 0644 "$REPO_ROOT/deploy/systemd/breezebot.service" "$ROOT/usr/lib/systemd/system/breezebot.service"
install -m 0644 "$LINUX_DIR/breezebot.desktop" "$ROOT/usr/share/applications/breezebot.desktop"
install -m 0644 "$ICON_PATH" "$ROOT/$ICON_DIR/breezebot.png"
install -m 0644 "$REPO_ROOT/LICENSE" "$ROOT/usr/share/doc/breezebot/copyright"

# Normal permissions whatever umask the build ran under.
chmod -R u+rwX,go+rX,go-w "$ROOT"

for script in postinst prerm postrm; do
    install -m 0755 "$LINUX_DIR/debian/$script" "$ROOT/DEBIAN/$script"
done

# Lets `dpkg --verify breezebot` detect damaged files.
(cd "$ROOT" && find . -type f ! -path './DEBIAN/*' -printf '%P\0' | LC_ALL=C sort -z | xargs -0 md5sum > DEBIAN/md5sums)

# The folder bundles every library except glibc, and may use anything in the
# glibc it was built against.
LIBC_VERSION=$(getconf GNU_LIBC_VERSION | awk '{print $2}')
INSTALLED_KB=$(du -sk --exclude=DEBIAN "$ROOT" | cut -f1)
sed -e "s/@VERSION@/$DEB_VERSION/" \
    -e "s/@ARCH@/$ARCH/" \
    -e "s/@INSTALLED_SIZE@/$INSTALLED_KB/" \
    -e "s/@LIBC_VERSION@/$LIBC_VERSION/" \
    "$LINUX_DIR/debian/control.in" > "$ROOT/DEBIAN/control"

mkdir -p "$DIST_DIR"
OUT=$DIST_DIR/breezebot_${DEB_VERSION}_$ARCH.deb
# Files owned by root without needing fakeroot. xz rather than Ubuntu's
# default zstd, which older dpkg versions cannot unpack.
dpkg-deb --root-owner-group -Zxz --build "$ROOT" "$OUT"
echo "Built $OUT"
