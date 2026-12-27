# Installing BreezeBot on your own computer

This page covers running BreezeBot yourself: the desktop apps, the Linux
packages, the terminal installer and the Python package. None of them needs
an account. (The hosted version is a different thing; see the README.)

Downloads will be on the
[releases page](https://github.com/myklob/breezebot/releases). **No release
has been published yet.** Until then, use
[install.sh](#linux-and-macos-installsh), or
[build the package yourself](#building-the-packages).

| You have | Download | Section |
|---|---|---|
| Windows 10 or 11, 64-bit | `BreezeBot-<version>-windows-x64.zip` | [Windows](#windows) |
| A Mac with Apple Silicon, macOS 11 or newer | `BreezeBot-<version>-macos-arm64.dmg` | [macOS](#macos) |
| A Linux desktop (x86-64) | `BreezeBot-<version>-x86_64.AppImage` | [AppImage](#linux-appimage) |
| Debian or Ubuntu (x86-64), and you want it always on | `breezebot_<version>_amd64.deb` | [.deb](#debian-and-ubuntu-deb) |
| Linux or macOS and a terminal; a Raspberry Pi; an Intel Mac | nothing, run `install.sh` | [install.sh](#linux-and-macos-installsh) |
| Your own Python setup | `nightcool-<version>-py3-none-any.whl` or `nightcool-<version>.tar.gz` | [pip](#pip) |

Each release also has a `SHA256SUMS` file; see
[Checking a download](#checking-a-download).

## How the desktop app behaves

The Windows, macOS and AppImage downloads, and the menu entry the .deb adds,
all start the same program:

- It has no window of its own. It starts in the background and opens the
  app in your browser at <http://127.0.0.1:8765>. The first time, the app
  asks for your address and walks you through setup.
- It keeps running after you close the browser tab. That is the point: it
  checks the forecast every 15 minutes and sends the notifications.
- Starting it again while it is running only opens the browser on the copy
  that is already there.
- To stop it, open the app and choose **Settings > About > Quit BreezeBot**.
  There is no tray icon. If the page won't open, each section below has
  another way.
- It does not update itself. To upgrade, install the newer download as
  described in each section. Your settings are kept separately from the
  program (see [Where your data lives](#where-your-data-lives)), so
  replacing the program never touches them.

## Windows

1. Unzip `BreezeBot-<version>-windows-x64.zip` somewhere you can keep it,
   for example `%LOCALAPPDATA%\Programs`. You get a `BreezeBot` folder.
2. Open the folder and double-click `BreezeBot.exe`. Keep the file inside
   its folder: it needs the `_internal` folder next to it.

The program is not code-signed, so Windows SmartScreen may show "Windows
protected your PC" the first time. Choose **More info**, then **Run anyway**.

The same folder holds `nightcool.exe`, the command line (run
`nightcool.exe --help` in a terminal).

- **Start it with Windows:** press Win+R, enter `shell:startup`, and put a
  shortcut to `BreezeBot.exe` in the folder that opens.
- **Stop it:** Settings > About > **Quit BreezeBot**. If that isn't possible:
  Task Manager, find BreezeBot, **End task**.
- **Upgrade:** stop it, delete the old `BreezeBot` folder, unzip the new one
  in its place, start it.
- **Uninstall:** stop it and delete the folder. To remove your settings and
  history as well, delete `%APPDATA%\BreezeBot`.

## macOS

1. Open `BreezeBot-<version>-macos-arm64.dmg` and drag BreezeBot to
   Applications.
2. Open BreezeBot from Applications.

The app is not notarized by Apple, so the first launch is blocked. Open
**System Settings > Privacy & Security**, scroll down to the message about
BreezeBot and choose **Open Anyway**. (On macOS 14 and older, Control-click
the app and choose **Open** instead.) You only do this once per version.

BreezeBot shows no Dock icon, because the browser tab is its window. If you
open it while it is already running and nothing visible happens, go to
<http://127.0.0.1:8765> in your browser; a bookmark is the easy way back.

The download is for Apple Silicon. On an Intel Mac use
[install.sh](#linux-and-macos-installsh).

- **Start it at login:** System Settings > General > Login Items, add
  BreezeBot.
- **Stop it:** Settings > About > **Quit BreezeBot**. If that isn't possible:
  Activity Monitor, find BreezeBot, **Quit**.
- **Upgrade:** stop it, then drag the new version to Applications and
  replace the old one.
- **Uninstall:** stop it and move the app to the Trash. To remove your
  settings and history as well, delete
  `~/Library/Application Support/BreezeBot`.

## Linux: AppImage

```bash
chmod +x BreezeBot-<version>-x86_64.AppImage
./BreezeBot-<version>-x86_64.AppImage
```

Or mark it executable in your file manager and double-click it.

One file, nothing installed, no root. It needs an x86-64 system with glibc
2.35 or newer (Ubuntu 22.04, Debian 12, Fedora 36, or anything more recent).
Everything else, Python included, is inside the file.

Given arguments, the same file is the command line:

```bash
./BreezeBot-<version>-x86_64.AppImage --version
./BreezeBot-<version>-x86_64.AppImage --help
```

An AppImage mounts itself with FUSE, which desktop systems have. Where FUSE
is missing (containers, some minimal servers) run it with
`APPIMAGE_EXTRACT_AND_RUN=1` set; it then unpacks itself to a temporary
folder each time.

- **Start it at login:** add the file to your desktop's startup applications.
  For something that should run whether or not you are logged in, use the
  .deb or `install.sh --service` instead.
- **Stop it:** Settings > About > **Quit BreezeBot**, or
  `pkill -f breezebot-desktop`.
- **Upgrade:** stop it and replace the file with the new one.
- **Uninstall:** stop it and delete the file. To remove your settings and
  history as well, delete `~/.config/breezebot`.

## Debian and Ubuntu: .deb

```bash
sudo apt install ./breezebot_<version>_amd64.deb
```

This is the package for a machine that should run BreezeBot all the time.
Installing it starts a system service straight away, and the service starts
again at every boot. Open <http://127.0.0.1:8765> on that machine, or pick
BreezeBot from the applications menu, which opens the same page.

It needs amd64 and glibc 2.35 or newer (Ubuntu 22.04, Debian 12, or anything
more recent). For a Raspberry Pi or another ARM machine use
[install.sh](#linux-and-macos-installsh).

What the package puts where:

| Path | What |
|---|---|
| `/opt/breezebot/` | The program, with its own Python and libraries. Nothing else on the system is used except glibc. |
| `/usr/bin/nightcool`, `/usr/bin/breezebot` | The command line (links into `/opt/breezebot`). |
| `/usr/bin/breezebot-desktop` | The desktop launcher behind the menu entry. |
| `/usr/lib/systemd/system/breezebot.service` | The service. It runs `nightcool run` as the user `breezebot`. |
| `/usr/share/applications/breezebot.desktop`, `/usr/share/icons/hicolor/` | The menu entry and its icon. |
| `/var/lib/breezebot/` | Created on first start: `config.yaml`, state and history. Owned by `breezebot`. |

Installing also creates the system user and group `breezebot`. The service
runs as that user, never as root, and is confined: it can write only to
`/var/lib/breezebot` and sees home directories read-only. If you set
`indoor_temp.source: sensor_file`, put the sensor file somewhere the
`breezebot` user can read.

Day to day:

```bash
systemctl status breezebot            # is it running?
journalctl -u breezebot -f            # its log
sudo systemctl restart breezebot      # after changing web.host or web.port
sudo systemctl disable --now breezebot   # stop it and keep it off; upgrades respect this
```

Change settings from the web app. For the few that are only in the file,
edit it with `sudoedit /var/lib/breezebot/config.yaml`. To use the command
line on the service's data, run it as the service user:

```bash
sudo -u breezebot env BREEZEBOT_HOME=/var/lib/breezebot nightcool check
```

The menu entry and the service are meant to be used together: with the
service running, the menu entry only opens the browser. It still keeps a
small folder of its own, `~/.config/breezebot`, with a log and a config
file that it reads the port from.

If you disable the service, the menu entry starts a private copy for your
user instead, with its data in that folder. The same happens if you move
the service to another port, because the launcher looks for it on the port
in its own config; in that case open the service's address in the browser
directly.

- **Upgrade:** `sudo apt install ./breezebot_<new version>_amd64.deb`. The
  service is restarted on the new version; `/var/lib/breezebot` is kept.
- **Uninstall, keeping settings and history:** `sudo apt remove breezebot`
- **Uninstall everything:** `sudo apt purge breezebot`. This also deletes
  `/var/lib/breezebot` and the `breezebot` user. It does not touch the
  `~/.config/breezebot` folder of anyone who used the menu entry.

## Linux and macOS: install.sh

For people who are comfortable in a terminal, and the way to install on a
Raspberry Pi, on ARM Linux in general and on Intel Macs. It needs Python
3.11 or newer; on Debian, Ubuntu and Raspberry Pi OS also the `python3-venv`
package.

```bash
curl -fsSL https://raw.githubusercontent.com/myklob/breezebot/main/install.sh | bash
```

or, from a checkout of the repository:

```bash
BREEZEBOT_SOURCE=. ./install.sh
```

It does not use sudo and writes nothing outside your home directory:

| Path | What |
|---|---|
| `~/.local/share/breezebot/venv` | A private virtualenv holding BreezeBot and its dependencies. |
| `~/.local/bin/breezebot`, `~/.local/bin/nightcool` | Links to the two commands. If `~/.local/bin` is not on your `PATH`, the installer tells you what to add to your shell profile. |

Then either run it by hand:

```bash
mkdir ~/breezebot && cd ~/breezebot
breezebot run --open-browser   # the polling loop and the web app
```

The first run writes a starter `config.yaml` in that folder and the browser
asks for the rest. Start it from the same folder each time.

or, on Linux, let systemd keep it running:

```bash
./install.sh --service
# through the pipe:  curl -fsSL <the URL above> | bash -s -- --service
```

`--service` installs a systemd *user* service (`breezebot.service`) that runs
`nightcool run` and starts it. Its data is in `~/.config/breezebot`. A user
service normally stops when you log out; on a Pi or a server run
`loginctl enable-linger` once so that it starts at boot and stays up.

```bash
systemctl --user status breezebot
journalctl --user -u breezebot -f
```

Options and environment variables:

| | |
|---|---|
| `--service` | Linux only: also install and start the user service. |
| `--uninstall` | Remove what the installer put in place. |
| `BREEZEBOT_SOURCE` | What to install: a checkout, a wheel, anything `pip` accepts. Default: this repository on GitHub. |
| `BREEZEBOT_REF` | Branch, tag or commit to install from GitHub. Default: `main`. |
| `BREEZEBOT_PYTHON` | The Python to build the virtualenv with. Default: the first Python 3.11+ found. |
| `BREEZEBOT_PREFIX`, `BREEZEBOT_BIN_DIR` | Other places for the virtualenv and the command links. |

- **Upgrade:** run the installer again. It reuses the virtualenv, replaces
  the package, and restarts the user service if you have one.
- **Uninstall:** `./install.sh --uninstall` (or pipe it:
  `curl -fsSL <the URL above> | bash -s -- --uninstall`). This removes the
  service, the two links and the virtualenv. Your settings and history are
  left alone. The installer prints where the service keeps them; the ones
  from running it by hand are in the folder you started it from.

## pip

The wheel and the source archive are ordinary Python packages named
`nightcool`. They are attached to each release; the release does not publish
them to PyPI.

```bash
python3 -m venv .venv && source .venv/bin/activate
pip install nightcool-<version>-py3-none-any.whl
nightcool run --open-browser
```

This installs three commands: `nightcool` and `breezebot` (the same command
line under two names) and `breezebot-desktop`, the program the desktop apps
run. Python 3.11 or newer.

- **Upgrade:** `pip install --upgrade` with the newer file.
- **Uninstall:** `pip uninstall nightcool`, or delete the virtualenv.

### As a system service with your own install

`deploy/systemd/breezebot.service` is the unit the .deb uses. To use it with
a pip install instead (do not combine this with the .deb):

```bash
sudo adduser --system --group --home /var/lib/breezebot --no-create-home breezebot
sudo python3 -m venv /opt/breezebot-venv
sudo /opt/breezebot-venv/bin/pip install nightcool-<version>-py3-none-any.whl
sed 's|/usr/bin/nightcool|/opt/breezebot-venv/bin/nightcool|g' deploy/systemd/breezebot.service |
    sudo tee /etc/systemd/system/breezebot.service > /dev/null
sudo systemctl daemon-reload
sudo systemctl enable --now breezebot
```

Keep the virtualenv outside `/home`: the service user usually cannot reach
into home directories. The service then behaves as described for the .deb,
with its data in `/var/lib/breezebot`.

## Where your data lives

Everything BreezeBot knows is in one folder:

| How it runs | Folder |
|---|---|
| Windows app | `%APPDATA%\BreezeBot` |
| macOS app | `~/Library/Application Support/BreezeBot` |
| AppImage, or the .deb's menu entry running its own copy | `~/.config/breezebot` (`$XDG_CONFIG_HOME/breezebot` if that is set) |
| .deb service, or your own system service | `/var/lib/breezebot` |
| `install.sh --service` | `~/.config/breezebot` |
| `nightcool run` or `breezebot run` in a terminal | The folder you ran it in |

In it:

| File | What |
|---|---|
| `config.yaml` | Your settings, including your address and any notification keys. The web app writes its changes here; edits you make by hand are picked up without a restart, except `web.host`, `web.port` and `web.cors_origins`. |
| `state.json` | What BreezeBot last told you, the indoor temperature you last entered, and the browsers that asked for notifications. |
| `data_log.sqlite` | The history behind the History page and the savings estimate. |
| `breezebot.log` | The desktop app's log (the services log to the journal instead). Look here first if the app does not start. |

To back up or move to another computer, copy the folder while BreezeBot is
stopped.

The environment variable `BREEZEBOT_HOME` overrides the folder for every way
of running it. That is also how to point the command line at the desktop
app's data, since on its own it looks in the current folder:

```bash
BREEZEBOT_HOME=~/.config/breezebot nightcool check
```

## Using it from your phone

Out of the box BreezeBot answers only on the computer it runs on
(`127.0.0.1`). To open it from a phone on the same network:

1. In `config.yaml`, set

   ```yaml
   web:
     host: "0.0.0.0"
   ```

2. Restart BreezeBot. The address and port are only read at startup.
3. On the phone, open `http://<the computer's address>:8765`, for example
   `http://192.168.1.20:8765`. (`ipconfig` on Windows, `ipconfig getifaddr en0`
   on a Mac and `hostname -I` on Linux show the address.) If a firewall asks,
   or is in the way, allow incoming connections on TCP port 8765 from your
   local network.

**Only do this on a network you trust.** A self-hosted BreezeBot has no
login. With `0.0.0.0`, anyone who can reach the computer on that port can
see your address and schedule and change your settings. Home Wi-Fi behind a
router is the intended case. Do not forward the port from the internet, and
do not use this on shared or public networks.

**Browser notifications need more than that.** Browsers only allow push
notifications, and installing the page as an app, on pages loaded over
`https://` or from `localhost`. So notifications from the browser work on
the computer BreezeBot runs on, and do not work on a phone that opened
`http://192.168.1.20:8765`. For the phone, either:

- use a notification channel that does not depend on the browser: `ntfy`
  (free app, no account), Pushover or email, all set up in the app's
  settings; or
- put BreezeBot behind HTTPS, with a reverse proxy that has a certificate
  your phone trusts, and open that `https://` address on the phone. Tell
  BreezeBot the name you use:

  ```yaml
  web:
    allowed_hosts: ["breezebot.example.com"]
  ```

**Which names it answers to.** So that a website you visit can't reach
BreezeBot through your browser, it only answers to IP addresses,
`localhost`, the computer's own name, names without a dot, and names ending
in `.local`, `.lan`, `.internal` or `.home.arpa`. Any other name gets a
message saying what to add to `web.allowed_hosts`. No restart is needed.

## Checking a download

`SHA256SUMS` on the release lists the checksum of every file. In the folder
you downloaded to:

```bash
sha256sum --check --ignore-missing SHA256SUMS            # Linux
shasum -a 256 --check --ignore-missing SHA256SUMS        # macOS
```

```powershell
Get-FileHash BreezeBot-<version>-windows-x64.zip -Algorithm SHA256   # Windows; compare with the file
```

This shows the download arrived intact. The Windows and macOS apps are not
signed by a registered developer identity, which is why those systems ask
before opening them.

## Building the packages

Pushing a tag builds everything. `.github/workflows/release.yml` runs when a
tag `v<version>` is pushed, refuses to continue unless the tag matches
`__version__` in `src/nightcool/__init__.py`, builds each download on its own
system, starts every app and the wheel, checks that each serves the whole web
app (`packaging/smoke_test.py`), and only then creates the GitHub release with
the files and `SHA256SUMS` attached. A version such as `0.3.0rc1` becomes a
pre-release.

To cut a release: set `__version__`, commit, then
`git tag v<version> && git push origin v<version>`.

Building by hand, from the repository root:

| Download | Build on | Commands | Result |
|---|---|---|---|
| Wheel and source archive | anything | `pip install build`<br>`python -m build` | `dist/nightcool-<version>-py3-none-any.whl`, `dist/nightcool-<version>.tar.gz` |
| Windows folder | Windows | `pip install . -r packaging/requirements-build.txt`<br>`pyinstaller --noconfirm packaging/nightcool.spec` | `dist/BreezeBot/` (zip it) |
| AppImage | Linux | `pip install . -r packaging/requirements-build.txt`<br>`packaging/linux/build-appimage.sh` | `dist/BreezeBot-<version>-<arch>.AppImage` |
| .deb | Debian or Ubuntu | `pip install . -r packaging/requirements-build.txt`<br>`packaging/linux/build-deb.sh` | `dist/breezebot_<version>_<arch>.deb` |
| macOS app | macOS | `pip install -r packaging/macos/requirements-build.txt`<br>`packaging/macos/build-app.sh` | `dist/BreezeBot-<version>-macos-<arch>.dmg` |

Then `python packaging/smoke_test.py <the program>` starts what you built
with a throwaway data folder and checks it, for example
`python packaging/smoke_test.py dist/BreezeBot/breezebot-desktop`.

Things worth knowing:

- `packaging/nightcool.spec` is one PyInstaller spec for all three systems.
  It produces a folder with two programs sharing one copy of Python: the
  desktop app (`BreezeBot.exe`; `breezebot-desktop` on Linux) and the command
  line (`nightcool`). The Linux scripts build that folder and package it. To
  package one you already have, set `BREEZEBOT_BUNDLE` to it.
  `packaging/linux/common.sh` lists the other environment variables.
- A Linux package runs on systems whose glibc is at least as new as the
  build machine's. The release builds on Ubuntu 22.04 for that reason; build
  on the oldest system you want to support.
- Neither Linux script is tied to x86-64. They build for the machine they
  run on (the AppImage script knows x86-64 and 64-bit ARM). Only the x86-64
  builds are tested.
- `build-appimage.sh` downloads a pinned `appimagetool` and checks it against
  a checksum stored in the script.
- The macOS app is built with Briefcase rather than py2app because Briefcase
  puts the package and its dependencies into the bundle with pip, exactly as
  declared, on top of a Python it supplies itself, and signs and packages the
  `.dmg` in the same tool, while py2app copies in whatever its import tracing
  finds in the build machine's Python and leaves the disk image to another
  tool. Its configuration is `packaging/macos/pyproject.toml`. The app is
  built for the build machine's architecture and is ad-hoc signed.
- On a Mac the PyInstaller spec also writes `dist/BreezeBot.app`. Releases
  do not ship that one; it is there for a quick local build with the same
  tool as the other systems.
