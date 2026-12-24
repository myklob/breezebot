#!/usr/bin/env bash
# BreezeBot installer for people who are happy with a terminal (Linux, macOS).
#
#   curl -fsSL https://raw.githubusercontent.com/myklob/breezebot/main/install.sh | bash
#   ./install.sh [--service] [--uninstall]
#
# Puts BreezeBot in a private virtualenv and links the `breezebot` and
# `nightcool` commands into ~/.local/bin. No sudo, and nothing is written
# outside your home directory. Running it again upgrades in place.
#
# docs/INSTALL.md covers the other ways to install (desktop apps, .deb).
set -euo pipefail

REPO_URL=https://github.com/myklob/breezebot
MIN_PYTHON=3.11
COMMANDS="breezebot nightcool"
SERVICE=breezebot.service

usage() {
    cat <<EOF
Usage: install.sh [--service] [--uninstall]

  (no options)   Install BreezeBot, or upgrade the copy this script installed.
  --service      Linux: also install and start a systemd user service that
                 runs \`nightcool run\` (the polling loop and the web app).
  --uninstall    Remove the commands, the virtualenv and the service.
                 Your settings and history are kept.
  -h, --help     Show this help.

Environment:
  BREEZEBOT_SOURCE   What to install: a checkout, a wheel, or anything else
                     pip accepts. Default: $REPO_URL at BREEZEBOT_REF.
  BREEZEBOT_REF      Branch or tag to install from GitHub (default: main).
  BREEZEBOT_PREFIX   Where the virtualenv goes (default: ~/.local/share/breezebot).
  BREEZEBOT_BIN_DIR  Where the commands are linked (default: ~/.local/bin).
  BREEZEBOT_PYTHON   Python to use (default: the first Python $MIN_PYTHON+ found).
EOF
}

say() { printf '%s\n' "$*"; }
warn() { printf 'warning: %s\n' "$*" >&2; }
die() {
    printf 'error: %s\n' "$*" >&2
    exit 1
}

python_is_new_enough() {
    "$1" -c 'import sys
want = tuple(int(part) for part in sys.argv[1].split("."))
raise SystemExit(0 if sys.version_info[:2] >= want else 1)' "$MIN_PYTHON" >/dev/null 2>&1
}

# Prints the interpreter to build the virtualenv with.
find_python() {
    local candidate
    if [ -n "${BREEZEBOT_PYTHON:-}" ]; then
        command -v "$BREEZEBOT_PYTHON" >/dev/null 2>&1 || die "BREEZEBOT_PYTHON=$BREEZEBOT_PYTHON was not found"
        python_is_new_enough "$BREEZEBOT_PYTHON" || die "BREEZEBOT_PYTHON=$BREEZEBOT_PYTHON is not Python $MIN_PYTHON or newer"
        say "$BREEZEBOT_PYTHON"
        return
    fi
    # `python3` first: it is the one most likely to have its venv module installed.
    for candidate in python3 python3.14 python3.13 python3.12 python3.11 python; do
        if command -v "$candidate" >/dev/null 2>&1 && python_is_new_enough "$candidate"; then
            say "$candidate"
            return
        fi
    done
    die "BreezeBot needs Python $MIN_PYTHON or newer and none was found.
Install it (Debian/Ubuntu: apt install python3 python3-venv; macOS: brew install python,
or https://www.python.org/downloads/) and run this again, or point BREEZEBOT_PYTHON at one."
}

# A virtualenv that still works is kept, so an upgrade only replaces packages.
# One left broken by an operating system upgrade is rebuilt.
ensure_venv() {
    if [ -x "$VENV/bin/python" ] && python_is_new_enough "$VENV/bin/python" \
        && "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
        return
    fi
    local python
    python=$(find_python)
    "$python" -c 'import venv, ensurepip' >/dev/null 2>&1 || die "$python cannot create virtualenvs.
On Debian and Ubuntu install the missing piece with: apt install python3-venv"
    say "Creating a virtualenv in $VENV ($("$python" --version 2>&1))"
    mkdir -p "$PREFIX"
    "$python" -m venv --clear "$VENV"
}

install_package() {
    local source=$1 wheel name
    WHEEL_DIR=$(mktemp -d)
    trap 'rm -rf "$WHEEL_DIR"' EXIT

    say "Installing BreezeBot from $source (this can take a minute)"
    # Build the wheel first: if that fails, the working install is untouched.
    "$VENV/bin/python" -m pip wheel --quiet --no-deps --wheel-dir "$WHEEL_DIR" "$source"
    wheel=$(find "$WHEEL_DIR" -name '*.whl' | head -n 1)
    [ -n "$wheel" ] || die "pip did not produce a wheel from $source"
    # The first command brings in new or changed dependencies. pip skips a
    # wheel whose version number is already installed, and a branch can move
    # without its version changing, so the second replaces the package itself.
    "$VENV/bin/python" -m pip install --quiet --upgrade "$wheel"
    "$VENV/bin/python" -m pip install --quiet --no-deps --force-reinstall "$wheel"

    for name in $COMMANDS; do
        [ -x "$VENV/bin/$name" ] || die "$source did not provide the '$name' command.
It is either not BreezeBot or a version from before this installer existed."
    done
}

link_commands() {
    local name link
    mkdir -p "$BIN_DIR"
    for name in $COMMANDS; do
        link=$BIN_DIR/$name
        if [ -e "$link" ] && [ ! -L "$link" ]; then
            warn "$link exists and is not a link, so it was left alone. Remove it and run this again, or use $VENV/bin/$name."
            continue
        fi
        ln -sfn "$VENV/bin/$name" "$link"
    done
}

# The per-user folder the app keeps config.yaml and state.json in. Asking
# the installed package keeps this in step with nightcool/paths.py.
data_dir() {
    "$VENV/bin/python" -c 'from nightcool.paths import user_data_dir; print(user_data_dir())'
}

# Makes a path safe inside a quoted value in a unit file, where % and $ are special.
unit_escape() {
    printf '%s' "$1" | sed -e 's/%/%%/g' -e 's/\$/$$/g'
}

install_service() {
    local home
    # `nightcool run` writes a starter config there on its first start.
    home=$(data_dir)

    mkdir -p "$UNIT_DIR"
    cat > "$UNIT_DIR/$SERVICE" <<EOF
# Written by BreezeBot's install.sh; \`install.sh --uninstall\` removes it.
[Unit]
Description=BreezeBot: when to open the windows for free night cooling
Documentation=$REPO_URL/blob/main/docs/INSTALL.md

[Service]
Environment="BREEZEBOT_HOME=$(unit_escape "$home")"
ExecStart="$(unit_escape "$VENV/bin/nightcool")" run
Restart=on-failure
RestartSec=10

[Install]
WantedBy=default.target
EOF

    # No user session bus over plain ssh or in a container; the unit is in
    # place either way and starts working once there is one.
    if ! systemctl --user daemon-reload >/dev/null 2>&1; then
        warn "Wrote $UNIT_DIR/$SERVICE but could not reach your systemd user session.
From a normal login run: systemctl --user enable --now $SERVICE"
        return
    fi
    systemctl --user enable "$SERVICE" >/dev/null
    # restart, not start: on an upgrade the running copy must pick up the new code.
    systemctl --user restart "$SERVICE"
    say "The service is running: systemctl --user status $SERVICE"
    say "To keep it running while you are logged out: loginctl enable-linger"
}

do_install() {
    local want_service=$1 source version

    if [ "$want_service" = 1 ]; then
        # Checked before anything is installed.
        [ "$(uname -s)" = Linux ] || die "--service sets up a systemd user service, which is Linux only.
On macOS run \`nightcool run\` yourself, or use the BreezeBot app."
        command -v systemctl >/dev/null 2>&1 || die "--service needs systemd, and systemctl was not found"
    fi
    if [ -n "${SUDO_USER:-}" ]; then
        warn "running under sudo installs BreezeBot for root, not for $SUDO_USER; sudo is not needed"
    fi

    source=${BREEZEBOT_SOURCE:-$REPO_URL/archive/${BREEZEBOT_REF:-main}.tar.gz}
    # pip reads a bare name as a package on PyPI, so make local paths unambiguous.
    if [ -d "$source" ]; then
        source=$(cd "$source" && pwd)
    elif [ -f "$source" ]; then
        source=$(cd "$(dirname "$source")" && pwd)/$(basename "$source")
    fi

    export PIP_DISABLE_PIP_VERSION_CHECK=1
    ensure_venv
    install_package "$source"
    link_commands
    version=$("$VENV/bin/breezebot" --version)
    say "Installed $version"

    if [ "$want_service" = 1 ]; then
        install_service
    elif [ -f "$UNIT_DIR/$SERVICE" ] && command -v systemctl >/dev/null 2>&1; then
        # Installed by an earlier run with --service: move it to the new code.
        systemctl --user try-restart "$SERVICE" >/dev/null 2>&1 || true
    fi

    case ":$PATH:" in
        *":$BIN_DIR:"*) ;;
        *) say "$BIN_DIR is not on your PATH. Add this to your shell profile:
  export PATH=\"$BIN_DIR:\$PATH\"" ;;
    esac
    if [ "$want_service" != 1 ]; then
        say "Next: \`breezebot run --open-browser\`, in the folder where its config.yaml should live."
    fi
}

do_uninstall() {
    local name link home=""

    if [ -x "$VENV/bin/python" ]; then
        home=$(data_dir 2>/dev/null || true)
    fi

    if [ -f "$UNIT_DIR/$SERVICE" ]; then
        if command -v systemctl >/dev/null 2>&1; then
            systemctl --user disable --now "$SERVICE" >/dev/null 2>&1 || true
        fi
        # `disable` needs the session bus; without it the link would be left behind.
        rm -f "$UNIT_DIR/$SERVICE" "$UNIT_DIR/default.target.wants/$SERVICE"
        if command -v systemctl >/dev/null 2>&1; then
            systemctl --user daemon-reload >/dev/null 2>&1 || true
        fi
        say "Removed the user service"
    fi

    for name in $COMMANDS; do
        link=$BIN_DIR/$name
        # Only the links this script made.
        if [ -L "$link" ] && [ "$(readlink "$link")" = "$VENV/bin/$name" ]; then
            rm -f "$link"
        fi
    done

    if [ -e "$VENV" ]; then
        [ -f "$VENV/pyvenv.cfg" ] || die "$VENV is not a virtualenv; not deleting it"
        rm -rf "$VENV"
    fi
    rmdir "$PREFIX" 2>/dev/null || true

    say "BreezeBot is uninstalled."
    if [ -n "$home" ] && [ -d "$home" ]; then
        say "Your settings and history are still in $home; delete that folder if you no longer want them."
    fi
}

main() {
    local action=install want_service=0

    while [ $# -gt 0 ]; do
        case $1 in
            --service) want_service=1 ;;
            --uninstall) action=uninstall ;;
            -h | --help)
                usage
                exit 0
                ;;
            *)
                usage >&2
                die "unknown option: $1"
                ;;
        esac
        shift
    done

    : "${HOME:?HOME is not set}"
    PREFIX=${BREEZEBOT_PREFIX:-${XDG_DATA_HOME:-$HOME/.local/share}/breezebot}
    BIN_DIR=${BREEZEBOT_BIN_DIR:-$HOME/.local/bin}
    VENV=$PREFIX/venv
    UNIT_DIR=${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user

    if [ "$action" = uninstall ]; then
        do_uninstall
    else
        do_install "$want_service"
    fi
}

# Everything runs from here, so a download cut off halfway executes nothing.
main "$@"
