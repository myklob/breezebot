"""Who can read config.yaml and state.json after they have been rewritten."""
from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from nightcool import cli, files
from nightcool.files import hand_over, write_atomically
from nightcool.state import update_state


pytestmark = pytest.mark.skipif(os.name == "nt", reason="Windows has no such permissions")


def mode_of(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


@pytest.fixture
def as_user(monkeypatch):
    monkeypatch.setattr(files, "_is_root", lambda: False)
    monkeypatch.setattr(os, "chown", lambda *a: pytest.fail("a normal user can't do that"))


@pytest.fixture
def as_root(monkeypatch) -> dict[str, tuple[int, int]]:
    """Pretend to be root; collects the owners given to files, by name."""
    owners: dict[str, tuple[int, int]] = {}
    monkeypatch.setattr(files, "_is_root", lambda: True)
    monkeypatch.setattr(
        os, "chown", lambda path, uid, gid: owners.__setitem__(Path(path).name, (uid, gid))
    )
    return owners


def test_a_new_file_is_private(tmp_path, as_user):
    write_atomically(tmp_path / "config.yaml", "a: 1")
    assert mode_of(tmp_path / "config.yaml") == 0o600


@pytest.mark.parametrize("before, after", [(0o600, 0o600), (0o640, 0o640), (0o644, 0o640)])
def test_a_normal_user_keeps_the_group_and_shuts_out_the_rest(tmp_path, as_user, before, after):
    path = tmp_path / "config.yaml"
    path.write_text("a: 1")
    path.chmod(before)
    write_atomically(path, "a: 2")
    assert (path.read_text(), mode_of(path)) == ("a: 2", after)


@pytest.mark.parametrize("mode", [0o600, 0o640, 0o644])
def test_root_leaves_owner_and_permissions_as_they_were(tmp_path, as_root, mode):
    path = tmp_path / "config.yaml"
    path.write_text("a: 1")
    path.chmod(mode)
    write_atomically(path, "a: 2")
    assert (path.read_text(), mode_of(path)) == ("a: 2", mode)
    owner = tmp_path.stat()
    assert list(as_root.values()) == [(owner.st_uid, owner.st_gid)]


def test_what_root_creates_belongs_to_the_owner_of_the_folder(tmp_path, as_root):
    update_state(tmp_path / "state.json", lambda st: st.update(last_action="open"))
    owner = tmp_path.stat()
    # The temp file that becomes state.json, and the lock the service needs to write to.
    assert len(as_root) == 2 and "state.json.lock" in as_root
    assert set(as_root.values()) == {(owner.st_uid, owner.st_gid)}


@pytest.mark.skipif(not hasattr(os, "geteuid") or os.geteuid() != 0, reason="needs real root")
def test_a_service_can_still_read_what_root_rewrote(tmp_path):
    nobody = 65534
    os.chown(tmp_path, nobody, nobody)
    config, state = tmp_path / "config.yaml", tmp_path / "state.json"
    config.write_text(cli.render_starter_config("energy_saver"))
    os.chown(config, nobody, nobody)

    from typer.testing import CliRunner

    runner = CliRunner()
    assert runner.invoke(cli.app, ["set-target", "weekdays", "68", "-c", str(config)]).exit_code == 0
    assert runner.invoke(cli.app, ["set-indoor", "74", "-s", str(state)]).exit_code == 0
    for path in (config, state, tmp_path / "state.json.lock"):
        assert path.stat().st_uid == nobody, path


def test_hand_over_does_nothing_for_a_normal_user(tmp_path, as_user):
    hand_over(tmp_path)


def test_a_starter_config_is_private(tmp_path, as_user):
    from nightcool.desktop import ensure_home

    config, _ = ensure_home(tmp_path / "home")
    assert mode_of(config) == 0o600
