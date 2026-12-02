"""Design tasks (chopin design): the document is the deliverable."""

from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pytest

from themis_ai import cli
from themis_ai.agents.base import ReviewKind
from themis_ai.orchestrator import Orchestrator
from themis_ai.state import TaskState

from .conftest import FakeArchitect, FakeAuthor, git


@pytest.fixture
def design(repo, config):
    """A design task's orchestrator; the quality gate would fail if it ever ran."""
    config.tests.command = ["false"]

    def _build(drafts=None, reviews=None):
        architect = FakeArchitect(reviews={ReviewKind.DESIGN: reviews or []})
        author = FakeAuthor(repo, drafts if drafts is not None else [{"docs/edr.md": "# EDR\n\nD1\n"}])
        return Orchestrator(repo, config, architect, author), architect, author
    return _build


def path(task):
    return [t.to_state for t in task.transitions]


def test_review_rounds_then_one_owner_approval_delivers_the_document(design, repo, state_dir):
    orch, architect, author = design(
        drafts=[{"docs/edr.md": "# EDR\n\nD1 draft\n"}, {"docs/edr.md": "# EDR\n\nD1 draft\nD2 from review 1\n"}],
        reviews=[False, True])
    task = orch.start("Write EDR-REBUILD-02: rebuild on a schedule", design=True)

    assert task.kind == "design"
    assert task.state is TaskState.AWAITING_APPROVAL and task.approval.action == "approve_design"
    assert path(task) == ["DRAFTING", "DOC_REVIEW", "DRAFTING", "DOC_REVIEW", "DESIGN_READY",
                          "AWAITING_APPROVAL"]
    # Never the architect, never the quality gate.
    assert architect.requests == [] and task.metrics.test_runs == 0
    # Claude got the reviewer's findings, in the same session.
    assert author.calls[0]["feedback"] is None
    assert "D3 is wrong about today" in author.calls[1]["feedback"]
    assert author.calls[1]["session_id"] == "sess-d"
    # The reviewer read the whole document as it stands, plus what changed.
    last = architect.doc_reviews[-1]
    assert "### docs/edr.md\n\n# EDR\n\nD1 draft\nD2 from review 1" in last["documents"]
    assert "+D2 from review 1" in last["diff"]
    assert task.documents == ["docs/edr.md"]
    assert (state_dir / "artifacts" / task.id / "openai" / "design-review.md").exists()

    task = orch.decide(task.id, True, comment="good")
    assert task.state is TaskState.COMPLETED, task.last_error
    assert git(repo, "show", f"{task.branch}:docs/edr.md") == "# EDR\n\nD1 draft\nD2 from review 1\n"
    assert git(repo, "show", "main:README.md").startswith("# Themis")


def test_a_change_outside_documents_goes_back_unreviewed(design, repo):
    orch, architect, author = design(drafts=[
        {"docs/edr.md": "# EDR\n", "feature.txt": "code\n"},
        {"docs/edr.md": "# EDR\n", "feature.txt": "todo\n"}])
    task = orch.start("Write EDR-X-01", design=True)

    assert task.state is TaskState.AWAITING_APPROVAL
    assert len(architect.doc_reviews) == 1
    assert "Undo your changes to:\n- feature.txt" in author.calls[1]["feedback"]
    assert task.transitions[2].note == "1 non-document change(s)"


def test_nothing_written_goes_back_without_a_review(design):
    orch, architect, author = design(drafts=[{}, {"docs/edr.md": "# EDR\n"}])
    task = orch.start("Write EDR-X-01", design=True)
    assert task.state is TaskState.AWAITING_APPROVAL
    assert "No document was written" in author.calls[1]["feedback"]
    assert len(architect.doc_reviews) == 1


def test_owner_revision_sends_feedback_to_claude_and_back_to_review(design):
    orch, architect, author = design(drafts=[{"docs/edr.md": "# EDR\n\nv1\n"},
                                             {"docs/edr.md": "# EDR\n\nv2\n"}])
    task = orch.start("Write EDR-X-01", design=True)
    task = orch.revise(task.id, "Choice 2: the owner picks per Product, not per Release")

    assert task.state is TaskState.AWAITING_APPROVAL
    assert "Choice 2: the owner picks per Product" in author.calls[1]["feedback"]
    assert len(architect.doc_reviews) == 2
    task = orch.decide(task.id, False, comment="not now")
    assert task.state is TaskState.REJECTED


def test_escalation_after_the_budget_and_accepting_the_findings(design, config):
    config.workflow.max_iterations = 1
    orch, architect, _ = design(drafts=[{"docs/edr.md": "a\n"}, {"docs/edr.md": "b\n"}],
                                reviews=[False, False])
    task = orch.start("Write EDR-X-01", design=True)
    assert task.state is TaskState.ESCALATED

    task = orch.resume(task.id, guidance="D3 stays as written", accept=True)
    assert task.state is TaskState.AWAITING_APPROVAL and task.approval.action == "approve_design"
    assert len(architect.doc_reviews) == 2


def test_escalation_resumed_with_guidance_drafts_again(design, config):
    config.workflow.max_iterations = 1
    orch, architect, author = design(drafts=[{"docs/edr.md": "a\n"}, {"docs/edr.md": "b\n"},
                                             {"docs/edr.md": "c\n"}], reviews=[False, False, True])
    task = orch.start("Write EDR-X-01", design=True)
    task = orch.resume(task.id, guidance="measure D3 on main")
    assert task.state is TaskState.AWAITING_APPROVAL
    assert "measure D3 on main" in author.calls[2]["feedback"]
    # Every later review sees the owner's decision.
    assert "measure D3 on main" in architect.doc_reviews[-1]["request"]


def test_push_and_pr_follow_the_document_approval_and_no_vm_step(design, repo, config, tmp_path):
    remote = tmp_path / "themis.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(repo, "remote", "add", "origin", str(remote))
    gh = tmp_path / "gh"
    body = tmp_path / "body.md"
    gh.write_text(f'#!/bin/sh\ncat > {body}\necho "$*" > {tmp_path}/args\n'
                  'echo "https://github.com/o/themis/pull/9"\n')
    gh.chmod(0o755)
    config.workflow.delivery = "push"
    config.workflow.verification = "vm"
    config.workflow.pull_request = True
    config.workflow.pr_tool = str(gh)
    orch, _, _ = design()
    task = orch.start("Write EDR-REBUILD-02: rebuild on a schedule", design=True)
    assert "approve to push the branch and open the PR" in task.approval.reason

    task = orch.decide(task.id, True)
    assert task.state is TaskState.COMPLETED, task.last_error
    assert task.pull_requests == {"themis": "https://github.com/o/themis/pull/9"}
    assert git(remote, "show", f"{task.branch}:docs/edr.md") == "# EDR\n\nD1\n"
    text = body.read_text()
    assert "- `docs/edr.md`" in text and "design only, no code" in text
    assert text.rstrip().endswith("Generated by chopin")
    # No title from the author: the document's name and the request, marked as docs.
    assert "--title docs: edr: Write EDR-REBUILD-02: rebuild on a schedule" in (tmp_path / "args").read_text()


def test_dry_run_commits_locally_only(design, config):
    config.workflow.delivery = "push"
    orch, _, _ = design()
    task = orch.start("Write EDR-X-01", dry_run=True, design=True)
    assert "commit it on the local branch" in task.approval.reason
    task = orch.decide(task.id, True)
    assert task.state is TaskState.COMPLETED and task.pull_requests == {}


def test_reviewer_gets_the_repository_context_without_the_document_twice(design, repo):
    (repo / "docs").mkdir()
    (repo / "docs" / "EDR-REBUILD-01.md").write_text("# EDR-REBUILD-01\n\nD47 the GUI\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "edr")
    orch, architect, _ = design(drafts=[{"docs/EDR-REBUILD-01.md": "# EDR-REBUILD-01\n\nD47\nD48 new\n"}])
    orch.start("Add D48 to EDR-REBUILD-01 from the review of D47", design=True)
    review = architect.doc_reviews[0]
    assert "D48 new" in review["documents"]
    assert "### File tree" in review["context"] and "D47 the GUI" not in review["context"]
    assert "docs/EDR-REBUILD-01.md (named in the request)" not in review["context"]


def test_cli_design_and_status(repo, config, monkeypatch, tmp_path, capsys):
    cfg = tmp_path / "target.yaml"
    cfg.write_text(f"target: {{name: themis}}\nworkflow: {{state_dir: {config.workflow.state_dir}}}\n")
    calls = []

    def fake_build(repos):
        orch = Orchestrator(repos[0].root, repos[0].cfg, FakeArchitect(),
                            FakeAuthor(repos[0].root, [{"docs/edr.md": "# EDR\n"}]))
        calls.append(orch)
        return orch

    monkeypatch.setattr(cli, "build_orchestrator", fake_build)
    assert cli.main(["-c", str(cfg), "-w", str(repo), "design", "Write", "EDR-X-01"]) == 10
    out = capsys.readouterr().out
    assert "(design only)" in out and "documents:  docs/edr.md" in out
    assert "git diff main...agent/" in out
    assert cli.main(["-c", str(cfg), "-w", str(repo), "--json", "approve"]) == 0
    assert json.loads(capsys.readouterr().out)["state"] == "COMPLETED"


def test_a_document_too_large_to_send_whole_is_reviewed_by_its_diff(design, repo, config):
    config.openai.input_budget_chars = 2_000
    orch, architect, _ = design(drafts=[{"docs/edr.md": "# EDR\n\nD48\n",
                                         "docs/BACKLOG.md": "- item\n" * 300 + "- REBUILD D48\n"}])
    orch.start("Add D48 to EDR-X-01", design=True)
    review = architect.doc_reviews[0]
    assert "### docs/edr.md\n\n# EDR\n\nD48" in review["documents"]
    assert "### docs/BACKLOG.md" not in review["documents"]
    assert "review their changes in the diff: `docs/BACKLOG.md` (2114 bytes)" in review["documents"]
    assert "+- REBUILD D48" in review["diff"]
    total = sum(len(review[k]) for k in ("request", "documents", "context")) + len(review["diff"])
    assert total <= config.openai.input_budget_chars + 20_000


@pytest.fixture
def psirt(repo):
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "EDR-PSIRT-02.md").write_text("# EDR-PSIRT-02\n\nRevision 3.\n\nD12 joins are a person's act.\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "psirt")
    return repo


def test_a_record_is_reviewed_first_then_revised_with_the_findings(design, psirt, config):
    orch, architect, author = design(
        drafts=[{"docs/EDR-PSIRT-02.md": "# EDR-PSIRT-02\n\nRevision 4.\n\nD12 joins are a person's act.\n"}],
        reviews=[False, True])
    task = orch.start("Next review round of EDR-PSIRT-02 revision 3; take in the findings as revision 4",
                      design=True, record="EDR-PSIRT-02")

    assert task.record == "docs/EDR-PSIRT-02.md"
    assert path(task)[:4] == ["DOC_REVIEW", "DRAFTING", "DOC_REVIEW", "DESIGN_READY"]
    first = architect.doc_reviews[0]
    # The reviewer read the record as it stands, before Claude touched it.
    assert "### docs/EDR-PSIRT-02.md\n\n# EDR-PSIRT-02\n\nRevision 3." in first["documents"]
    assert first["diff"] == "" and "Record of decision" not in first["request"]
    assert "docs/EDR-PSIRT-02.md (named in the request)" not in first["context"]
    # Claude's first call is the revision, with the findings and the document named.
    assert "D3 is wrong about today" in author.calls[0]["feedback"]
    assert "+Revision 4." in architect.doc_reviews[1]["diff"]
    task = orch.decide(task.id, True)
    assert task.state is TaskState.COMPLETED, task.last_error


def test_a_record_accepted_as_it_stands_closes_with_nothing_to_deliver(design, psirt, config, tmp_path):
    config.workflow.delivery = "push"   # no remote: a push would fail
    orch, architect, author = design(reviews=[True])
    task = orch.start("Review EDR-PSIRT-02", design=True, record="EDR-PSIRT-02")
    assert author.calls == [] and "as it stands" in task.approval.reason
    assert "nothing to deliver" in task.approval.reason
    task = orch.decide(task.id, True)
    assert task.state is TaskState.COMPLETED, task.last_error
    assert "needed no change" in task.transitions[-1].note and task.pull_requests == {}


def test_cli_design_with_a_record(psirt, config, monkeypatch, tmp_path, capsys):
    cfg = tmp_path / "target.yaml"
    cfg.write_text(f"target: {{name: themis}}\nworkflow: {{state_dir: {config.workflow.state_dir}}}\n")
    monkeypatch.setattr(cli, "build_orchestrator", lambda repos: Orchestrator(
        repos[0].root, repos[0].cfg, FakeArchitect(), FakeAuthor(repos[0].root, [])))
    assert cli.main(["-c", str(cfg), "-w", str(psirt), "design", "Review it",
                     "--record", "EDR-PSIRT-02"]) == 10
    assert "record:     docs/EDR-PSIRT-02.md" in capsys.readouterr().out


def test_the_reviewer_sees_the_owners_revision_as_a_decision(design):
    orch, architect, author = design(drafts=[{"docs/edr.md": "# EDR\n\nv1\n"},
                                             {"docs/edr.md": "# EDR\n\nv2, case per product\n"}])
    task = orch.start("Write EDR-X-01", design=True)
    orch.revise(task.id, "1. One case per product, not per issue.\n2. Drop step I7.")
    last = architect.doc_reviews[-1]["request"]
    assert "Owner decisions" in last and "1. One case per product, not per issue." in last
    assert "Owner decisions" not in architect.doc_reviews[0]["request"]


def test_long_steps_say_when_they_start_while_they_run_and_when_they_end(repo, config):
    import time

    class SlowAuthor(FakeAuthor):
        def write_document(self, request, **kw):
            time.sleep(0.25)
            return super().write_document(request, **kw)

    events = []
    orch = Orchestrator(repo, config, FakeArchitect(), SlowAuthor(repo, [{"docs/edr.md": "# EDR\n"}]),
                        on_event=lambda msg, task: events.append(msg))
    orch.heartbeat_seconds = 0.05
    orch.start("Write EDR-X-01", design=True)
    start = events.index("Claude Code: writing the document...")
    assert "still working" in events[start + 1]
    assert any(e.startswith("  done in ") for e in events[start:])
    assert any(e.startswith("Claude Code: $0.20 this round, $0.20 so far") for e in events)
    assert any(e.startswith("OpenAI design review, round 1: sending ") for e in events)
    assert "  design review: accept, 0 finding(s), 0 blocking" in events
    assert any(e.startswith("DOC_REVIEW -> DESIGN_READY  (design review accepted)") for e in events)


def test_the_reviewer_gets_every_file_and_knows_the_tree_is_complete(design, repo):
    deep = repo / "internal" / "knowledge" / "adapters" / "store"
    deep.mkdir(parents=True)
    for i in range(1600):   # more files than the old 1500-line cut
        (repo / f"a{i:04d}.txt").write_text("x\n")
    (deep / "store.go").write_text("package store\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "many files")
    orch, architect, _ = design()
    orch.start("Write EDR-X-01", design=True)
    ctx = architect.doc_reviews[0]["context"]
    assert "### File tree (complete: all 1604 files" in ctx
    assert "internal/knowledge/adapters/store/: store.go" in ctx


def test_a_tree_too_large_lists_folders_and_says_it_is_incomplete(monkeypatch):
    from themis_ai import orchestrator as o
    monkeypatch.setattr(o, "TREE_BUDGET_CHARS", 50)
    tree = o._file_tree(["README.md", "internal/a/x.go", "internal/a/y.go", "internal/b/z.go"])
    assert tree.startswith("### File tree (INCOMPLETE: folders only, 4 files in all")
    assert "internal/a/ (2 files)" in tree and "x.go" not in tree


def test_the_cost_budget_restarts_when_the_owner_steps_in(design, config):
    config.workflow.max_cost_usd = 0.5    # a fake draft costs $0.20; a fake review next to nothing
    orch, _, author = design(drafts=[{"docs/edr.md": f"{c}\n"} for c in "abcde"],
                             reviews=[True, False, False, False])
    task = orch.start("Write EDR-X-01", design=True)       # draft a: $0.20, accepted
    task = orch.revise(task.id, "change b")                 # the window restarts at $0.20
    # Counted from the revise: b ($0.20) and c ($0.40) stay within $0.50, d ($0.60) does not.
    # Counted from the start, c would already have been the last ($0.60 in all).
    assert task.state is TaskState.ESCALATED
    assert len(author.calls) == 4
    assert task.cost_window_start == pytest.approx(0.2, abs=0.01)
    assert "since the owner last stepped in" in task.transitions[-1].note


def test_revise_no_review_brings_the_document_straight_back(design):
    orch, architect, author = design(drafts=[{"docs/edr.md": "# EDR\n\nv1\n"},
                                             {"docs/edr.md": "# EDR\n\nv2 from my review\n"}])
    task = orch.start("Write EDR-X-01", design=True)
    task = orch.revise(task.id, "My ChatGPT review: P1 ...", review=False)
    assert task.state is TaskState.AWAITING_APPROVAL
    assert len(architect.doc_reviews) == 1 and len(author.calls) == 2
    assert "review skipped at the owner's request" in task.transitions[-2].note
    # The next revise is reviewed again.
    task = orch.revise(task.id, "One more change")
    assert len(architect.doc_reviews) == 2


def test_no_review_is_refused_for_a_feature(build):
    orch, _, _ = build()
    orch.cfg.workflow.require_design_approval = True
    task = orch.start("Make feature.txt say done")
    with pytest.raises(RuntimeError, match="--no-review is for design tasks"):
        orch.revise(task.id, "x", review=False)


def test_the_reviewer_sees_its_previous_review_and_the_authors_answer(design):
    orch, architect, _ = design(drafts=[{"docs/edr.md": "v1\n"}, {"docs/edr.md": "v2\n"}],
                                reviews=[False, True])
    orch.start("Write EDR-X-01", design=True)
    first, second = architect.doc_reviews
    assert "Your previous review" not in first["request"]
    assert "## Your previous review\n\n# Design review: REJECT" in second["request"]
    assert "D3 is wrong about today" in second["request"]
    assert "## The author's answer to it\n\nwrote docs/edr.md" in second["request"]
    assert "whether it is resolved, partly resolved or still open" in second["request"]


def test_medium_findings_go_back_in_a_design_task(design, repo, config):
    from themis_ai.agents.base import Finding, Review, Usage

    class MediumReviewer(FakeArchitect):
        def review_document(self, request, documents, diff, repo_context):
            self.doc_reviews.append({"request": request})
            if len(self.doc_reviews) == 1:
                return Review(ReviewKind.DESIGN, True, "ok but", [Finding("medium", "atomicity unstated",
                                                                          "docs/edr.md § D9", "say it")])
            return Review(ReviewKind.DESIGN, True, "ok", [], Usage())

    author = FakeAuthor(repo, [{"docs/edr.md": "v1\n"}, {"docs/edr.md": "v2\n"}])
    orch = Orchestrator(repo, config, MediumReviewer(), author)
    task = orch.start("Write EDR-X-01", design=True)
    assert "atomicity unstated" in author.calls[1]["feedback"]
    assert task.state is TaskState.AWAITING_APPROVAL


def test_design_review_context_is_the_tree_claude_md_and_the_cited_files(design, repo, config):
    (repo / "CLAUDE.md").write_text("# Rules\n\nR1 console logs.\n")
    (repo / "internal" / "kn").mkdir(parents=True)
    (repo / "internal" / "kn" / "store.go").write_text("package kn // FENCE\n")
    (repo / "internal" / "kn" / "other.go").write_text("package kn // NOT CITED\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "code")
    config.workflow.context_globs = ["README.md"]
    orch, architect, _ = design(drafts=[{"docs/edr.md": "D9 changes `internal/kn/store.go`.\n"}])
    orch.start("Write EDR-X-01", design=True)
    ctx = architect.doc_reviews[0]["context"]
    assert ctx.startswith("### File tree (complete:")
    assert "R1 console logs." in ctx
    assert "### internal/kn/store.go (cited by the document)\n\npackage kn // FENCE" in ctx
    assert "NOT CITED" not in ctx and "### README.md" not in ctx


def test_review_record_once_at_a_commit_without_a_task(design, psirt, config, state_dir):
    old = git(psirt, "rev-parse", "HEAD").strip()
    (psirt / "docs" / "EDR-PSIRT-02.md").write_text("# EDR-PSIRT-02\n\nRevision 16.\n")
    git(psirt, "commit", "-qam", "r16")
    orch, architect, author = design(reviews=[False])
    review, saved = orch.review_record("EDR-PSIRT-02", at=old)
    assert not review.accepted and author.calls == []
    assert "### docs/EDR-PSIRT-02.md (as of " in architect.doc_reviews[0]["documents"]
    assert "Revision 3." in architect.doc_reviews[0]["documents"]
    assert "Revision 16" not in architect.doc_reviews[0]["documents"]
    assert saved.parent == state_dir / "reviews" and "# Design review: REJECT" in saved.read_text()
    assert not (state_dir / "tasks").exists() or not list((state_dir / "tasks").iterdir())


def test_design_review_context_follows_identifiers_and_named_records(design, repo):
    (repo / "internal").mkdir(exist_ok=True)
    (repo / "internal" / "feed.go").write_text("const nvdPublishedPageSize = 200\n")
    (repo / "docs").mkdir(exist_ok=True)
    (repo / "docs" / "EDR-KNOWLEDGE-01.md").write_text("# EDR-KNOWLEDGE-01\n\nD5 cards are lazy.\n")
    (repo / "docs" / "EDR-UNNAMED-01.md").write_text("# not named\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", "code")
    orch, architect, _ = design(drafts=[{"docs/edr.md": "The page is `nvdPublishedPageSize`; "
                                                       "see EDR-KNOWLEDGE-01 D5.\n"}])
    orch.start("Write EDR-X-01", design=True)
    ctx = architect.doc_reviews[0]["context"]
    assert "`nvdPublishedPageSize`:\ninternal/feed.go:1:const nvdPublishedPageSize = 200" in ctx
    assert "### docs/EDR-KNOWLEDGE-01.md (a record the document names)\n\n# EDR-KNOWLEDGE-01" in ctx
    assert "not named" not in ctx


def test_export_then_revise_from_a_file_without_review(design, repo, config, monkeypatch, tmp_path, capsys):
    cfg = tmp_path / "target.yaml"
    cfg.write_text(f"target: {{name: themis}}\nworkflow: {{state_dir: {config.workflow.state_dir}}}\n")
    architect = FakeArchitect()
    author = FakeAuthor(repo, [{"docs/edr.md": "# EDR\n\nrevision 1\n"},
                               {"docs/edr.md": "# EDR\n\nrevision 2, from ChatGPT's review\n"}])
    monkeypatch.setattr(cli, "build_orchestrator",
                        lambda repos: Orchestrator(repos[0].root, repos[0].cfg, architect, author))
    base = ["-c", str(cfg), "-w", str(repo)]
    assert cli.main(base + ["design", "Write EDR-X-01"]) == 10
    capsys.readouterr()

    out = tmp_path / "upload"
    assert cli.main(base + ["export", "-o", str(out)]) == 0
    assert capsys.readouterr().out.strip() == str(out / "edr.md")
    assert (out / "edr.md").read_text() == "# EDR\n\nrevision 1\n"

    review = tmp_path / "review.md"
    review.write_text("P1: the fence must be compare-and-advance.\n")
    assert cli.main(base + ["revise", "-f", str(review), "--no-review"]) == 10
    assert "P1: the fence must be compare-and-advance." in author.calls[1]["feedback"]
    assert len(architect.doc_reviews) == 1
    assert cli.main(base + ["revise", "-f", str(tmp_path / "missing.md")]) == 2
    assert "missing.md" in capsys.readouterr().err


class TitledAuthor(FakeAuthor):
    """Like FakeAuthor, but ends its summary with the Title line the prompt asks for."""

    def __init__(self, root, drafts, titles):
        super().__init__(root, drafts)
        self.titles = list(titles)

    def write_document(self, request, **kw):
        result = super().write_document(request, **kw)
        result.summary += f"\n\nTitle: {self.titles.pop(0)}"
        return result


def _remote_and_gh(repo, config, tmp_path):
    remote = tmp_path / "themis.git"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    git(repo, "remote", "add", "origin", str(remote))
    gh = tmp_path / "gh"
    gh.write_text(f'#!/bin/sh\ncat > /dev/null\necho "$*" > {tmp_path}/args\n'
                  'echo "https://github.com/o/themis/pull/9"\n')
    gh.chmod(0o755)
    config.workflow.delivery = "push"
    config.workflow.pull_request = True
    config.workflow.pr_tool = str(gh)


def test_the_pr_is_titled_by_the_documents_as_they_now_stand(design, repo, config, tmp_path):
    _remote_and_gh(repo, config, tmp_path)
    author = TitledAuthor(repo, [{"docs/edr.md": "r4\n"}, {"docs/edr.md": "r18\n"}],
                          ["docs: EDR-X-01 revision 4", "docs: EDR-X-01 revision 18, fence lowering"])
    orch = Orchestrator(repo, config, FakeArchitect(), author)
    task = orch.start("Next review round of EDR-X-01 revision 3", design=True)
    task = orch.revise(task.id, "Revision 18: ...")
    task = orch.decide(task.id, True)
    assert task.state is TaskState.COMPLETED, task.last_error
    assert "--title docs: EDR-X-01 revision 18, fence lowering " in (tmp_path / "args").read_text()


def test_the_owner_can_title_the_pr_on_approve(design, repo, config, tmp_path):
    _remote_and_gh(repo, config, tmp_path)
    orch, _, _ = design()
    task = orch.start("Next review round of EDR-X-01", design=True)
    task = orch.decide(task.id, True, title="docs: EDR-X-01, PSIRT intelligence and triage")
    assert "--title docs: EDR-X-01, PSIRT intelligence and triage " in (tmp_path / "args").read_text()


def test_claudes_title_line_is_asked_for():
    from themis_ai.agents import prompts
    assert "Title: <title>" in prompts.DOCUMENT_WRITER
