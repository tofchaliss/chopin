"""State kept in a git repository, so a task outlives a cloud machine."""

import subprocess
from pathlib import Path

import pytest

from themis_ai import statesync


def _bare(tmp_path: Path) -> Path:
    remote = tmp_path / "state.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    return remote


@pytest.fixture
def remote(tmp_path, monkeypatch):
    r = _bare(tmp_path)
    monkeypatch.setenv(statesync.REPO_ENV, str(r))
    monkeypatch.delenv(statesync.BRANCH_ENV, raising=False)
    return r


def _branches(remote: Path) -> str:
    return subprocess.run(["git", "branch"], cwd=remote, capture_output=True, text=True).stdout


def test_disabled_without_the_env(monkeypatch):
    monkeypatch.delenv(statesync.REPO_ENV, raising=False)
    assert not statesync.enabled()


def test_state_written_on_one_machine_is_read_on_the_next(remote, tmp_path):
    first = tmp_path / "m1" / "themis-platform"
    statesync.pull(first)  # a new project: no branch yet
    (first / "tasks").mkdir()
    (first / "tasks" / "t1.json").write_text('{"state": "AWAITING_APPROVAL"}')
    statesync.push(first, "chopin design")
    assert "themis-platform" in _branches(remote)

    second = tmp_path / "m2" / "themis-platform"
    statesync.pull(second)
    assert (second / "tasks" / "t1.json").read_text() == '{"state": "AWAITING_APPROVAL"}'

    (second / "tasks" / "t1.json").write_text('{"state": "COMPLETED"}')
    statesync.push(second, "chopin approve")
    statesync.pull(first)
    assert (first / "tasks" / "t1.json").read_text() == '{"state": "COMPLETED"}'


def test_push_with_nothing_changed_is_a_no_op(remote, tmp_path):
    d = tmp_path / "m" / "p"
    statesync.pull(d)
    statesync.push(d, "nothing")  # nothing was ever written
    assert _branches(remote).strip() == ""


def test_branch_env_names_the_branch(remote, tmp_path, monkeypatch):
    monkeypatch.setenv(statesync.BRANCH_ENV, "cloud")
    d = tmp_path / "m" / "p"
    statesync.pull(d)
    (d / "x").write_text("1")
    statesync.push(d, "x")
    assert "cloud" in _branches(remote)


def test_diverged_state_stops_the_command(remote, tmp_path):
    a, b = tmp_path / "a" / "p", tmp_path / "b" / "p"
    statesync.pull(a)
    (a / "x").write_text("1")
    statesync.push(a, "a1")
    statesync.pull(b)
    (b / "x").write_text("b")
    statesync.push(b, "b2")
    (a / "x").write_text("a")  # a never saw b2
    with pytest.raises(statesync.StateSyncError, match="diverged"):
        statesync.pull(a)


def test_unpushed_local_commits_survive_a_pull(remote, tmp_path, monkeypatch):
    d = tmp_path / "m" / "p"
    statesync.pull(d)
    (d / "x").write_text("1")
    statesync.push(d, "one")
    (d / "y").write_text("2")
    statesync.pull(d)  # commits y locally; the remote is behind, not diverged
    statesync.push(d, "two")
    other = tmp_path / "o" / "p"
    statesync.pull(other)
    assert (other / "y").read_text() == "2"


def test_cli_pulls_and_pushes_around_a_command(remote, tmp_path, monkeypatch):
    from themis_ai import cli
    ws = tmp_path / "ws"
    ws.mkdir()
    subprocess.run(["git", "init", "-q", str(ws)], check=True)
    monkeypatch.setenv("CHOPIN_HOME", str(tmp_path / "home"))
    assert cli.main(["-w", str(ws), "history"]) == 0
    state = tmp_path / "home" / "ws"
    assert (state / ".git").exists()
    (state / "note").write_text("x")
    assert cli.main(["-w", str(ws), "history"]) == 0
    assert "ws" in _branches(remote)
