"""Agent orchestrator: task planner, agent router, workflow engine.

The orchestrator drives a task through an explicit state machine. Each state
has one handler; a handler does one unit of work, records its outputs, and
transitions. State is saved after every step, so a task can be resumed after a
crash, a human approval, or an escalation.

    NEW → ANALYZING → DESIGN_READY → IMPLEMENTING → TESTING
                                                     │  ▲
                                            fail ────┘  └──── FIXING ◀─┐
                                                     │                 │
                                          CODE_REVIEW ── reject ───────┤
                                                     │                 │
                                      SECURITY_REVIEW ── reject ───────┤
                                                     │                 │
                                         FINAL_REVIEW ── reject ───────┘
                                                     │
                                  APPROVED → COMMITTED → COMPLETED

A design task (``chopin design``) delivers a document instead of code:

    NEW → DRAFTING → DOC_REVIEW ── reject ──▶ DRAFTING
                         │
                    DESIGN_READY (owner: approve | reject | revise → DRAFTING)
                         │
               APPROVED → COMMITTED → COMPLETED

A fix cycle past the task's iteration budget (or its cost budget) escalates
to a human instead of looping forever.
"""

from __future__ import annotations

import re
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Callable

from .agents.base import ArchitectReviewer, Implementer, Review, ReviewKind, Spec, Usage
from .config import Repo, RuntimeConfig, resolve_state_dir
from .gitops import GitError, LocalGit, compare_url
from .guardrails import ApprovalRequired, GuardrailViolation, Guardrails
from .state import PendingApproval, RepoWork, StateManager, Task, TaskState, _now
from .workspace import Workspace, glob_match

# Agent artifacts, relative to <state dir>/artifacts/<task id>/. They are kept
# outside the target repository: the target only ever receives code.
ARTIFACTS = {
    "architecture": "openai/architecture.md",
    ReviewKind.CODE: "openai/review.md",
    ReviewKind.SECURITY: "openai/security.md",
    ReviewKind.FINAL: "openai/final-review.md",
    ReviewKind.DESIGN: "openai/design-review.md",
    "implementation": "claude/implementation.md",
    "tests": "claude/test-results.md",
    "vm": "vm-checklist.md",
}

REVIEW_STATE = {
    TaskState.CODE_REVIEW: ReviewKind.CODE,
    TaskState.SECURITY_REVIEW: ReviewKind.SECURITY,
    TaskState.FINAL_REVIEW: ReviewKind.FINAL,
}

EventSink = Callable[[str, Task], None]


class PreflightError(RuntimeError):
    pass


@dataclass
class RepoCtx:
    """A repository the orchestrator can work in: its config, git and workspace."""

    name: str
    root: Path
    cfg: RuntimeConfig
    git: LocalGit
    ws: Workspace


class Orchestrator:
    def __init__(self, workspace: Path, config: RuntimeConfig, architect: ArchitectReviewer,
                 implementer: Implementer, on_event: EventSink | None = None,
                 others: list[Repo] | None = None):
        """``workspace``/``config`` is the primary repository; ``others`` are the
        further repositories a feature may also change (see ``load_project``)."""
        self.root = workspace.resolve()
        self.cfg = config
        self.state_root = resolve_state_dir(config, self.root)
        self.state = StateManager(self.state_root)
        self.guard = Guardrails(config.guardrails, self.root, audit=self.state.audit)
        self.git = LocalGit(self.root, self.guard)
        self.ws = Workspace(self.root, self.guard)
        self.architect = architect
        self.implementer = implementer
        self._emit = on_event or (lambda _msg, _task: None)
        self.primary = config.target.name or self.root.name
        self.repos: dict[str, RepoCtx] = {
            self.primary: RepoCtx(self.primary, self.root, config, self.git, self.ws)}
        for other in others or []:
            root = other.root.resolve()
            guard = Guardrails(other.cfg.guardrails, root, audit=self.state.audit)
            self.repos[other.name] = RepoCtx(other.name, root, other.cfg,
                                             LocalGit(root, guard), Workspace(root, guard))

    # ------------------------------------------------------------------ API
    def start(self, request: str, bases: dict[str, str] | None = None, *,
              dry_run: bool = False, design: bool = False, record: str | None = None) -> Task:
        """Task planner entry point: create a task on its own branch and run it.

        ``bases`` overrides the base branch per repository name (e.g. Themis work
        that builds on an integration branch instead of main). ``design`` makes
        it a design task: the deliverable is a document in the primary
        repository, the others are context. ``record`` names a design record
        (a path, or a file name without its extension, e.g. EDR-REBUILD-01):
        the approved one a feature builds a step of, or the one a design task
        revises, which the reviewer then reads first, as it stands.
        """
        bases = dict(bases or {})
        unknown = set(bases) - set(self.repos)
        if unknown:
            raise PreflightError(f"unknown repository in --base: {', '.join(sorted(unknown))}")
        wf = self.cfg.workflow
        base = bases.pop(self.primary, wf.base_branch)
        self._preflight(base)
        record_path = self._resolve_record(record) if record else ""
        task = Task.create(request, base, wf.branch_prefix, wf.max_iterations, repo=self.primary,
                           kind="design" if design else "feature")
        task.base_overrides = bases
        task.dry_run = dry_run
        task.record = record_path
        self.git.create_branch(task.branch, task.base_branch)
        self.state.save(task)
        self._emit(f"created task {task.id} on branch {task.branch}", task)
        return self.advance(task)

    def resume(self, task_id: str | None = None, guidance: str | None = None,
               accept: bool = False) -> Task:
        task = self.state.load(task_id)
        if task.state is TaskState.ESCALATED and accept:
            # The owner read the review that escalated and accepts its remaining findings:
            # no fix round, the task moves on to the next gate.
            review = TaskState(task.transitions[-1].from_state) if task.transitions else None
            if review is TaskState.DOC_REVIEW:
                if guidance:
                    task.owner_guidance.append(guidance)
                self.state.record_decision(task, "owner-accepted-findings", {
                    "review": review.value, "guidance": guidance})
                self.state.audit({"type": "findings_accepted", "task": task.id,
                                  "review": review.value})
                task.pending_feedback = None
                task.transition(TaskState.DESIGN_READY, "owner accepted the remaining design findings")
                self.state.save(task)
                return self.advance(task)
            if review not in REVIEW_STATE:
                raise RuntimeError(f"task {task.id} did not escalate from a review; "
                                   "nothing to accept (use resume -g instead)")
            if guidance:
                task.owner_guidance.append(guidance)
            self.state.record_decision(task, "owner-accepted-findings", {
                "review": review.value, "guidance": guidance})
            self.state.audit({"type": "findings_accepted", "task": task.id,
                              "review": review.value})
            task.pending_feedback = None
            task.transition(self._next_gate(review),
                            f"owner accepted the remaining {REVIEW_STATE[review].value} findings")
        elif task.state is TaskState.ESCALATED:
            # A human has looked at the escalation: extend the budget and retry.
            self._fresh_budgets(task)
            task.metrics.iterations += 1
            if guidance:
                task.owner_guidance.append(guidance)
                task.pending_feedback = f"{task.pending_feedback or ''}\n\n## Guidance from the owner\n\n{guidance}"
            task.transition(self._rework_state(task), "resumed by owner after escalation")
        elif task.state is TaskState.FAILED and task.resume_state:
            task.transition(task.resume_state, "retry after failure")
            task.last_error = None
        elif task.state is TaskState.AWAITING_APPROVAL and task.approval and task.approval.granted is not None:
            task.transition(task.resume_state or TaskState.NEW, "approval decided")
        self.state.save(task)
        return self.advance(task)

    def decide(self, task_id: str | None, granted: bool, *, by: str = "owner",
               comment: str | None = None, title: str | None = None) -> Task:
        """Record a human approve/reject for the pending approval, then resume.
        ``title`` sets the pull request's title (and the final commit's)."""
        task = self.state.load(task_id)
        if title:
            task.pr_title = title.strip()
        if task.state is not TaskState.AWAITING_APPROVAL or task.approval is None:
            raise RuntimeError(f"task {task.id} is not awaiting approval (state {task.state.value})")
        task.approval.granted = granted
        task.approval.decided_at = _now()
        task.approval.decided_by = by
        task.approval.comment = comment
        self.state.record_decision(task, "human-approval", asdict(task.approval))
        self.state.audit({"type": "approval", "task": task.id, "action": task.approval.action,
                          "granted": granted, "by": by, "comment": comment})
        self.state.save(task)
        return self.resume(task.id)

    def revise(self, task_id: str | None, feedback: str, *, by: str = "owner",
               review: bool = True) -> Task:
        """Design discussion: send the owner's feedback on the proposed design back
        to the architect for a new round. Only while the design awaits approval."""
        task = self.state.load(task_id)
        if (task.state is not TaskState.AWAITING_APPROVAL or task.approval is None
                or task.approval.action != "approve_design"):
            raise RuntimeError(f"task {task.id} has no design awaiting approval (state {task.state.value})")
        if not review and task.kind != "design":
            raise RuntimeError("--no-review is for design tasks: a feature's design is always reviewed")
        round_no = len(task.design_rounds) + 1
        entry = {"round": round_no, "at": _now(), "by": by, "feedback": feedback}
        task.design_rounds.append(entry)
        self.state.record_decision(task, "design-revision", entry)
        self.state.audit({"type": "design_revision", "task": task.id, "round": round_no, "by": by})
        task.approval = None
        if task.kind == "design":
            # The document is in the branch: Claude revises it and the reviewer reads it again.
            task.pending_feedback = f"## The owner's feedback on the document\n\n{feedback}"
            # The reviewer must see it too: a change the owner asked for is sourced,
            # not invented, and is not reopened.
            task.owner_guidance.append(feedback)
            # The owner brings a review of their own: Claude applies it, and the
            # document comes back to the owner without chopin's review.
            task.skip_next_review = not review
            self._fresh_budgets(task)
            task.transition(TaskState.DRAFTING, f"revision {round_no} requested by {by}")
            self.state.save(task)
            return self.advance(task)
        # Keep every proposed design; the architect then writes the next one.
        prior = self.state.read_artifact(task.id, ARTIFACTS["architecture"])
        if prior:
            self.state.write_artifact(task.id, f"openai/architecture-r{round_no - 1}.md", prior)
        self._fresh_budgets(task)
        task.transition(TaskState.ANALYZING, f"design revision {round_no} requested by {by}")
        self.state.save(task)
        return self.advance(task)

    def abort(self, task_id: str | None = None, reason: str = "aborted by owner") -> Task:
        """Stop a task and return to the base branch. The feature branch is kept."""
        task = self.state.load(task_id)
        if not task.is_terminal:
            task.transition(TaskState.ABORTED, reason)
            self.state.save(task)
        if self.git.current_branch() != task.base_branch and self.git.is_clean():
            self.git.checkout(task.base_branch)
        for work in task.secondary.values():
            repo = self.repos.get(work.name)
            if repo and repo.git.current_branch() != work.base_branch and repo.git.is_clean():
                repo.git.checkout(work.base_branch)
        return task

    def verify(self, task_id: str | None, evidence: str, *, by: str = "owner",
               where: str = "vm") -> Task:
        """The owner tried the feature (on the enterprise VM, or ``where``) and it works: close it."""
        task = self._awaiting_vm(task_id)
        result = {"at": _now(), "by": by, "passed": True, "where": where, "evidence": evidence}
        task.vm_results.append(result)
        self.state.record_decision(task, "vm-verification", result)
        self.state.audit({"type": "vm_verification", "task": task.id, "passed": True, "by": by,
                          "where": where})
        task.transition(TaskState.COMPLETED, f"verified on {_place(where)} by {by}")
        self.state.save(task)
        return task

    def reopen(self, task_id: str | None, failure: str, *, by: str = "owner",
               where: str = "vm") -> Task:
        """The owner's test failed: feed what failed back into the fix loop."""
        task = self._awaiting_vm(task_id)
        result = {"at": _now(), "by": by, "passed": False, "where": where, "evidence": failure}
        task.vm_results.append(result)
        self.state.record_decision(task, "vm-verification", result)
        self.state.audit({"type": "vm_verification", "task": task.id, "passed": False, "by": by,
                          "where": where})
        context = ("on the enterprise VM (Themis and the Harness together)" if where == "vm"
                   else f"on {where}")
        task.pending_feedback = f"The feature failed when the owner tried it {context}:\n\n{failure}"
        self._fresh_budgets(task)
        task.metrics.iterations += 1
        task.transition(TaskState.FIXING, f"failed on {_place(where)}; reopened by {by}")
        self.state.save(task)
        return self.advance(task)

    # ------------------------------------------------------- workflow engine
    def advance(self, task: Task) -> Task:
        handlers: dict[TaskState, Callable[[Task], None]] = {
            TaskState.NEW: lambda t: t.transition(
                TaskState.ANALYZING if t.kind != "design"
                else TaskState.DOC_REVIEW if t.record else TaskState.DRAFTING),
            TaskState.DRAFTING: self._draft,
            TaskState.DOC_REVIEW: self._doc_review,
            TaskState.ANALYZING: self._analyze,
            TaskState.DESIGN_READY: self._design_gate,
            TaskState.IMPLEMENTING: self._implement,
            TaskState.FIXING: self._implement,
            TaskState.TESTING: self._test,
            TaskState.CODE_REVIEW: self._review,
            TaskState.SECURITY_REVIEW: self._review,
            TaskState.FINAL_REVIEW: self._review,
            TaskState.APPROVED: self._commit,
            TaskState.COMMITTED: self._deliver,
        }
        self._ensure_on_branch(task)
        while task.state in handlers:
            before = task.state
            try:
                handlers[task.state](task)
            except ApprovalRequired as e:
                self._request_approval(task, e.verdict.action, e.verdict.reason)
            except GuardrailViolation as e:
                self._fail(task, before, f"guardrail: {e}")
            except Exception as e:  # noqa: BLE001 - any agent/tool failure is recorded, not raised
                self._fail(task, before, f"{type(e).__name__}: {e}")
            self.state.save(task)
            if task.state is not before:
                note = task.transitions[-1].note if task.transitions else ""
                self._emit(f"{before.value} -> {task.state.value}"
                           + (f"  ({note[:160]})" if note else ""), task)
        return task

    # ------------------------------------------------------------- handlers
    def _context(self, task: Task, skip: set[str] | None = None, budget: int | None = None) -> str:
        """The repository context for the architect or the design reviewer:
        every repository of the project, primary first, within ``budget``
        characters altogether (default: the whole input budget). ``skip``
        leaves out primary-repository files the caller sends on their own."""
        left = self.cfg.openai.input_budget_chars if budget is None else budget
        # Naming the record's path makes it one of the files sent whole and first.
        primary_request = f"{task.request} {task.record}" if task.record else task.request
        if len(self.repos) == 1:
            return self._repo_context(primary_request, self.repos[self.primary], skip, left)
        parts = []
        for name, repo in self.repos.items():
            heading = f"# Repository: {name}{' (primary)' if name == self.primary else ''}\n\n"
            if left <= len(heading):
                parts.append(heading + "(left out: the input budget is spent)")
                continue
            body = (self._repo_context(primary_request, repo, skip, left - len(heading))
                    if name == self.primary else self._repo_context(task.request, repo, None,
                                                                    left - len(heading)))
            parts.append(heading + body)
            left -= len(heading) + len(body)
        return "\n\n".join(parts)

    def _analyze(self, task: Task) -> None:
        context = self._context(task)
        request = self._design_request(task)
        with self._working(task, f"OpenAI architect: designing from {_k(len(request) + len(context))} "
                                 "characters of context"):
            spec = self.architect.design(request, context)
        self._account(task, spec.usage, "openai")
        unknown = [r for r in spec.repositories if r not in self.repos]
        if unknown:
            spec.open_questions.append(
                f"The specification names repositories chopin does not have: {', '.join(unknown)}.")
        spec.repositories = [self.primary] + [
            r for r in dict.fromkeys(spec.repositories) if r in self.repos and r != self.primary]
        task.spec = {k: v for k, v in asdict(spec).items() if k != "usage"}
        self._write_artifact(task, "architecture", spec.to_markdown())
        self.state.record_decision(task, "architecture", task.spec)
        task.transition(TaskState.DESIGN_READY, spec.summary[:200])

    def _design_request(self, task: Task) -> str:
        """The request, plus — in a design discussion — the current design and
        every round of the owner's feedback, so the architect revises rather
        than starting over."""
        request = task.request + self._record_brief(task)
        if not task.design_rounds or not task.spec:
            return request
        rounds = "\n\n".join(f"### Round {r['round']}\n\n{r['feedback']}" for r in task.design_rounds)
        return (f"{request}\n\n## Design under discussion (your previous specification)\n\n"
                f"{self._spec(task).to_markdown()}\n\n## The owner's feedback on it\n\n{rounds}\n\n"
                "Produce a revised specification that addresses every point of the feedback. "
                "Change only what the feedback asks for: where it names a section, change that "
                "section and keep the others as they were, word for word, unless the change "
                "forces an update (say which under risks). "
                "Where you disagree, keep your position and say why under risks.")

    def _design_gate(self, task: Task) -> None:
        if task.kind == "design":
            self._document_gate(task)
            return
        wf = self.cfg.workflow
        needs_owner = wf.require_design_approval or (
            wf.pause_on_open_questions and bool(self._spec(task).open_questions))
        if needs_owner:
            status = self._approval_status(task, "approve_design")
            if status is None:
                raise ApprovalRequired(self.guard.check("approve_design"))
            task.approval = None
            if status is False:
                task.transition(TaskState.REJECTED, "design rejected by owner")
                return
        self._open_secondary_branches(task)
        task.transition(TaskState.IMPLEMENTING)

    # ---------------------------------------------------------- design tasks
    def _draft(self, task: Task) -> None:
        revising = task.pending_feedback is not None
        request = task.request + (f"\n\nThe document under work is `{task.record}`."
                                  if task.record else "")
        with self._working(task, "Claude Code: " + ("revising the document" if revising
                                                     else "writing the document")):
            result = self.implementer.write_document(
                request, feedback=task.pending_feedback, session_id=task.claude_session_id,
                env=self._run_env(task) or None)
        self._account(task, result.usage, "claude")
        self._emit(f"Claude Code: ${result.usage.cost_usd:.2f} this round, "
                   f"${task.metrics.claude_cost_usd:.2f} so far", task)
        if result.session_id:
            task.claude_session_id = result.session_id
        heading = f"Revision {task.metrics.iterations}" if revising else "First draft"
        self._append_artifact(task, "implementation", f"## {heading}\n\n{result.summary}\n")
        if not result.ok:
            raise RuntimeError(f"design author failed: {result.summary[:500]}")
        task.last_author_summary = result.summary
        label = f"revise {task.metrics.iterations}" if revising else "draft"
        self._commit_all(task, f"wip({task.id}): {label}\n\n{task.request}", actor="claude")
        task.pending_feedback = None
        task.transition(TaskState.DOC_REVIEW, label)

    def _doc_review(self, task: Task) -> None:
        changed = self.git.changed_files(task.base_branch)
        # A record under revision is reviewed even before anything has changed.
        if not changed and not task.record:
            self._to_fixing(task, "No document was written: nothing changed relative to "
                                  f"{task.base_branch}. Write the document the task asks for.", "empty diff")
            return
        outside = [f for f in changed
                   if not any(glob_match(f, g) for g in self.cfg.workflow.design_paths)]
        if outside:
            self._to_fixing(task, "This is a design task: change only design documents "
                                  f"({', '.join(self.cfg.workflow.design_paths)}). Undo your changes to:\n"
                            + "\n".join(f"- {f}" for f in outside), f"{len(outside)} non-document change(s)")
            return
        task.documents = list(dict.fromkeys(
            ([task.record] if task.record else []) + [f for f in changed if (self.root / f).exists()]))
        if task.skip_next_review:
            task.skip_next_review = False
            self.state.record_decision(task, "design-review-skipped", {"by": "owner"})
            task.transition(TaskState.DESIGN_READY, "review skipped at the owner's request "
                                                     "(revise --no-review)")
            return
        oa = self.cfg.openai
        diff = self.git.diff(task.base_branch)
        # Documents go whole, smallest first, in up to half the input budget; a
        # larger one (e.g. a backlog of 750k characters) is reviewed by its diff.
        texts = {f: self.ws.read_file(f) for f in task.documents}
        whole, by_diff, used = [], [], 0
        for f in sorted(task.documents, key=lambda f: len(texts[f])):
            if used + len(texts[f]) <= oa.input_budget_chars // 2:
                whole.append(f)
                used += len(texts[f])
            else:
                by_diff.append(f)
        documents = "\n\n".join(f"### {f}\n\n{texts[f]}" for f in whole) \
            or "(the task only deleted documents)"
        if by_diff:
            documents += ("\n\nToo large to send whole; review their changes in the diff: "
                          + ", ".join(f"`{f}` ({(self.root / f).stat().st_size} bytes)" for f in by_diff))
        request = self._review_request(task)
        previous = self.state.read_artifact(task.id, ARTIFACTS[ReviewKind.DESIGN])
        if previous and task.last_author_summary:
            request += ("\n\n## Your previous review\n\n" + previous
                        + "\n\n## The author's answer to it\n\n" + task.last_author_summary
                        + "\n\nStart your summary by saying, for each previous finding, whether it "
                          "is resolved, partly resolved or still open. Do not raise again a finding "
                          "the author answered with a reason you accept.")
        # The context gets what the documents, the diff and the request leave,
        # and no more than the design-review context budget.
        left = (oa.input_budget_chars - len(documents) - min(len(diff), oa.diff_budget_chars)
                - len(request) - 20_000)
        context = self._cited_context(texts, skip=set(task.documents),
                                      budget=max(min(left, oa.design_review_context_chars), 0))
        rounds = sum(1 for t in task.transitions if t.to_state == TaskState.DOC_REVIEW.value)
        size = len(request) + len(documents) + min(len(diff), oa.diff_budget_chars) + len(context)
        with self._working(task, f"OpenAI design review, round {rounds}: sending {_k(size)} characters"):
            review = self.architect.review_document(request, documents, diff, context)
        self._account(task, review.usage, "openai")
        self._emit_verdict(task, review, self.cfg.workflow.design_block_on_severity)
        self._write_artifact(task, ReviewKind.DESIGN, review.to_markdown())
        self.state.record_decision(task, "design-review", {
            "accepted": review.accepted, "summary": review.summary,
            "findings": [asdict(f) for f in review.findings]})
        blocking = review.blocking(self.cfg.workflow.design_block_on_severity)
        if not review.accepted or blocking:
            self._to_fixing(task, self._review_feedback(review, blocking),
                            f"design review rejected ({len(blocking)} blocking)")
            return
        task.transition(TaskState.DESIGN_READY, "design review accepted")

    def _cited_context(self, texts: dict[str, str], skip: set[str], budget: int) -> str:
        """A design review's context, within ``budget``: the primary repository's
        complete file tree and CLAUDE.md; every file the documents cite by path
        (in any repository of the project); where the code identifiers they name
        are used (``nvdPublishedPageSize``, ``value.SelectRanges``); then the
        records they name (``EDR-KNOWLEDGE-01``), whole, smallest first."""
        text = "\n".join(texts.values())
        paths = set(re.findall(r"[A-Za-z0-9_.\-]+(?:/[A-Za-z0-9_.\-]+)+", text))
        names = set(re.findall(r"\b[A-Z][A-Z0-9]*(?:-[A-Z0-9]+)+\b", text))
        idents = sorted(set(re.findall(r"\b[a-z][a-z0-9]*(?:[A-Z][a-z0-9]*)+\b", text))
                        | set(re.findall(r"\b[a-z][a-z0-9]*\.[A-Z][A-Za-z0-9]+\b", text)))
        parts = [_file_tree(self.ws.all_files())]
        if (self.root / "CLAUDE.md").exists() and "CLAUDE.md" not in skip:
            parts.append(f"### CLAUDE.md\n\n{self.ws.read_file('CLAUDE.md')}")
        cited, records = [], []
        for name, repo in self.repos.items():
            label = "" if name == self.primary else f"{name}:"
            for f in repo.ws.all_files():
                if name == self.primary and (f in skip or f == "CLAUDE.md"):
                    continue
                if f in paths:
                    cited.append((label + f, repo.ws.read_file(f)))
                elif f.endswith(".md") and Path(f).stem in names:
                    records.append((label + f, repo.ws.read_file(f)))
        parts += [f"### {f} (cited by the document)\n\n{t}" for f, t in sorted(cited, key=lambda c: len(c[1]))]
        refs = []
        for ident in idents[:80]:
            hits = [h for h in self.ws.search_code(ident, limit=8) if not h.endswith(".md") and ".md:" not in h]
            if hits:
                refs.append(f"`{ident}`:\n" + "\n".join(hits[:5]))
        if refs:
            parts.append("### Where the document's code identifiers are used\n\n" + "\n\n".join(refs))
        parts += [f"### {f} (a record the document names)\n\n{t}"
                  for f, t in sorted(records, key=lambda c: len(c[1]))]
        out, used = [], 0
        for part in parts:
            if used + len(part) > budget:
                out.append(f"\n[... context truncated at {budget} characters; anything left out is "
                           "not shown, not missing ...]")
                break
            out.append(part)
            used += len(part)
        return "\n\n".join(out)

    def export_documents(self, task_id: str | None, out_dir: Path) -> list[Path]:
        """Write a design task's documents, as committed on its branch, into
        ``out_dir`` (e.g. to upload them for a review elsewhere)."""
        task = self.state.load(task_id)
        docs = task.documents or ([task.record] if task.record else [])
        if not docs:
            raise RuntimeError(f"task {task.id} has no documents yet")
        out_dir.mkdir(parents=True, exist_ok=True)
        written = []
        for doc in docs:
            out = out_dir / Path(doc).name
            out.write_text(self.git.show(task.branch, doc))
            written.append(out)
        return written

    def review_record(self, name: str, *, at: str | None = None, focus: str | None = None
                      ) -> tuple[Review, Path]:
        """One design review of a record as it stands (or as it was at ``at``),
        with no task, no branch and no author: to compare chopin's reviewer
        with another one on the same text. The review is saved in the state
        directory under reviews/."""
        path = self._resolve_record(name)
        text = self.git.show(at, path) if at else self.ws.read_file(path)
        documents = f"### {path}{f' (as of {at})' if at else ''}\n\n{text}"
        request = focus or f"Review the design record `{path}` as it stands."
        context = self._cited_context({path: text}, skip={path},
                                      budget=self.cfg.openai.design_review_context_chars)
        review = self.architect.review_document(request, documents, "", context)
        stamp = _now().replace(":", "").replace("-", "")[:15]
        out = self.state_root / "reviews" / f"{stamp}-{Path(path).stem}.md"
        out.parent.mkdir(parents=True, exist_ok=True)
        out.write_text(f"<!-- {path}{f' at {at}' if at else ''}; model {self.cfg.openai.model}, "
                       f"effort {self.cfg.openai.reasoning_effort or 'default'} -->\n\n"
                       + review.to_markdown())
        self.state.audit({"type": "record_review", "record": path, "at": at,
                          "accepted": review.accepted, "findings": len(review.findings)})
        return review, out

    def _document_gate(self, task: Task) -> None:
        """The owner reads every reviewed document; approving it also delivers it."""
        status = self._approval_status(task, "approve_design")
        if status is None:
            delivery = ("commit it on the local branch" if task.dry_run else
                        {"commit": "commit it on the branch", "merge": f"merge it into {task.base_branch}",
                         "push": "push the branch" + (" and open the PR" if self.cfg.workflow.pull_request
                                                      else "")}.get(self.cfg.workflow.delivery, "deliver it"))
            if not self.git.changed_files(task.base_branch):
                delivery = "close the task (nothing changed, nothing to deliver)"
                accepted = f"{', '.join(task.documents)} as it stands"
            else:
                accepted = ", ".join(task.documents) or "the change"
            self._request_approval(task, "approve_design",
                                   f"the reviewer accepted {accepted}; approve to {delivery}, "
                                   "or revise / reject")
            return
        if status is False:
            task.approval = None
            task.transition(TaskState.REJECTED, "document rejected by owner")
            return
        task.transition(TaskState.APPROVED, "document approved by owner")

    def _implement(self, task: Task) -> None:
        fixing = task.state is TaskState.FIXING
        request = task.request + (
            f"\n\nThis builds a step of the record of decision `{task.record}`: read it. Build what "
            "it decides; where the specification and the record differ, the record wins, and say so "
            "in your summary. Record what you built in it the way the repository does."
            if task.record else "")
        with self._working(task, f"Claude Code: fixing (iteration {task.metrics.iterations})"
                                 if fixing else "Claude Code: implementing"):
            result = self.implementer.implement(
                request, self._spec(task),
                # Set outside FIXING only after an attempt was cut off at its time limit.
                feedback=task.pending_feedback,
                session_id=task.claude_session_id,
                extra_dirs=[self.repos[w.name].root for w in task.secondary.values()] or None,
                env=self._run_env(task) or None,
            )
        self._account(task, result.usage, "claude")
        self._emit(f"Claude Code: ${result.usage.cost_usd:.2f} this round, "
                   f"${task.metrics.claude_cost_usd:.2f} so far", task)
        if result.session_id:
            task.claude_session_id = result.session_id
        heading = f"Fix iteration {task.metrics.iterations}" if fixing else "Initial implementation"
        self._append_artifact(task, "implementation", f"## {heading}\n\n{result.summary}\n")
        if not result.ok:
            if result.timed_out:
                # A retry (chopin resume) continues from the partial work in the tree.
                task.pending_feedback = (
                    f"{task.pending_feedback or ''}\n\n## Previous attempt was cut off\n\n"
                    "The previous attempt hit its time limit before finishing. Its partial "
                    "changes are still in the working tree: review them, keep what is right, "
                    "and finish the specification. Run only the tests of the packages you "
                    "changed; the orchestrator runs the full gate.").strip()
            raise RuntimeError(f"implementation agent failed: {result.summary[:500]}")
        label = f"fix {task.metrics.iterations}" if fixing else "implement"
        self._commit_all(task, f"wip({task.id}): {label}\n\n{task.request}", actor="claude")
        task.pending_feedback = None
        task.transition(TaskState.TESTING, label)

    def _test(self, task: Task) -> None:
        task.metrics.test_runs += 1
        env = self._run_env(task) or None
        multi = bool(task.secondary)
        results = []
        for repo in self._involved(task):
            prefix = f"{repo.name}:" if multi else ""
            for name, check in ((f"{prefix}tests", repo.cfg.tests), (f"{prefix}lint", repo.cfg.lint)):
                if not check.command:
                    results.append(repo.ws.run_check(name, check, env=env))
                    continue
                with self._working(task, f"{repo.name}: running `{' '.join(check.command)}`"):
                    result = repo.ws.run_check(name, check, env=env)
                self._emit(f"{repo.name}: {name} {'PASS' if result.passed else 'FAIL'}", task)
                results.append(result)
        report = "\n".join(r.to_markdown() for r in results)
        self._write_artifact(task, "tests", f"# Test results (run {task.metrics.test_runs})\n\n{report}")
        self.state.record_decision(task, "checks", {"results": [r.to_dict() for r in results]})
        failed = [r for r in results if not r.passed]
        if failed:
            self._to_fixing(task, "checks failed:\n\n" + "\n".join(r.to_markdown() for r in failed),
                            f"{', '.join(r.name for r in failed)} failed")
        else:
            task.transition(TaskState.CODE_REVIEW, "checks passed")

    def _review(self, task: Task) -> None:
        kind = REVIEW_STATE[task.state]
        diff = self._feature_diff(task)
        if not diff.strip():
            self._to_fixing(task, "The change is empty: no code was modified relative to "
                                  f"{task.base_branch}. Implement the specification.", "empty diff")
            return
        with self._working(task, f"OpenAI {kind.value} review: sending a {_k(len(diff))}-character diff"):
            review = self.architect.review(kind, self._review_request(task), self._spec(task), diff,
                                           self._checks_summary(task))
        self._account(task, review.usage, "openai")
        self._emit_verdict(task, review)
        self._write_artifact(task, kind, review.to_markdown())
        self.state.record_decision(task, f"{kind.value}-review", {
            "accepted": review.accepted, "summary": review.summary,
            "findings": [asdict(f) for f in review.findings]})
        blocking = review.blocking(self.cfg.workflow.block_on_severity)
        if not review.accepted or blocking:
            self._to_fixing(task, self._review_feedback(review, blocking),
                            f"{kind.value} review rejected ({len(blocking)} blocking)")
            return
        task.transition(self._next_gate(task.state), f"{kind.value} review accepted")

    def _commit(self, task: Task) -> None:
        # Iteration commits already hold the code; this catches anything left in
        # the tree (normally nothing, since artifacts live outside the repository).
        headline = (self._pr_title(task) if task.kind == "design" or task.pr_title
                    else f"feat: {task.request}")
        sha = self._commit_all(task, f"{headline}\n\nthemis-ai task {task.id}: "
                                     f"reviewed and approved by the orchestrated workflow.")
        task.transition(TaskState.COMMITTED, sha or f"approved at {self.git.head()[:12]}")

    def _deliver(self, task: Task) -> None:
        delivery = self.cfg.workflow.delivery
        if task.kind == "design" and not self.git.changed_files(task.base_branch):
            self._finish(task, f"reviewed; {task.record or 'the document'} needed no change, "
                               "nothing to deliver")
            return
        if task.dry_run:
            branches = ", ".join(f"{r.name}:{task.branch}" for r in self._involved(task))
            task.transition(TaskState.COMPLETED, f"dry run: reviewed and committed on local branches "
                                                 f"({branches}); nothing pushed")
            return
        if delivery == "commit":
            self._finish(task, f"committed on {task.branch}")
            return
        action = {"merge": "git_merge", "push": "git_push"}.get(delivery)
        if action is None:
            raise ValueError(f"unknown delivery mode: {delivery}")
        # A design task reaches delivery only through the owner's approval of the
        # document, whose request named this delivery: one decision, not two.
        status = True if task.kind == "design" else self._approval_status(task, action)
        if status is None:
            raise ApprovalRequired(self.guard.check(action))
        if status is False:
            task.approval = None
            self._finish(task, f"{delivery} declined by owner; work kept on {task.branch}")
            return
        notes = []
        for repo in self._involved(task):
            base = self._base_of(task, repo.name)
            if delivery == "merge":
                sha = repo.git.merge(task.branch, base, approved=True)
                notes.append(f"{repo.name}: merged into {base} at {sha[:12]}")
            else:
                repo.git.push(repo.cfg.workflow.remote, task.branch, approved=True)
                notes.append(f"{repo.name}: pushed {task.branch} to {repo.cfg.workflow.remote}")
        if delivery == "push" and self.cfg.workflow.pull_request:
            notes += self._open_pull_requests(task)
        task.approval = None
        self._finish(task, "; ".join(notes))

    def _open_pull_requests(self, task: Task) -> list[str]:
        """One PR per pushed repository, under the push approval. A failure
        records a compare link instead of failing the delivered task."""
        notes = []
        for repo in self._involved(task):
            base = self._base_of(task, repo.name)
            try:
                url = repo.git.open_pull_request(
                    self.cfg.workflow.pr_tool, base=base, branch=task.branch,
                    title=self._pr_title(task), body=self._pr_body(task, repo.name), approved=True,
                    remote=repo.cfg.workflow.remote)
                notes.append(f"{repo.name}: PR {url}")
            except (GitError, OSError) as e:
                gh_repo = repo.git.github_repo(repo.cfg.workflow.remote)
                url = compare_url(gh_repo, base, task.branch) if gh_repo else ""
                self.state.audit({"type": "pull_request_failed", "task": task.id,
                                  "repo": repo.name, "error": str(e)[:300]})
                notes.append(f"{repo.name}: PR not opened ({str(e)[:120]}); "
                             + (f"open it at {url}" if url else "open it by hand"))
            if url:
                task.pull_requests[repo.name] = url
        return notes

    def _pr_title(self, task: Task) -> str:
        """The owner's title (approve --title); for a design task, the title Claude
        gave for the documents as they now stand, else the documents' names; for
        a feature, the specification's summary."""
        if task.pr_title:
            title = task.pr_title
        elif task.kind == "design":
            given = re.findall(r"^\s*`?Title:\s*(.+?)`?\s*$", task.last_author_summary, re.M)
            if given:
                title = given[-1]
            else:
                docs = ", ".join(Path(d).stem for d in task.documents) or "design"
                title = f"docs: {docs}: {task.request.strip().splitlines()[0]}"
            if not title.lower().startswith("docs"):
                title = f"docs: {title}"
        else:
            title = (self._spec(task).summary or task.request).strip().splitlines()[0]
        return title if len(title) <= 72 else title[:69].rstrip() + "..."

    def _pr_body(self, task: Task, repo_name: str) -> str:
        if task.kind == "design":
            reviews = sum(1 for t in task.transitions if t.from_state == TaskState.DOC_REVIEW.value)
            lines = ["## Request", "", task.request.strip(), "", "## Documents", ""]
            lines += [f"- `{d}`" for d in task.documents] or ["- (none)"]
            lines += ["", "## Evidence", "",
                      f"- chopin design task `{task.id}`: design only, no code. Independent design "
                      f"review: {reviews} round(s), accepted"
                      + (" (the owner accepted the last findings)" if any(
                          t.note.startswith("owner accepted") for t in task.transitions) else "")
                      + "; approved by the owner.", "", "Generated by chopin", ""]
            return "\n".join(lines)
        spec = self._spec(task)
        lines = ["## Summary", "", spec.summary.strip(), "", "## Request", "", task.request.strip(), ""]
        if task.record and repo_name == self.primary:
            lines += [f"Builds a step of the record of decision `{task.record}`.", ""]
        others = [r.name for r in self._involved(task) if r.name != repo_name]
        if others:
            lines += ["## Same feature in other repositories", ""]
            lines += [f"- {name}: branch `{task.branch}`" for name in others] + [""]
        lines += ["## Acceptance criteria", ""]
        lines += [f"- [ ] {c}" for c in spec.acceptance_criteria] or ["- (none)"]
        lines += ["", "## Evidence", "",
                  f"- chopin task `{task.id}`: design approved by the owner; gate green; "
                  "code, security and final reviews accepted.",
                  "- Owner verification (VM or live proof): pending — recorded with `chopin verify`.",
                  "", "Generated by chopin", ""]
        return "\n".join(lines)

    def _finish(self, task: Task, note: str) -> None:
        if task.kind == "design":
            # A document is done when it is delivered: there is nothing to run on the VM.
            task.transition(TaskState.COMPLETED, note)
        elif self.cfg.workflow.verification == "vm":
            self._write_artifact(task, "vm", self._vm_checklist(task))
            task.transition(TaskState.AWAITING_VM_VERIFICATION,
                            f"{note}; try it on the enterprise VM, then verify or reopen")
        elif self.cfg.workflow.verification == "none":
            task.transition(TaskState.COMPLETED, note)
        else:
            raise ValueError(f"unknown verification mode: {self.cfg.workflow.verification}")

    # -------------------------------------------------------------- helpers
    # Seconds between "still working" lines while a long step runs.
    heartbeat_seconds: float = 60.0

    @contextmanager
    def _working(self, task: Task, label: str) -> Iterator[None]:
        """Say when a long step starts, that it is still running every
        ``heartbeat_seconds``, and when it ends: chopin is never silent for long."""
        start = time.monotonic()
        self._emit(f"{label}...", task)
        stop = threading.Event()

        def beat() -> None:
            while not stop.wait(self.heartbeat_seconds):
                self._emit(f"  still working ({_elapsed(start)})", task)

        beater = threading.Thread(target=beat, daemon=True)
        beater.start()
        try:
            yield
        except BaseException:
            stop.set()
            beater.join()
            self._emit(f"  stopped after {_elapsed(start)}", task)
            raise
        stop.set()
        beater.join()
        self._emit(f"  done in {_elapsed(start)}", task)

    def _emit_verdict(self, task: Task, review: Review, threshold: str | None = None) -> None:
        blocking = review.blocking(threshold or self.cfg.workflow.block_on_severity)
        self._emit(f"  {review.kind.value} review: {'accept' if review.accepted else 'reject'}, "
                   f"{len(review.findings)} finding(s), {len(blocking)} blocking", task)

    @staticmethod
    def _rework_state(task: Task) -> TaskState:
        return TaskState.DRAFTING if task.kind == "design" else TaskState.FIXING

    def _to_fixing(self, task: Task, feedback: str, note: str) -> None:
        task.pending_feedback = feedback
        spent = self._spent(task) - task.cost_window_start
        if task.metrics.iterations >= task.iteration_budget:
            task.transition(TaskState.ESCALATED, f"{note}; iteration budget "
                                                 f"({task.iteration_budget}) exhausted")
            return
        if spent > self.cfg.workflow.max_cost_usd:
            task.transition(TaskState.ESCALATED, f"{note}; cost budget exceeded (${spent:.2f} since "
                                                 f"the owner last stepped in, ${self._spent(task):.2f} "
                                                 "in all)")
            return
        task.metrics.iterations += 1
        task.transition(self._rework_state(task), note)

    def _spent(self, task: Task) -> float:
        return task.metrics.claude_cost_usd + self._openai_cost_estimate(task)

    def _fresh_budgets(self, task: Task) -> None:
        """The owner stepped in (revise, resume, reopen): a new round budget and a
        new cost budget, counted from here."""
        task.iteration_budget = task.metrics.iterations + self.cfg.workflow.max_iterations
        task.cost_window_start = self._spent(task)

    def _next_gate(self, state: TaskState) -> TaskState:
        wf = self.cfg.workflow
        order = [TaskState.CODE_REVIEW]
        if wf.security_review:
            order.append(TaskState.SECURITY_REVIEW)
        if wf.final_review:
            order.append(TaskState.FINAL_REVIEW)
        order.append(TaskState.APPROVED)
        return order[order.index(state) + 1]

    def _request_approval(self, task: Task, action: str, reason: str) -> None:
        task.approval = PendingApproval(action=action, reason=reason, requested_at=_now())
        task.resume_state = task.state
        task.transition(TaskState.AWAITING_APPROVAL, f"{action}: {reason}")
        self.state.audit({"type": "approval_requested", "task": task.id, "action": action})

    @staticmethod
    def _approval_status(task: Task, action: str) -> bool | None:
        if task.approval and task.approval.action == action:
            return task.approval.granted
        return None

    def _fail(self, task: Task, state: TaskState, error: str) -> None:
        task.last_error = error
        task.resume_state = state
        if task.state is state and not task.is_terminal:
            task.transition(TaskState.FAILED, error[:300])
        self.state.audit({"type": "failure", "task": task.id, "state": state.value, "error": error})

    def _ensure_on_branch(self, task: Task) -> None:
        if task.is_terminal or task.state in (TaskState.COMMITTED, TaskState.AWAITING_VM_VERIFICATION):
            return
        for repo in self._involved(task):
            if repo.git.current_branch() != task.branch:
                repo.git.checkout(task.branch)

    def _preflight(self, base: str) -> None:
        for name, repo in self.repos.items():
            if not repo.git.is_repo():
                raise PreflightError(f"{repo.root} is not a git repository")
            if self.state_root == repo.root or repo.root in self.state_root.parents:
                raise PreflightError(f"state directory {self.state_root} is inside the workspace "
                                     f"{repo.root}; set workflow.state_dir or CHOPIN_HOME outside it")
            if not repo.git.is_clean():
                raise PreflightError(f"{name}: working tree has uncommitted changes; "
                                     "commit or stash them first")
        if not self.git.branch_exists(base):
            raise PreflightError(f"base branch {base!r} does not exist")

    # ------------------------------------------------------ multi-repo helpers
    def _involved(self, task: Task) -> list[RepoCtx]:
        """Repositories this feature changes: the primary, then the secondaries."""
        return [self.repos[self.primary]] + [self.repos[w.name] for w in task.secondary.values()
                                             if w.name in self.repos]

    def _base_of(self, task: Task, name: str) -> str:
        return task.base_branch if name == self.primary else task.secondary[name].base_branch

    def _open_secondary_branches(self, task: Task) -> None:
        """Create the feature branch in every secondary repository the spec names."""
        for name in self._spec(task).repositories:
            if name == self.primary or name in task.secondary:
                continue
            repo = self.repos[name]
            base = task.base_overrides.get(name, repo.cfg.workflow.base_branch)
            if not repo.git.branch_exists(base):
                raise PreflightError(f"{name}: base branch {base!r} does not exist")
            repo.git.create_branch(task.branch, base)
            task.secondary[name] = RepoWork(name, str(repo.root), task.branch, base)
            self._emit(f"{name}: created branch {task.branch} from {base}", task)

    def _commit_all(self, task: Task, message: str, *, actor: str = "orchestrator") -> str | None:
        """Commit in every involved repository; returns the primary's new sha."""
        primary_sha = None
        for repo in self._involved(task):
            sha = repo.git.commit_all(message, actor=actor)
            if not sha:
                continue
            if repo.name == self.primary:
                task.commits.append(sha)
                primary_sha = sha
            else:
                task.secondary[repo.name].commits.append(sha)
        return primary_sha

    def _feature_diff(self, task: Task) -> str:
        if not task.secondary:
            return self.git.diff(task.base_branch)
        parts = []
        for repo in self._involved(task):
            diff = repo.git.diff(self._base_of(task, repo.name))
            if diff.strip():
                parts.append(f"### Repository: {repo.name}\n\n{diff}")
        return "\n".join(parts)

    def _run_env(self, task: Task) -> dict[str, str]:
        """Environment for checks and Claude: every involved target's ``env``,
        plus the Go-module link of a multi-repo feature."""
        env: dict[str, str] = {}
        for repo in self._involved(task):
            env.update(repo.cfg.target.env)
        env.update(self._go_env(task))
        return env

    def _go_env(self, task: Task) -> dict[str, str]:
        """Link the Go modules of a multi-repo feature through a go.work kept in the
        state directory, so each repository builds against the others' working
        trees. Nothing is written into the repositories."""
        modules = [(repo.root / repo.cfg.target.go_module_dir).resolve()
                   for repo in self._involved(task) if repo.cfg.target.go_module_dir]
        if len(modules) < 2:
            return {}
        versions = [_go_version(m / "go.mod") for m in modules]
        go = max(versions, key=lambda v: tuple(int(x) for x in v.split("."))) if all(versions) else "1.24"
        work = self.state_root / "work" / task.id / "go.work"
        work.parent.mkdir(parents=True, exist_ok=True)
        work.write_text(f"go {go}\n\nuse (\n" + "".join(f"\t{m}\n" for m in modules) + ")\n")
        return {"GOWORK": str(work)}

    def _vm_checklist(self, task: Task) -> str:
        spec = self._spec(task)
        lines = [f"# Enterprise VM checklist — task {task.id}", "", f"**Feature:** {task.request}", "",
                 "Themis and the Harness run together on the VM. Nothing here is automated: "
                 "chopin never touches the VM.", "", "## Code", "",
                 "| Repository | Branch | Base | Head |", "|---|---|---|---|"]
        heads = {}
        for repo in self._involved(task):
            heads[repo.name] = repo.git.head()
            lines.append(f"| {repo.name} | `{task.branch}` | `{self._base_of(task, repo.name)}` | "
                         f"`{heads[repo.name][:12]}` |")
        if task.pull_requests:
            lines += ["", "## Pull requests", ""]
            lines += [f"- {name}: {url}" for name, url in task.pull_requests.items()]
        lines += ["", "## Build and run", ""]
        n = 1
        for repo in self._involved(task):
            for step in repo.cfg.target.vm_steps:
                values = _Placeholders(branch=task.branch, base=self._base_of(task, repo.name),
                                       sha=heads[repo.name], repo=repo.name,
                                       **{f"sha_{k.replace('-', '_')}": v for k, v in heads.items()})
                text = step.format_map(values)
                lines.append(f"{n}. **{repo.name}:** {text}")
                n += 1
        if n == 1:
            lines.append("(no vm_steps configured for these targets)")
        lines += ["", "## What to check (acceptance criteria)", ""]
        lines += [f"- [ ] {c}" for c in spec.acceptance_criteria] or ["- (none)"]
        lines += ["", "## Record the result", "",
                  "- Works: `chopin verify -m \"<what you ran and saw>\"` "
                  "(add `--where mac` when the check ran on the laptop, not the VM)",
                  "- Fails: `chopin reopen -m \"<what failed, with output>\"` — goes back to the fix loop", ""]
        return "\n".join(lines)

    def _spec(self, task: Task) -> Spec:
        if not task.spec:
            raise RuntimeError("task has no specification")
        return Spec(**task.spec)

    def _review_request(self, task: Task) -> str:
        request = task.request
        if task.record and task.kind != "design":
            request += (f"\n\n## Record of decision: `{task.record}`\n\nThis change builds a step of "
                        "the approved record below. A departure from one of its decisions is a high "
                        "finding, unless the owner decided otherwise (see below). The record's own "
                        "update (what was built) is part of the change.\n\n"
                        + self.ws.read_file(task.record))
        if not task.owner_guidance:
            return request
        decisions = "\n".join(f"- {g}" for g in task.owner_guidance)
        return (f"{request}\n\n## Owner decisions (override the specification and the record where "
                f"they differ)\n\n{decisions}\n\nDo not block on a point the owner has decided; "
                "review the rest as usual.")

    @staticmethod
    def _record_brief(task: Task) -> str:
        """The architect's brief when the feature builds a step of an approved record."""
        if not task.record:
            return ""
        return (f"\n\n## Record of decision: `{task.record}`\n\n"
                "This feature builds a step of an approved design record, given whole at the top of "
                "the repository context. Its decisions are taken: specify the requested step as the "
                "record decides it. Do not reopen, change or add decisions. Where the record is silent "
                "on something the step needs, or contradicts the code, put it under open_questions "
                "instead of deciding it. Every acceptance criterion names the decision it checks "
                "(e.g. D12). List the record itself under files_to_change: what was built is "
                "recorded in it the way the repository does (for example a \"Step … as built\" "
                "section).")

    def _resolve_record(self, name: str) -> str:
        """A path in the primary repository, from a path or a file name without its extension."""
        files = self.ws.all_files()
        found = [f for f in files if f == name] or [f for f in files if Path(f).stem == name]
        if not found:
            elsewhere = [n for n, r in self.repos.items() if n != self.primary
                         and any(f == name or Path(f).stem == name for f in r.ws.all_files())]
            hint = f"; it is in {', '.join(elsewhere)}: lead there with --primary" if elsewhere else ""
            raise PreflightError(f"record {name!r} not found in {self.primary}{hint}")
        if len(found) > 1:
            raise PreflightError(f"record {name!r} is ambiguous: {', '.join(found)}; give its path")
        return found[0]

    def _checks_summary(self, task: Task) -> str:
        return self.state.read_artifact(task.id, ARTIFACTS["tests"]) or "(no checks recorded)"

    def _write_artifact(self, task: Task, key, text: str) -> None:
        self.state.write_artifact(task.id, ARTIFACTS[key], text)

    def _append_artifact(self, task: Task, key: str, text: str) -> None:
        prior = self.state.read_artifact(task.id, ARTIFACTS[key]) or "# Implementation log\n\n"
        self._write_artifact(task, key, prior + text + "\n")

    @staticmethod
    def _review_feedback(review: Review, blocking: list) -> str:
        verdict = ("accepted the change, but findings at or above the blocking severity stop it"
                   if review.accepted else "rejected the change")
        return (f"The independent {review.kind.value} reviewer {verdict}.\n\n"
                + review.to_markdown()
                + (f"\nBlocking findings: {len(blocking)}. Address every blocking finding.\n" if blocking else ""))

    @staticmethod
    def _account(task: Task, usage: Usage, provider: str) -> None:
        if provider == "claude":
            task.metrics.claude_cost_usd += usage.cost_usd
        else:
            task.metrics.openai_input_tokens += usage.input_tokens
            task.metrics.openai_output_tokens += usage.output_tokens

    @staticmethod
    def _openai_cost_estimate(task: Task) -> float:
        # Conservative blended estimate; exact pricing lives with the provider.
        m = task.metrics
        return m.openai_input_tokens * 5e-6 + m.openai_output_tokens * 20e-6

    def _awaiting_vm(self, task_id: str | None) -> Task:
        task = self.state.load(task_id)
        if task.state is not TaskState.AWAITING_VM_VERIFICATION:
            raise RuntimeError(f"task {task.id} is not awaiting VM verification (state {task.state.value})")
        return task

    def _repo_context(self, request: str, repo: RepoCtx, skip: set[str] | None = None,
                      budget: int | None = None) -> str:
        """Deterministic context bundle for the architect and the design reviewer,
        in priority order: the files the request names (whole), the tree, hits
        for identifiers mentioned in the request (e.g. KN-MODULE-4), then the
        configured documents."""
        own = repo.cfg.openai.context_budget_chars
        budget = own if budget is None else min(own, budget)
        parts: list[str] = []
        files = repo.ws.all_files()
        ids = set(re.findall(r"\b[A-Za-z][A-Za-z0-9_]*(?:-[A-Za-z0-9_]+)+\b", request))
        # CamelCase identifiers (SbomParser, handleGetProduct), not SHOUTING words.
        ids |= set(re.findall(r"\b[A-Za-z_]*[a-z][A-Za-z0-9_]*[A-Z][A-Za-z0-9_]*\b", request))
        skip = skip or set()
        named = sorted(set(_named_files(request, ids, files)) - skip)
        seen = set(named) | skip
        for f in named:
            parts.append(f"### {f} (named in the request)\n\n{repo.ws.read_file(f)}")
        parts.append(_file_tree(files))
        for ident in sorted(ids):
            hits = repo.ws.search_code(ident, limit=50)
            parts.append(f"### References to `{ident}`\n\n" + ("\n".join(hits) or "(no matches in repository)"))
        for pattern in repo.cfg.workflow.context_globs:
            for f in repo.ws.list_files(pattern):
                if f in seen:
                    continue
                seen.add(f)
                parts.append(f"### {f}\n\n{repo.ws.read_file(f)}")
        out, used = [], 0
        for p in parts:
            if used + len(p) > budget:
                out.append(f"\n[... context truncated at {budget} characters ...]")
                break
            out.append(p)
            used += len(p)
        return "\n\n".join(out)


def _named_files(request: str, ids: set[str], files: list[str]) -> list[str]:
    """Repository files the request names: by path (``docs/x/EDR-REBUILD-01.md``)
    or by a file name without its extension (``EDR-REBUILD-01``)."""
    words = {w.strip("`'\"()[],.;:") for w in request.split()}
    return [f for f in files if f in words or Path(f).stem in ids]


def _k(chars: int) -> str:
    return f"{chars / 1000:.0f}k" if chars >= 1000 else str(chars)


def _elapsed(start: float) -> str:
    seconds = int(time.monotonic() - start)
    return f"{seconds // 60}m{seconds % 60:02d}s" if seconds >= 60 else f"{seconds}s"


# The complete file list is sent when it fits; a very large repository gets its
# folders only. Either way the reviewer is told which it got.
TREE_BUDGET_CHARS = 200_000


def _file_tree(files: list[str]) -> str:
    """Every file, grouped by folder, and a statement of completeness: a
    reviewer must not read a path left out of a cut list as missing."""
    by_dir: dict[str, list[str]] = {}
    for f in files:
        d, _, name = f.rpartition("/")
        by_dir.setdefault(d, []).append(name)
    full = "\n".join(f"{d or '.'}/: {' '.join(names)}" for d, names in by_dir.items())
    if len(full) <= TREE_BUDGET_CHARS:
        return (f"### File tree (complete: all {len(files)} files, grouped by folder; a path that "
                f"is not listed does not exist)\n\n{full}")
    dirs = "\n".join(f"{d or '.'}/ ({len(names)} files)" for d, names in by_dir.items())
    return (f"### File tree (INCOMPLETE: folders only, {len(files)} files in all; a file not "
            f"listed may still exist, so never call it missing)\n\n{dirs}")


def _go_version(go_mod: Path) -> str:
    """The ``go`` directive of a go.mod, e.g. "1.25.0" -> "1.25.0"; "" if absent."""
    if not go_mod.exists():
        return ""
    m = re.search(r"^go\s+(\d+(?:\.\d+)*)\s*$", go_mod.read_text(), re.M)
    return m.group(1) if m else ""


class _Placeholders(dict):
    """format_map values for vm_steps; a repository not in this feature reads as such."""

    def __missing__(self, key: str) -> str:
        return f"<{key}: not part of this feature>"


def _place(where: str) -> str:
    return "the enterprise VM" if where == "vm" else where
