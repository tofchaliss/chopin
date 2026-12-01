"""Building a step of an approved record of decision (chopin run --record)."""

from __future__ import annotations

import pytest
import yaml

from themis_ai import cli
from themis_ai.config import Repo
from themis_ai.orchestrator import Orchestrator, PreflightError

from .conftest import FakeArchitect, FakeImplementer, git
from .test_features import make_repo, repo_config

EDR = "# EDR-REBUILD-01\n\nD12 One request starts at most one build.\n"


@pytest.fixture
def recorded(repo):
    (repo / "docs" / "decisions").mkdir(parents=True)
    (repo / "docs" / "decisions" / "EDR-REBUILD-01.md").write_text(EDR)
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "edr")
    return repo


def test_every_role_works_from_the_record(recorded, build):
    orch, architect, impl = build()
    task = orch.start("Build step R7", record="EDR-REBUILD-01")

    assert task.record == "docs/decisions/EDR-REBUILD-01.md"
    # The architect: told not to redesign, and given the record whole and first.
    request, context = architect.requests[0], architect.contexts[0]
    assert "Its decisions are taken" in request and "Do not reopen" in request
    assert context.startswith("### docs/decisions/EDR-REBUILD-01.md (named in the request)\n\n" + EDR)
    # The builder reads the record; it wins over the specification.
    assert "record of decision `docs/decisions/EDR-REBUILD-01.md`" in impl.requests[0]
    assert "the record wins" in impl.requests[0]
    # Every reviewer checks the change against the record's text.
    assert len(architect.review_requests) == 3
    assert all("D12 One request starts at most one build." in r and "A departure from one of its "
               "decisions is a high finding" in r for r in architect.review_requests)


def test_owner_guidance_overrides_the_record_for_reviewers(recorded, build):
    from themis_ai.agents.base import ReviewKind
    from themis_ai.state import TaskState
    orch, architect, _ = build(architect=FakeArchitect(reviews={ReviewKind.CODE: [False]}))
    orch.cfg.workflow.max_iterations = 0
    task = orch.start("Build step R7", record="EDR-REBUILD-01")
    assert task.state is TaskState.ESCALATED
    orch.resume(task.id, guidance="D12 may allow two builds here")
    last = architect.review_requests[-1]
    assert "D12 One request" in last and "override the specification and the record" in last
    assert last.index("D12 One request") < last.index("D12 may allow two builds here")


def test_record_by_path_and_without_one(recorded, build):
    orch, architect, _ = build()
    task = orch.start("Build step R7", record="docs/decisions/EDR-REBUILD-01.md")
    assert task.record == "docs/decisions/EDR-REBUILD-01.md"

    orch2, architect2, impl2 = build()
    orch2.abort(task.id)
    plain = orch2.start("Make feature.txt say done")
    assert plain.record == "" and "Record of decision" not in architect2.requests[0]
    assert "Record of decision" not in architect2.review_requests[0]


def test_record_must_resolve_to_one_file_in_the_primary(recorded, build):
    (recorded / "old").mkdir()
    (recorded / "old" / "EDR-REBUILD-01.md").write_text("old\n")
    git(recorded, "add", "-A")
    git(recorded, "commit", "-q", "-m", "dup")
    orch, _, _ = build()
    with pytest.raises(PreflightError, match="ambiguous: docs/decisions/EDR-REBUILD-01.md, old/"):
        orch.start("x", record="EDR-REBUILD-01")
    with pytest.raises(PreflightError, match="not found in themis$|not found"):
        orch.start("x", record="EDR-NOPE-01")
    with pytest.raises(PreflightError, match="design task writes the record"):
        orch.start("x", record="old/EDR-REBUILD-01.md", design=True)


def test_a_record_in_another_repository_says_where_to_lead(tmp_path):
    runtime = make_repo(tmp_path / "runtime")
    core = make_repo(tmp_path / "core")
    (core / "EDR-X-01.md").write_text("# EDR-X-01\n")
    git(core, "add", "-A")
    git(core, "commit", "-q", "-m", "edr")
    orch = Orchestrator(runtime, repo_config("runtime", tmp_path / "state"), FakeArchitect(),
                        FakeImplementer(runtime, ["done"]),
                        others=[Repo("core", core, repo_config("core"))])
    with pytest.raises(PreflightError, match="it is in core: lead there with --primary"):
        orch.start("x", record="EDR-X-01")


def test_cli_run_with_a_record(recorded, config, monkeypatch, tmp_path, capsys):
    cfg = tmp_path / "target.yaml"
    cfg.write_text(yaml.safe_dump({"target": {"name": "themis"},
                                   "workflow": {"state_dir": config.workflow.state_dir},
                                   "tests": {"command": config.tests.command}}))
    monkeypatch.setattr(cli, "build_orchestrator", lambda repos: Orchestrator(
        repos[0].root, repos[0].cfg, FakeArchitect(), FakeImplementer(repos[0].root, ["done"])))
    assert cli.main(["-c", str(cfg), "-w", str(recorded), "run", "step R7",
                     "--record", "EDR-REBUILD-01"]) == 0
    assert "record:     docs/decisions/EDR-REBUILD-01.md" in capsys.readouterr().out
