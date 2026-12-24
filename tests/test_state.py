"""The JSON state file: locking, atomic writes, and the small helpers on top."""
from __future__ import annotations

import json
import subprocess
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import pytest

from nightcool.state import (
    add_subscription,
    get_indoor_temp,
    get_indoor_temp_or_none,
    get_last_action,
    list_subscriptions,
    read_state,
    remove_subscription,
    set_indoor_temp,
    set_last_action,
    update_state,
    write_state,
)


def _bump(state: dict) -> int:
    state["count"] = state.get("count", 0) + 1
    return state["count"]


# ---- reading ------------------------------------------------------------------


def test_missing_file_reads_as_empty(tmp_path):
    assert read_state(tmp_path / "state.json") == {}


@pytest.mark.parametrize(
    "content",
    ["", "   \n", "{not json", '{"indoor_temp_f": 71.0', "[1, 2, 3]", '"just a string"', "null"],
    ids=["empty", "whitespace", "garbage", "truncated", "list", "string", "null"],
)
def test_unusable_file_reads_as_empty_instead_of_crashing(tmp_path, content):
    path = tmp_path / "state.json"
    path.write_text(content, encoding="utf-8")
    assert read_state(path) == {}


def test_update_recovers_a_corrupt_file(tmp_path):
    path = tmp_path / "state.json"
    path.write_text('{"indoor_temp_f": 7', encoding="utf-8")

    update_state(path, lambda st: st.update(indoor_temp_f=70.5))

    assert json.loads(path.read_text(encoding="utf-8")) == {"indoor_temp_f": 70.5}


# ---- writing ------------------------------------------------------------------


def test_write_then_read_round_trips(tmp_path):
    path = tmp_path / "nested" / "dir" / "state.json"
    state = {"last_action": "open", "open_windows": ["a", "b"], "indoor_temp_f": 70.5}
    write_state(path, state)
    assert read_state(path) == state


def test_write_leaves_no_temp_files_behind(tmp_path):
    path = tmp_path / "state.json"
    for i in range(5):
        write_state(path, {"i": i})
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_failed_write_keeps_the_previous_file_and_cleans_up(tmp_path):
    path = tmp_path / "state.json"
    write_state(path, {"good": True})

    class Unserializable:
        def __str__(self) -> str:
            raise RuntimeError("cannot serialize")

    with pytest.raises(RuntimeError):
        write_state(path, {"bad": Unserializable()})

    assert read_state(path) == {"good": True}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]


def test_write_that_cannot_be_moved_into_place_keeps_the_previous_file(tmp_path, monkeypatch):
    import os

    path = tmp_path / "state.json"
    write_state(path, {"good": True})

    def no_rename(src, dst):
        raise OSError("disk full")

    monkeypatch.setattr(os, "replace", no_rename)
    with pytest.raises(OSError, match="disk full"):
        write_state(path, {"good": False})
    monkeypatch.undo()

    assert read_state(path) == {"good": True}
    assert sorted(p.name for p in tmp_path.iterdir()) == ["state.json"]     # No half-written temp file.


# ---- update_state ---------------------------------------------------------------


def test_update_returns_what_mutate_returns_and_persists(tmp_path):
    path = tmp_path / "state.json"
    assert update_state(path, _bump) == 1
    assert update_state(path, _bump) == 2
    assert read_state(path) == {"count": 2}


def test_update_that_changes_nothing_does_not_create_the_file(tmp_path):
    path = tmp_path / "state.json"
    assert update_state(path, lambda st: st.get("missing")) is None
    assert not path.exists()


def test_update_that_changes_nothing_does_not_rewrite_the_file(tmp_path):
    path = tmp_path / "state.json"
    write_state(path, {"last_action": "open", "push_subscriptions": []})
    before = path.stat()

    # Each of these leaves the content as it was.
    update_state(path, lambda st: None)
    update_state(path, lambda st: st.__setitem__("last_action", "open"))
    update_state(path, lambda st: remove_subscription(st, "https://push.example.com/none"))

    after = path.stat()
    # A write replaces the file (new inode), so an unchanged inode means no write.
    assert (after.st_ino, after.st_mtime_ns) == (before.st_ino, before.st_mtime_ns)


def test_update_that_changes_something_does_rewrite_the_file(tmp_path):
    path = tmp_path / "state.json"
    write_state(path, {"last_action": "open"})
    before = path.stat().st_ino

    update_state(path, lambda st: st.__setitem__("last_action", "close"))

    assert path.stat().st_ino != before
    assert read_state(path)["last_action"] == "close"


def test_mutate_that_raises_changes_nothing_and_releases_the_lock(tmp_path):
    path = tmp_path / "state.json"
    write_state(path, {"count": 1})

    def explode(state: dict) -> None:
        state["count"] = 99
        raise RuntimeError("boom")

    with pytest.raises(RuntimeError, match="boom"):
        update_state(path, explode)

    assert read_state(path) == {"count": 1}
    # If the lock were still held this would deadlock rather than return.
    assert update_state(path, _bump) == 2


def test_many_threads_lose_no_updates(tmp_path):
    path = tmp_path / "state.json"
    threads_n, bumps_each = 8, 25
    start = threading.Barrier(threads_n)
    errors: list[BaseException] = []

    def worker() -> None:
        try:
            start.wait(timeout=10)
            for _ in range(bumps_each):
                update_state(path, _bump)
        except BaseException as e:  # noqa: BLE001 — surface it in the main thread.
            errors.append(e)

    threads = [threading.Thread(target=worker) for _ in range(threads_n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors
    assert not any(t.is_alive() for t in threads)
    assert read_state(path)["count"] == threads_n * bumps_each


def test_threads_updating_different_keys_keep_each_others_changes(tmp_path):
    """The daemon saving "what the user was told" and the web server saving a
    push subscription at the same moment must both survive."""
    path = tmp_path / "state.json"
    rounds = 40
    start = threading.Barrier(2)

    def daemon() -> None:
        start.wait(timeout=10)
        for i in range(rounds):
            update_state(path, lambda st, i=i: st.__setitem__("last_action_seq", i))

    def web() -> None:
        start.wait(timeout=10)
        for i in range(rounds):
            sub = {"endpoint": f"https://push.example.com/{i}", "keys": {"auth": "a"}}
            update_state(path, lambda st, sub=sub: add_subscription(st, sub))

    threads = [threading.Thread(target=daemon), threading.Thread(target=web)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    state = read_state(path)
    assert state["last_action_seq"] == rounds - 1
    assert len(list_subscriptions(state)) == rounds


_BUMP_SCRIPT = """
import sys
from pathlib import Path
from nightcool.state import update_state

def bump(state):
    state["count"] = state.get("count", 0) + 1

for _ in range(int(sys.argv[2])):
    update_state(Path(sys.argv[1]), bump)
"""


def test_separate_processes_lose_no_updates(tmp_path):
    """The lock file is what protects the daemon and the web server, which
    are normally two processes."""
    path = tmp_path / "state.json"
    procs_n, bumps_each = 4, 25
    procs = [
        subprocess.Popen([sys.executable, "-c", _BUMP_SCRIPT, str(path), str(bumps_each)])
        for _ in range(procs_n)
    ]
    for proc in procs:
        assert proc.wait(timeout=60) == 0

    assert read_state(path)["count"] == procs_n * bumps_each


# ---- helpers ----------------------------------------------------------------------


def test_indoor_temp_helpers():
    state: dict = {}
    assert get_indoor_temp_or_none(state) is None
    assert get_indoor_temp(state, default=71.0) == 71.0

    when = datetime(2024, 6, 15, 20, 0, tzinfo=timezone.utc)
    set_indoor_temp(state, 68, when)

    assert get_indoor_temp_or_none(state) == 68.0
    assert get_indoor_temp(state, default=71.0) == 68.0
    assert datetime.fromisoformat(state["indoor_temp_time"]) == when


def test_last_action_helpers():
    state: dict = {}
    assert get_last_action(state) is None
    when = datetime(2024, 6, 15, 20, 0, tzinfo=timezone.utc)
    set_last_action(state, "open", when)
    assert get_last_action(state) == "open"
    assert datetime.fromisoformat(state["last_action_time"]) == when


# ---- push subscriptions -------------------------------------------------------------


def _sub(name: str, auth: str = "auth-1") -> dict:
    return {
        "endpoint": f"https://push.example.com/{name}",
        "keys": {"p256dh": "key", "auth": auth},
    }


def test_add_subscription_appends_new_endpoints():
    state: dict = {}
    assert add_subscription(state, _sub("phone")) is True
    assert add_subscription(state, _sub("laptop")) is True
    assert [s["endpoint"] for s in list_subscriptions(state)] == [
        "https://push.example.com/phone",
        "https://push.example.com/laptop",
    ]


def test_adding_the_same_subscription_twice_keeps_one_copy():
    state: dict = {}
    add_subscription(state, _sub("phone"))
    assert add_subscription(state, _sub("phone")) is False
    assert len(list_subscriptions(state)) == 1


def test_resubscribing_with_fresh_keys_replaces_the_stored_copy():
    state: dict = {}
    add_subscription(state, _sub("phone", auth="old"))
    add_subscription(state, _sub("laptop"))

    assert add_subscription(state, _sub("phone", auth="new")) is False

    subs = list_subscriptions(state)
    assert len(subs) == 2
    assert subs[0]["keys"]["auth"] == "new"
    assert subs[1]["endpoint"].endswith("/laptop")


def test_subscription_without_endpoint_is_rejected():
    state: dict = {}
    with pytest.raises(ValueError, match="endpoint"):
        add_subscription(state, {"keys": {"auth": "x"}})
    assert list_subscriptions(state) == []


def test_remove_subscription_drops_only_that_endpoint():
    state: dict = {}
    add_subscription(state, _sub("phone"))
    add_subscription(state, _sub("laptop"))

    assert remove_subscription(state, "https://push.example.com/phone") is True
    assert [s["endpoint"] for s in list_subscriptions(state)] == ["https://push.example.com/laptop"]
    assert remove_subscription(state, "https://push.example.com/phone") is False


def test_list_subscriptions_returns_a_copy():
    state: dict = {}
    add_subscription(state, _sub("phone"))
    list_subscriptions(state).clear()
    assert len(list_subscriptions(state)) == 1


def test_subscriptions_survive_a_round_trip_through_the_file(tmp_path: Path):
    path = tmp_path / "state.json"
    assert update_state(path, lambda st: add_subscription(st, _sub("phone"))) is True
    assert update_state(path, lambda st: add_subscription(st, _sub("phone"))) is False
    assert list_subscriptions(read_state(path)) == [_sub("phone")]
    assert update_state(path, lambda st: remove_subscription(st, _sub("phone")["endpoint"])) is True
    assert list_subscriptions(read_state(path)) == []
