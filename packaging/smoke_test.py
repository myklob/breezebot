"""Start a packaged BreezeBot and check that it actually serves the app.

    python packaging/smoke_test.py dist/BreezeBot/BreezeBot.exe
    python packaging/smoke_test.py --port 18765 --expect-version 0.2.0 -- ./BreezeBot.AppImage
    python packaging/smoke_test.py --running          # a copy that is already up

Runs the given command the way a double-click would, except that it gets a
throwaway data folder and is told not to open a browser. Passes when
/healthz reports ok (and the expected version, if given), / returns the web
app, every file of the web app in this checkout (src/nightcool/web/static, all
folders) comes back from the running copy unchanged, and the app then stops when
told to quit from the web app.

The release workflow runs this against every artifact before publishing,
because a frozen build can import fine and still be missing a data file or a
lazily loaded module. The file check walks the source tree instead of naming
files, so a stylesheet, script or font added later is covered without a
change here.

Standard library only, so it runs before anything is installed.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

DEFAULT_PORT = 8765
STATIC_DIR = Path(__file__).resolve().parent.parent / "src" / "nightcool" / "web" / "static"
# The server writes these itself instead of sending the file (web/app.py), so
# only their presence is checked, not their content.
GENERATED = {"config.js"}


def fetch(url: str) -> tuple[int, bytes]:
    try:
        with urllib.request.urlopen(url, timeout=5) as response:
            return response.status, response.read()
    except urllib.error.HTTPError as e:
        return e.code, e.read()


def stop(process: subprocess.Popen) -> None:
    """Stop the app and anything it started (an AppImage runs it as a child)."""
    if process.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(process.pid)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False,
        )
    else:
        try:
            os.killpg(process.pid, signal.SIGTERM)
        except ProcessLookupError:
            pass
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait(timeout=15)


def web_app_files(static_dir: Path) -> list[str]:
    """Every file of the web app, as a path relative to its root."""
    return sorted(
        path.relative_to(static_dir).as_posix()
        for path in static_dir.rglob("*")
        # Editor and Finder droppings are not part of the app.
        if path.is_file() and not path.name.startswith(".")
    )


def check_web_app(base: str, static_dir: Path) -> list[str]:
    """Ask the running copy for every file of the web app. Returns the problems."""
    names = web_app_files(static_dir)
    if not names:
        return [f"{static_dir} holds no files to check against"]
    problems = []
    for name in names:
        url = f"{base}/{urllib.parse.quote(name)}"
        try:
            status, body = fetch(url)
        except (urllib.error.URLError, OSError) as e:
            problems.append(f"GET /{name} failed: {e}")
            continue
        if status != 200:
            problems.append(f"GET /{name} returned {status}")
        elif name not in GENERATED and body != (static_dir / name).read_bytes():
            problems.append(f"GET /{name} returned {len(body)} bytes that differ from the file in {static_dir}")
        else:
            print(f"  200 {len(body):>8}  /{name}")
    return problems


def check(
    base: str,
    process: subprocess.Popen | None,
    timeout: float,
    expect_version: str | None,
    static_dir: Path,
) -> list[str]:
    """Return what went wrong; an empty list means the app is fine."""

    def exited(when: str) -> list[str] | None:
        if process is not None and process.poll() is not None:
            return [f"the app exited with code {process.returncode} {when}"]
        return None

    deadline = time.monotonic() + timeout
    health = None
    while time.monotonic() < deadline:
        if problem := exited("before answering"):
            return problem
        try:
            status, body = fetch(f"{base}/healthz")
        except (urllib.error.URLError, OSError):
            time.sleep(0.5)
            continue
        if status == 200:
            health = json.loads(body)
            break
        time.sleep(0.5)
    if health is None:
        return [f"no answer from {base}/healthz within {timeout:.0f}s"]
    if not health.get("ok"):
        return [f"/healthz did not report ok: {health}"]
    if expect_version and health.get("version") != expect_version:
        return [f"/healthz reports version {health.get('version')!r}, expected {expect_version!r}"]
    # A second look: answering once and then dying would still be a failure,
    # and so would another program on this port answering in our place.
    time.sleep(1.0)
    if problem := exited("right after starting"):
        return problem

    try:
        status, body = fetch(f"{base}/")
    except (urllib.error.URLError, OSError) as e:
        return [f"GET / failed: {e}"]
    if status != 200 or b"<html" not in body.lower():
        return [f"GET / did not return the web app (status {status}, {len(body)} bytes)"]
    print(f"  200 {len(body):>8}  /")

    problems = check_web_app(base, static_dir)
    if not problems:
        count = len(web_app_files(static_dir))
        print(f"ok: version {health.get('version')}, / and all {count} files of the web app served")
    return problems


def check_quit(base: str, process: subprocess.Popen, timeout: float = 20.0) -> list[str]:
    """Quit the way a person does, from the web app. Returns the problems."""
    request = urllib.request.Request(
        f"{base}/api/quit", data=b"{}", headers={"Content-Type": "application/json"}, method="POST"
    )
    try:
        with urllib.request.urlopen(request, timeout=10) as response:
            response.read()
    except (urllib.error.URLError, OSError) as e:
        return [f"POST /api/quit failed: {e}"]
    try:
        code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return [f"the app was still running {timeout:.0f}s after being told to quit"]
    if code != 0:
        return [f"the app exited with code {code} after being told to quit"]
    print("ok: quit from the web app")
    return []


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=DEFAULT_PORT,
                        help=f"port to run on (default {DEFAULT_PORT}, the app's own default)")
    parser.add_argument("--expect-version", help="fail unless /healthz reports this version")
    parser.add_argument("--timeout", type=float, default=60.0, help="seconds to wait for startup")
    parser.add_argument("--static-dir", type=Path, default=STATIC_DIR,
                        help="the web app's source files to compare against (default: this checkout's)")
    parser.add_argument("--running", action="store_true",
                        help="check a copy that is already running (an installed service) instead of starting one")
    parser.add_argument("command", nargs="*", help="the packaged app, plus any arguments")
    args = parser.parse_args()
    if args.running == bool(args.command):
        parser.error("give either a command to start or --running")
    if not args.static_dir.is_dir():
        # Refusing beats passing without having looked at a single file.
        parser.error(f"{args.static_dir} is not a folder; point --static-dir at src/nightcool/web/static")

    base = f"http://127.0.0.1:{args.port}"
    if args.running:
        problems = check(base, None, args.timeout, args.expect_version, args.static_dir)
        for problem in problems:
            print(f"FAILED: {problem}", file=sys.stderr)
        return 1 if problems else 0

    with tempfile.TemporaryDirectory(prefix="breezebot-smoke-", ignore_cleanup_errors=True) as home:
        if args.port != DEFAULT_PORT:
            # Everything else keeps its default; the app fills in the rest.
            Path(home, "config.yaml").write_text(f"web:\n  port: {args.port}\n", encoding="utf-8")
        env = dict(os.environ, BREEZEBOT_HOME=home, BREEZEBOT_NO_BROWSER="1")
        # Its own process group, so stopping it also stops its children.
        group = (
            {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
            if os.name == "nt"
            else {"start_new_session": True}
        )
        process = subprocess.Popen(args.command, env=env, **group)
        try:
            problems = check(base, process, args.timeout, args.expect_version, args.static_dir)
            if not problems:
                problems = check_quit(base, process)
        finally:
            stop(process)
        if problems:
            for problem in problems:
                print(f"FAILED: {problem}", file=sys.stderr)
            log = Path(home, "breezebot.log")
            if log.exists():
                print(f"---- {log.name} ----", file=sys.stderr)
                print(log.read_text(encoding="utf-8", errors="replace"), file=sys.stderr)
            return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
