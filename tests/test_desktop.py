"""The desktop entry point and where a per-user install keeps its files."""
from __future__ import annotations

import logging
import logging.handlers
import sys
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from nightcool import desktop, paths
from nightcool.config import WebServerConfig, load_config, save_config
from nightcool.runtime import Runtime

from .conftest import make_config


@pytest.fixture(autouse=True)
def clean_environment(monkeypatch, tmp_path):
    for name in ("BREEZEBOT_HOME", "BREEZEBOT_NO_BROWSER", "BREEZEBOT_CONFIG", "BREEZEBOT_STATE",
                 "APPDATA", "XDG_CONFIG_HOME"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("HOME", str(tmp_path / "user"))
    monkeypatch.chdir(tmp_path)


def on_platform(monkeypatch, name: str) -> None:
    """Make `paths` believe it is running on `name` (a `sys.platform` value)."""
    monkeypatch.setattr(paths, "sys", SimpleNamespace(platform=name))


# ---- where files live -----------------------------------------------------------------------


def test_breezebot_home_overrides_everything(monkeypatch, tmp_path):
    monkeypatch.setenv("BREEZEBOT_HOME", str(tmp_path / "portable"))
    for platform in ("win32", "darwin", "linux"):
        on_platform(monkeypatch, platform)
        assert paths.user_data_dir() == tmp_path / "portable"


def test_breezebot_home_may_start_with_a_tilde(monkeypatch, tmp_path):
    monkeypatch.setenv("BREEZEBOT_HOME", "~/breezebot-data")
    assert paths.user_data_dir() == tmp_path / "user" / "breezebot-data"
    assert paths.default_config_path() == tmp_path / "user" / "breezebot-data" / "config.yaml"
    assert paths.default_state_path() == tmp_path / "user" / "breezebot-data" / "state.json"


def test_windows_uses_appdata(monkeypatch, tmp_path):
    on_platform(monkeypatch, "win32")
    monkeypatch.setenv("APPDATA", str(tmp_path / "Roaming"))
    assert paths.user_data_dir() == tmp_path / "Roaming" / "BreezeBot"


def test_windows_without_appdata_falls_back_to_the_profile(monkeypatch, tmp_path):
    on_platform(monkeypatch, "win32")
    assert paths.user_data_dir() == tmp_path / "user" / "AppData" / "Roaming" / "BreezeBot"


def test_macos_uses_application_support(monkeypatch, tmp_path):
    on_platform(monkeypatch, "darwin")
    assert paths.user_data_dir() == (
        tmp_path / "user" / "Library" / "Application Support" / "BreezeBot"
    )


def test_linux_uses_xdg_config_home(monkeypatch, tmp_path):
    on_platform(monkeypatch, "linux")
    monkeypatch.setenv("XDG_CONFIG_HOME", str(tmp_path / "xdg"))
    assert paths.user_data_dir() == tmp_path / "xdg" / "breezebot"


def test_linux_without_xdg_uses_dot_config(monkeypatch, tmp_path):
    on_platform(monkeypatch, "linux")
    assert paths.user_data_dir() == tmp_path / "user" / ".config" / "breezebot"


def test_asking_where_the_data_folder_is_does_not_create_it(monkeypatch, tmp_path):
    on_platform(monkeypatch, "linux")
    assert not paths.user_data_dir().exists()


def test_command_line_defaults_to_the_working_directory():
    assert paths.default_config_path() == Path("config.yaml")
    assert paths.default_state_path() == Path("state.json")


def test_command_line_defaults_follow_breezebot_home(monkeypatch, tmp_path):
    monkeypatch.setenv("BREEZEBOT_HOME", str(tmp_path / "portable"))
    assert paths.default_config_path() == tmp_path / "portable" / "config.yaml"
    assert paths.default_state_path() == tmp_path / "portable" / "state.json"


# ---- first run ------------------------------------------------------------------------------


def test_ensure_home_creates_the_folder_and_a_starter_config(tmp_path):
    home = tmp_path / "not" / "there" / "yet"

    config_path, state_path = desktop.ensure_home(home)

    assert (config_path, state_path) == (home / "config.yaml", home / "state.json")
    cfg = load_config(config_path)
    assert cfg.location is None             # The browser asks for the address.
    assert cfg.preset == "comfort_first"
    assert not state_path.exists()


def test_ensure_home_leaves_an_existing_config_alone(tmp_path):
    save_config(tmp_path / "config.yaml", make_config(preset="cool_sleeper"))
    before = (tmp_path / "config.yaml").read_bytes()

    config_path, _ = desktop.ensure_home(tmp_path)

    assert config_path.read_bytes() == before


def test_ensure_home_defaults_to_the_per_user_folder(monkeypatch, tmp_path):
    monkeypatch.setenv("BREEZEBOT_HOME", str(tmp_path / "portable"))

    config_path, state_path = desktop.ensure_home()

    assert config_path == tmp_path / "portable" / "config.yaml"
    assert config_path.exists()
    assert state_path == tmp_path / "portable" / "state.json"


# ---- is a copy already running? ----------------------------------------------------------------


def test_already_running_when_breezebot_answers(fake_http):
    fake_http.handler = lambda request: httpx.Response(200, json={"ok": True, "version": "0.2.0"})

    assert desktop.already_running("http://127.0.0.1:8765") is True
    assert fake_http.urls == ["http://127.0.0.1:8765/healthz"]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(200, json={"ok": False}),
        httpx.Response(200, json={"status": "up"}),
        httpx.Response(404, json={"detail": "Not Found"}),
        httpx.Response(500, text="Internal Server Error"),
        httpx.Response(200, text="<html>some other app</html>"),
        httpx.Response(200, text=""),
        httpx.Response(200, json=["ok"]),
        httpx.Response(200, json="ok"),
        httpx.Response(200, json=True),
    ],
    ids=["not ok", "other json", "404", "500", "html", "empty", "json list", "json string", "json true"],
)
def test_something_else_on_the_port_is_not_breezebot(fake_http, response):
    fake_http.handler = lambda request: response
    assert desktop.already_running("http://127.0.0.1:8765") is False


@pytest.mark.parametrize(
    "error",
    [httpx.ConnectError("connection refused"), httpx.ReadTimeout("timed out"), httpx.RemoteProtocolError("garbage")],
    ids=["nothing listening", "hangs", "not http"],
)
def test_not_running_when_nothing_answers(fake_http, error):
    def fail(request: httpx.Request) -> httpx.Response:
        raise error

    fake_http.handler = fail
    assert desktop.already_running("http://127.0.0.1:8765") is False


# ---- main ---------------------------------------------------------------------------------------


class FakeScheduler:
    def __init__(self) -> None:
        self.shutdowns: list[bool] = []

    def shutdown(self, wait: bool = True) -> None:
        self.shutdowns.append(wait)


class Launch:
    """Records what the desktop app starts instead of starting it."""

    def __init__(self) -> None:
        self.served: list[Runtime] = []
        self.can_quit: bool | None = None
        self.polling: list[Runtime] = []
        self.scheduler = FakeScheduler()
        self.browser_later: list[str] = []
        self.browser_now: list[str] = []
        self.running = False
        self.probed: list[str] = []
        self.server_error: BaseException | None = None

    def already_running(self, url: str) -> bool:
        self.probed.append(url)
        return self.running

    def start_background_daemon(self, rt: Runtime) -> FakeScheduler:
        self.polling.append(rt)
        return self.scheduler

    def run_server(self, rt: Runtime, *, can_quit: bool = False) -> None:
        assert self.scheduler.shutdowns == []
        self.can_quit = can_quit
        self.served.append(rt)
        if self.server_error is not None:
            raise self.server_error


@pytest.fixture
def launch(monkeypatch, tmp_path) -> Launch:
    import webbrowser

    import nightcool.cli
    import nightcool.daemon
    import nightcool.web

    recorder = Launch()
    monkeypatch.setenv("BREEZEBOT_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(desktop, "_configure_logging", lambda home: None)
    monkeypatch.setattr(desktop, "already_running", recorder.already_running)
    monkeypatch.setattr(nightcool.daemon, "start_background_daemon", recorder.start_background_daemon)
    monkeypatch.setattr(nightcool.web, "run_server", recorder.run_server)
    monkeypatch.setattr(nightcool.cli, "_open_browser_later", recorder.browser_later.append)
    monkeypatch.setattr(webbrowser, "open", lambda url: recorder.browser_now.append(url) or True)
    return recorder


def test_first_double_click_sets_up_and_starts_everything(launch, tmp_path):
    assert desktop.main() == 0

    home = tmp_path / "home"
    assert load_config(home / "config.yaml").location is None
    (rt,) = launch.served
    assert launch.polling == [rt]
    assert (rt.store.path, rt.state_path) == (home / "config.yaml", home / "state.json")
    assert rt.store.can_persist             # Setup in the browser must be able to save.
    assert launch.probed == ["http://127.0.0.1:8765"]
    assert launch.browser_later == ["http://127.0.0.1:8765"]
    assert launch.browser_now == []
    assert launch.scheduler.shutdowns == [False]
    assert launch.can_quit is True           # There is no window to close.


def test_second_double_click_just_opens_the_browser(launch):
    launch.running = True

    assert desktop.main() == 0

    assert launch.browser_now == ["http://127.0.0.1:8765"]
    assert (launch.served, launch.polling, launch.browser_later) == ([], [], [])


def test_no_browser_when_asked_not_to_open_one(launch, monkeypatch):
    monkeypatch.setenv("BREEZEBOT_NO_BROWSER", "1")

    assert desktop.main() == 0
    assert len(launch.served) == 1

    launch.running = True
    assert desktop.main() == 0
    assert (launch.browser_later, launch.browser_now) == ([], [])


def test_browser_is_sent_to_loopback_when_the_app_listens_on_every_interface(launch, tmp_path):
    (tmp_path / "home").mkdir()
    save_config(tmp_path / "home" / "config.yaml", make_config(web=WebServerConfig(host="0.0.0.0", port=9001)))

    assert desktop.main() == 0

    assert launch.probed == ["http://127.0.0.1:9001"]
    assert launch.browser_later == ["http://127.0.0.1:9001"]
    assert launch.served[0].cfg.web.host == "0.0.0.0"


def test_config_that_cannot_be_read_stops_with_a_message(launch, tmp_path, capsys):
    (tmp_path / "home").mkdir()
    broken = tmp_path / "home" / "config.yaml"
    broken.write_text("schedule: [mon\n", encoding="utf-8")

    assert desktop.main() == 1

    err = capsys.readouterr().err
    assert f"BreezeBot can't read {broken}" in err
    assert "is not valid YAML" in err
    assert (launch.served, launch.polling, launch.probed) == ([], [], [])
    assert broken.read_text(encoding="utf-8") == "schedule: [mon\n"     # Not replaced.


def test_poller_is_stopped_when_the_server_dies(launch):
    launch.server_error = OSError("address already in use")

    with pytest.raises(OSError, match="address already in use"):
        desktop.main()

    assert launch.scheduler.shutdowns == [False]


def test_main_asks_the_port_itself_whether_a_copy_is_running(monkeypatch, tmp_path, fake_http):
    import webbrowser

    opened: list[str] = []
    monkeypatch.setenv("BREEZEBOT_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(desktop, "_configure_logging", lambda home: None)
    monkeypatch.setattr(webbrowser, "open", lambda url: opened.append(url) or True)
    fake_http.handler = lambda request: httpx.Response(200, json={"ok": True})

    assert desktop.main() == 0

    assert fake_http.urls == ["http://127.0.0.1:8765/healthz"]
    assert opened == ["http://127.0.0.1:8765"]


def test_log_goes_to_a_file_in_the_data_folder(tmp_path):
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    root.handlers.clear()
    try:
        desktop._configure_logging(tmp_path)
        added = root.handlers[:]
        logging.getLogger("nightcool.desktop").info("BreezeBot starting")
    finally:
        for handler in root.handlers[:]:
            root.removeHandler(handler)
            handler.close()
        root.handlers[:] = saved_handlers
        root.setLevel(saved_level)

    assert [type(h) for h in added] == [logging.handlers.RotatingFileHandler]
    assert "BreezeBot starting" in (tmp_path / "breezebot.log").read_text(encoding="utf-8")


# ---- no console (pythonw, a windowed frozen app) ----------------------------------------------


def test_a_windowed_start_gets_streams_to_write_to(launch, monkeypatch):
    # Without a console both are None, and the web server's log setup
    # (`sys.stderr.isatty()`) would crash before the app showed anything.
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    opened: list[object] = []

    def serve(rt, **kwargs):
        assert sys.stdout is not None and sys.stderr is not None
        assert sys.stderr.isatty() is False
        print("the server can print", file=sys.stderr)
        opened.extend([sys.stdout, sys.stderr])

    import nightcool.web

    monkeypatch.setattr(nightcool.web, "run_server", serve)
    try:
        assert desktop.main() == 0
        assert len(opened) == 2
    finally:
        for stream in opened:
            stream.close()


def test_a_config_error_in_a_windowed_start_does_not_crash(launch, monkeypatch, tmp_path):
    home = tmp_path / "home"
    home.mkdir()
    (home / "config.yaml").write_text("location: [unclosed\n", encoding="utf-8")
    monkeypatch.setattr(sys, "stdout", None)
    monkeypatch.setattr(sys, "stderr", None)
    try:
        # The message has nowhere visible to go, but printing it must not raise.
        assert desktop.main() == 1
    finally:
        for stream in (sys.stdout, sys.stderr):
            if stream is not None:
                stream.close()


def test_existing_streams_are_left_alone(monkeypatch):
    before = (sys.stdout, sys.stderr)
    desktop._ensure_streams()
    assert (sys.stdout, sys.stderr) == before
